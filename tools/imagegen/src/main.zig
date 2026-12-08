//! arcis-imagegen: tiny loopback image worker for Arcis Bot (t391u).
//!
//! Listens on 127.0.0.1:IMG_PORT (8153). POST /generate {prompt, width?, height?, steps?, seed?} with the
//! X-Arcis-IMG-Key shared key returns a PNG made by stable-diffusion.cpp's sd-cli (spawned per job, so the
//! model is only in RAM while an image renders; the worker itself idles at ~1 MB). One job at a time
//! (busy -> 429), hard limit IMG_TIMEOUT_S (120 s, child is SIGKILLed -> 504). GET /health needs no key.
//! Response headers: X-Gen-Ms, X-Peak-RSS-KB (sd-cli max RSS), X-Seed.
const std = @import("std");
const net = std.net;
const posix = std.posix;
const linux = std.os.linux;
const json = std.json;

const A = std.heap.smp_allocator;

var key: []const u8 = "";
var sd_cli: []const u8 = "/opt/llama/sdcpp/bin/sd-cli";
var model: []const u8 = "/opt/llama/models/image/sd_turbo-f16-q8_0.gguf";
var taesd: []const u8 = "/opt/llama/models/image/taesd/diffusion_pytorch_model.safetensors";
var out_dir: []const u8 = "/tmp";
var threads: u32 = 6;
var timeout_s: i64 = 120;
var busy = std.atomic.Value(bool).init(false);
var jobs = std.atomic.Value(u64).init(0);
var last_ms = std.atomic.Value(i64).init(0);
var last_rss = std.atomic.Value(i64).init(0);

fn logf(comptime fmt: []const u8, args: anytype) void {
    std.debug.print("arcis-imagegen: " ++ fmt ++ "\n", args);
}
fn env(n: []const u8) ?[]const u8 {
    return posix.getenv(n);
}

fn readSecret(path: []const u8) ![]const u8 {
    const f = try std.fs.cwd().openFile(path, .{});
    defer f.close();
    const st = try f.stat();
    if (st.mode & 0o007 != 0) return error.InsecureSecret; // systemd credentials are 0440
    const raw = try f.readToEndAlloc(A, 4096);
    return std.mem.trim(u8, raw, " \r\n\t");
}

fn eqlCT(a: []const u8, b: []const u8) bool {
    if (a.len != b.len or a.len == 0) return false;
    var d: u8 = 0;
    for (a, b) |x, y| d |= x ^ y;
    return d == 0;
}

fn respond(s: net.Stream, code: u16, ctype: []const u8, extra: []const u8, body: []const u8) void {
    const reason = switch (code) {
        200 => "OK",
        400 => "Bad Request",
        403 => "Forbidden",
        404 => "Not Found",
        429 => "Too Many Requests",
        504 => "Gateway Timeout",
        else => "Error",
    };
    const hdr = std.fmt.allocPrint(A, "HTTP/1.0 {d} {s}\r\nContent-Type: {s}\r\nContent-Length: {d}\r\n{s}Connection: close\r\n\r\n", .{ code, reason, ctype, body.len, extra }) catch return;
    defer A.free(hdr);
    s.writeAll(hdr) catch return;
    s.writeAll(body) catch return;
}

const Gen = struct { png: []u8, ms: i64, rss_kb: i64 };

fn clampDim(v: i64) u32 {
    const c = std.math.clamp(v, 256, 768);
    return @intCast(@divTrunc(c, 64) * 64);
}

fn generate(prompt: []const u8, w: u32, h: u32, steps: u32, seed: u64) !Gen {
    const n = jobs.fetchAdd(1, .monotonic);
    const out = try std.fmt.allocPrint(A, "{s}/arcis-img-{d}-{d}.png", .{ out_dir, std.time.milliTimestamp(), n });
    defer A.free(out);
    defer std.fs.cwd().deleteFile(out) catch {};
    var b: [5][24]u8 = undefined;
    const ws = try std.fmt.bufPrint(&b[0], "{d}", .{w});
    const hs = try std.fmt.bufPrint(&b[1], "{d}", .{h});
    const ss = try std.fmt.bufPrint(&b[2], "{d}", .{steps});
    const sd = try std.fmt.bufPrint(&b[3], "{d}", .{seed});
    const ts = try std.fmt.bufPrint(&b[4], "{d}", .{threads});
    const argv = [_][]const u8{ sd_cli, "-m", model, "--taesd", taesd, "--cfg-scale", "1", "--steps", ss, "-p", prompt, "-W", ws, "-H", hs, "-s", sd, "-t", ts, "-o", out };
    var child = std.process.Child.init(&argv, A);
    child.stdin_behavior = .Ignore;
    child.stdout_behavior = .Ignore;
    child.stderr_behavior = .Ignore;
    const t0 = std.time.milliTimestamp();
    try child.spawn();
    const pid = child.id;
    const deadline = t0 + timeout_s * 1000;
    var status: u32 = 0;
    var ru: linux.rusage = undefined;
    var timed_out = false;
    while (true) {
        const r = linux.wait4(pid, &status, linux.W.NOHANG, &ru);
        if (linux.E.init(r) == .SUCCESS and r == @as(usize, @intCast(pid))) break;
        if (linux.E.init(r) != .SUCCESS and linux.E.init(r) != .INTR) return error.WaitFailed;
        if (std.time.milliTimestamp() > deadline) {
            posix.kill(pid, posix.SIG.KILL) catch {};
            _ = linux.wait4(pid, &status, 0, &ru);
            timed_out = true;
            break;
        }
        std.Thread.sleep(100 * std.time.ns_per_ms);
    }
    const ms = std.time.milliTimestamp() - t0;
    const rss: i64 = @intCast(ru.maxrss);
    if (timed_out) {
        logf("job {d} killed after {d} ms (limit {d} s)", .{ n, ms, timeout_s });
        return error.Timeout;
    }
    if (!linux.W.IFEXITED(status) or linux.W.EXITSTATUS(status) != 0) {
        logf("job {d} sd-cli failed (status {d}) after {d} ms", .{ n, status, ms });
        return error.GenFailed;
    }
    const png = try std.fs.cwd().readFileAlloc(A, out, 32 << 20);
    last_ms.store(ms, .monotonic);
    last_rss.store(rss, .monotonic);
    logf("job {d} {d}x{d} steps={d} done in {d} ms, sd-cli peak RSS {d} KB, png {d} bytes", .{ n, w, h, steps, ms, rss, png.len });
    return .{ .png = png, .ms = ms, .rss_kb = rss };
}

fn handle(s: net.Stream) void {
    defer s.close();
    const tv = posix.timeval{ .sec = 30, .usec = 0 };
    posix.setsockopt(s.handle, posix.SOL.SOCKET, posix.SO.RCVTIMEO, std.mem.asBytes(&tv)) catch {};
    posix.setsockopt(s.handle, posix.SOL.SOCKET, posix.SO.SNDTIMEO, std.mem.asBytes(&tv)) catch {};
    var buf = std.ArrayList(u8).init(A);
    defer buf.deinit();
    var tmp: [4096]u8 = undefined;
    var sep: usize = 0;
    while (true) {
        if (std.mem.indexOf(u8, buf.items, "\r\n\r\n")) |i| {
            sep = i;
            break;
        }
        if (buf.items.len > 16384) return respond(s, 400, "application/json", "", "{\"error\":\"headers too big\"}");
        const n = s.read(&tmp) catch return;
        if (n == 0) return;
        buf.appendSlice(tmp[0..n]) catch return;
    }
    const head = buf.items[0..sep];
    var lines = std.mem.splitSequence(u8, head, "\r\n");
    const reqline = lines.next() orelse return;
    var clen: usize = 0;
    var got_key: []const u8 = "";
    while (lines.next()) |ln| {
        const c = std.mem.indexOfScalar(u8, ln, ':') orelse continue;
        const name = std.mem.trim(u8, ln[0..c], " ");
        const val = std.mem.trim(u8, ln[c + 1 ..], " ");
        if (std.ascii.eqlIgnoreCase(name, "content-length")) clen = std.fmt.parseInt(usize, val, 10) catch 0;
        if (std.ascii.eqlIgnoreCase(name, "x-arcis-img-key")) got_key = val;
    }
    if (std.mem.startsWith(u8, reqline, "GET /health ")) {
        const body = std.fmt.allocPrint(A, "{{\"ok\":true,\"busy\":{},\"jobs\":{d},\"last_ms\":{d},\"last_peak_rss_kb\":{d}}}", .{ busy.load(.monotonic), jobs.load(.monotonic), last_ms.load(.monotonic), last_rss.load(.monotonic) }) catch return;
        defer A.free(body);
        return respond(s, 200, "application/json", "", body);
    }
    if (!std.mem.startsWith(u8, reqline, "POST /generate ")) return respond(s, 404, "application/json", "", "{\"error\":\"not found\"}");
    if (!eqlCT(got_key, key)) return respond(s, 403, "application/json", "", "{\"error\":\"forbidden\"}");
    if (clen > 16384) return respond(s, 400, "application/json", "", "{\"error\":\"body too big\"}");
    while (buf.items.len < sep + 4 + clen) {
        const n = s.read(&tmp) catch return;
        if (n == 0) return;
        buf.appendSlice(tmp[0..n]) catch return;
    }
    const body = buf.items[sep + 4 .. sep + 4 + clen];
    const p = json.parseFromSlice(json.Value, A, body, .{}) catch return respond(s, 400, "application/json", "", "{\"error\":\"bad json\"}");
    defer p.deinit();
    if (p.value != .object) return respond(s, 400, "application/json", "", "{\"error\":\"bad json\"}");
    const o = p.value.object;
    const pv = o.get("prompt") orelse return respond(s, 400, "application/json", "", "{\"error\":\"prompt required\"}");
    if (pv != .string or pv.string.len == 0 or pv.string.len > 1000) return respond(s, 400, "application/json", "", "{\"error\":\"bad prompt\"}");
    // strip control characters
    var pr = std.ArrayList(u8).init(A);
    defer pr.deinit();
    for (pv.string) |ch| pr.append(if (ch < 0x20 or ch == 0x7f) ' ' else ch) catch return;
    const geti = struct {
        fn f(obj: json.ObjectMap, k: []const u8, d: i64) i64 {
            const v = obj.get(k) orelse return d;
            return if (v == .integer) v.integer else d;
        }
    }.f;
    const w = clampDim(geti(o, "width", 512));
    const h = clampDim(geti(o, "height", 512));
    const steps: u32 = @intCast(std.math.clamp(geti(o, "steps", 1), 1, 4));
    var seed: u64 = @intCast(@mod(std.time.milliTimestamp(), 2147483647));
    const sv = geti(o, "seed", -1);
    if (sv >= 0) seed = @intCast(sv);
    if (busy.cmpxchgStrong(false, true, .acq_rel, .acquire) != null) return respond(s, 429, "application/json", "", "{\"error\":\"busy\",\"busy\":true}");
    defer busy.store(false, .release);
    const g = generate(pr.items, w, h, steps, seed) catch |e| {
        if (e == error.Timeout) return respond(s, 504, "application/json", "", "{\"error\":\"timeout\"}");
        logf("generate error {s}", .{@errorName(e)});
        return respond(s, 500, "application/json", "", "{\"error\":\"generation failed\"}");
    };
    defer A.free(g.png);
    const extra = std.fmt.allocPrint(A, "X-Gen-Ms: {d}\r\nX-Peak-RSS-KB: {d}\r\nX-Seed: {d}\r\n", .{ g.ms, g.rss_kb, seed }) catch return;
    defer A.free(extra);
    respond(s, 200, "image/png", extra, g.png);
}

pub fn main() !void {
    if (env("IMG_SD_CLI")) |v| sd_cli = v;
    if (env("IMG_MODEL")) |v| model = v;
    if (env("IMG_TAESD")) |v| taesd = v;
    if (env("IMG_OUT_DIR")) |v| out_dir = v;
    if (env("IMG_THREADS")) |v| threads = std.fmt.parseInt(u32, v, 10) catch threads;
    if (env("IMG_TIMEOUT_S")) |v| timeout_s = std.fmt.parseInt(i64, v, 10) catch timeout_s;
    const port = std.fmt.parseInt(u16, env("IMG_PORT") orelse "8153", 10) catch 8153;
    const kp = env("IMG_KEY_FILE") orelse {
        logf("IMG_KEY_FILE is not set", .{});
        std.process.exit(2);
    };
    key = readSecret(kp) catch |e| {
        logf("cannot read key file: {s}", .{@errorName(e)});
        std.process.exit(2);
    };
    if (key.len < 16) {
        logf("key too short", .{});
        std.process.exit(2);
    }
    const addr = try net.Address.parseIp4("127.0.0.1", port);
    var srv = try addr.listen(.{ .reuse_address = true });
    logf("listening on 127.0.0.1:{d} (sd-cli {s}, model {s}, threads {d}, limit {d} s)", .{ port, sd_cli, model, threads, timeout_s });
    while (true) {
        const c = srv.accept() catch continue;
        if (std.Thread.spawn(.{}, handle, .{c.stream})) |t| t.detach() else |_| handle(c.stream);
    }
}
