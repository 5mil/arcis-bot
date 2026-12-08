//! arcis-discord-gw: always-on Discord front door for Arcis Bot (t388u/t389u).
//!
//! Its only jobs: hold the Discord gateway connection (TLS websocket, JSON, no compression),
//! show "typing" the moment a DM or @mention arrives, and forward the message to the brain
//! (arcis-discord-brain on the main VPS, reached over a loopback-only SSH forward).
//!  - brain answers within GW_HOLD_MS (8 s): reply directly.
//!  - slower (big model): post a short holding reply, keep typing, then EDIT it with the answer.
//!  - brain down: reply that the message is queued, persist it under GW_DIR/queue, and deliver
//!    the answer (editing that notice) as soon as the brain is healthy again.
//! Every exchange is appended to GW_DIR/log/conv.jsonl and synced back to the brain.
//! The bot token is read from a mode-600 file and never logged.
const std = @import("std");
const net = std.net;
const posix = std.posix;
const tls = std.crypto.tls;
const json = std.json;

const A = std.heap.smp_allocator;
const API = "https://discord.com/api/v10";
const UA = "DiscordBot (https://www.fizz.beer, 1.0) arcis-discord-gw";
const HOLD_TEXT = "Thinking\u{2026} this one needs a bit longer. I'll edit this message with the full answer.";
const QUEUED_TEXT = "Arcis is offline for a moment. Your message is queued and I'll answer right here as soon as it's back.";
const TIMEOUT_TEXT = "Sorry, that took too long to answer. Try again, or ask it a shorter way.";

// ---------------------------------------------------------------- config
const Cfg = struct {
    token: []const u8 = "",
    gw_key: []const u8 = "",
    brain_host: []const u8 = "127.0.0.1",
    brain_port: u16 = 18152,
    dir: []const u8 = "data",
    hold_ms: u64 = 8000,
    max_wait_s: u64 = 900,
    intents: u32 = 1 | (1 << 9) | (1 << 12), // GUILDS | GUILD_MESSAGES | DIRECT_MESSAGES
    dry: bool = false, // test mode: Discord REST calls are logged, not sent
    no_gateway: bool = false, // test mode: do not connect to Discord at all
    inject_port: u16 = 0, // test mode: 127.0.0.1 port that accepts fake MESSAGE_CREATE JSON lines
    max_workers: u32 = 24,
};
var cfg: Cfg = .{};

fn env(name: []const u8) ?[]const u8 {
    return posix.getenv(name);
}
fn envInt(comptime T: type, name: []const u8, def: T) T {
    const v = env(name) orelse return def;
    return std.fmt.parseInt(T, v, 10) catch def;
}
fn envBool(name: []const u8) bool {
    const v = env(name) orelse return false;
    return std.mem.eql(u8, v, "1") or std.mem.eql(u8, v, "true") or std.mem.eql(u8, v, "yes");
}
fn readSecret(path: []const u8) ![]const u8 {
    const f = try std.fs.cwd().openFile(path, .{});
    defer f.close();
    const st = try f.stat();
    if (st.mode & 0o077 != 0) {
        logf("secret file {s} permissions are too open (want 600)", .{path});
        return error.InsecureSecret;
    }
    const raw = try f.readToEndAlloc(A, 4096);
    return std.mem.trim(u8, raw, " \r\n\t");
}

// ---------------------------------------------------------------- logging
var log_mu: std.Thread.Mutex = .{};
fn logf(comptime fmt: []const u8, args: anytype) void {
    const es = std.time.epoch.EpochSeconds{ .secs = @intCast(std.time.timestamp()) };
    const ds = es.getDaySeconds();
    const yd = es.getEpochDay().calculateYearDay();
    const md = yd.calculateMonthDay();
    log_mu.lock();
    defer log_mu.unlock();
    std.debug.print("{d}-{d:0>2}-{d:0>2}T{d:0>2}:{d:0>2}:{d:0>2}Z " ++ fmt ++ "\n", .{ yd.year, md.month.numeric(), md.day_index + 1, ds.getHoursIntoDay(), ds.getMinutesIntoHour(), ds.getSecondsIntoMinute() } ++ args);
}

// ---------------------------------------------------------------- state
var bot_id_buf: [32]u8 = undefined;
var bot_id: []const u8 = "";
var seq = std.atomic.Value(i64).init(-1);
var session_id: ?[]u8 = null;
var resume_host: ?[]u8 = null;
var brain_up = std.atomic.Value(bool).init(false);
var workers = std.atomic.Value(u32).init(0);
var last_close = std.atomic.Value(u16).init(0);
var http_client: std.http.Client = undefined;
var bundle: std.crypto.Certificate.Bundle = .{};
var conv_mu: std.Thread.Mutex = .{};
var queue_mu: std.Thread.Mutex = .{};
var dry_ids = std.atomic.Value(u64).init(1);

fn path2(a: []const u8, b: []const u8) ![]u8 {
    return std.fs.path.join(A, &.{ a, b });
}
fn sleepMs(ms: u64) void {
    std.Thread.sleep(ms * std.time.ns_per_ms);
}
fn setTimeouts(fd: posix.socket_t, secs: i64) void {
    const tv = posix.timeval{ .sec = secs, .usec = 0 };
    posix.setsockopt(fd, posix.SOL.SOCKET, posix.SO.RCVTIMEO, std.mem.asBytes(&tv)) catch {};
    posix.setsockopt(fd, posix.SOL.SOCKET, posix.SO.SNDTIMEO, std.mem.asBytes(&tv)) catch {};
}

// ---------------------------------------------------------------- json helpers
fn gs(v: json.Value, k: []const u8) ?[]const u8 {
    if (v != .object) return null;
    const x = v.object.get(k) orelse return null;
    return if (x == .string) x.string else null;
}
fn gobj(v: json.Value, k: []const u8) ?json.Value {
    if (v != .object) return null;
    const x = v.object.get(k) orelse return null;
    return if (x == .null) null else x;
}
fn gbool(v: json.Value, k: []const u8) bool {
    const x = gobj(v, k) orelse return false;
    return x == .bool and x.bool;
}
fn gnum(v: json.Value, k: []const u8) ?f64 {
    const x = gobj(v, k) orelse return null;
    return switch (x) {
        .integer => |i| @floatFromInt(i),
        .float => |f| f,
        else => null,
    };
}
fn stringify(value: anytype) ![]u8 {
    return json.stringifyAlloc(A, value, .{});
}

// ---------------------------------------------------------------- Discord REST
fn rest(method: std.http.Method, path: []const u8, body: ?[]const u8, out: ?*std.ArrayList(u8)) !u16 {
    if (cfg.dry) {
        const id = dry_ids.fetchAdd(1, .monotonic);
        logf("DRY {s} {s} {s}", .{ @tagName(method), path, body orelse "" });
        if (out) |o| try o.writer().print("{{\"id\":\"dry-{d}\"}}", .{id});
        return 200;
    }
    const url = try std.mem.concat(A, u8, &.{ API, path });
    defer A.free(url);
    const auth = try std.mem.concat(A, u8, &.{ "Bot ", cfg.token });
    defer A.free(auth);
    var attempt: u8 = 0;
    while (true) : (attempt += 1) {
        var list = std.ArrayList(u8).init(A);
        defer list.deinit();
        const res = http_client.fetch(.{
            .location = .{ .url = url },
            .method = method,
            .payload = body,
            .response_storage = .{ .dynamic = &list },
            .max_append_size = 1 << 20,
            .headers = .{
                .authorization = .{ .override = auth },
                .user_agent = .{ .override = UA },
                .content_type = if (body != null) .{ .override = "application/json" } else .default,
            },
        }) catch |e| {
            logf("discord REST {s} {s} failed: {s}", .{ @tagName(method), path, @errorName(e) });
            if (attempt < 2) {
                sleepMs(1500);
                continue;
            }
            return e;
        };
        const st: u16 = @intFromEnum(res.status);
        if (st == 429 and attempt < 4) {
            var wait_ms: u64 = 1000;
            if (json.parseFromSlice(json.Value, A, list.items, .{})) |p| {
                defer p.deinit();
                if (gnum(p.value, "retry_after")) |ra| wait_ms = @intFromFloat(@min(ra, 60.0) * 1000.0 + 100.0);
            } else |_| {}
            logf("discord 429 on {s}, retry in {d} ms", .{ path, wait_ms });
            sleepMs(wait_ms);
            continue;
        }
        if (st >= 500 and attempt < 2) {
            sleepMs(1500);
            continue;
        }
        if (st >= 400) logf("discord REST {s} {s} -> {d}", .{ @tagName(method), path, st });
        if (out) |o| try o.appendSlice(list.items);
        return st;
    }
}

fn typing(channel: []const u8) void {
    const p = std.fmt.allocPrint(A, "/channels/{s}/typing", .{channel}) catch return;
    defer A.free(p);
    _ = rest(.POST, p, "", null) catch {};
}

const Ref = struct { message_id: []const u8, fail_if_not_exists: bool = false };
const AM = struct { parse: []const []const u8 = &.{}, replied_user: bool = false };
const ReplyBody = struct { content: []const u8, message_reference: Ref, allowed_mentions: AM = .{} };
const PlainBody = struct { content: []const u8, allowed_mentions: AM = .{} };

/// Post a reply to `reply_to` (or a plain message if reply_to is empty). Returns the new message id (owned) or null.
fn postMsg(channel: []const u8, reply_to: []const u8, text: []const u8) ?[]u8 {
    const body = (if (reply_to.len > 0) stringify(ReplyBody{ .content = text, .message_reference = .{ .message_id = reply_to } }) else stringify(PlainBody{ .content = text })) catch return null;
    defer A.free(body);
    const p = std.fmt.allocPrint(A, "/channels/{s}/messages", .{channel}) catch return null;
    defer A.free(p);
    var out = std.ArrayList(u8).init(A);
    defer out.deinit();
    const st = rest(.POST, p, body, &out) catch return null;
    if (st >= 300) return null;
    const parsed = json.parseFromSlice(json.Value, A, out.items, .{}) catch return null;
    defer parsed.deinit();
    const id = gs(parsed.value, "id") orelse return null;
    return A.dupe(u8, id) catch null;
}

fn editMsg(channel: []const u8, msg_id: []const u8, text: []const u8) bool {
    const body = stringify(PlainBody{ .content = text }) catch return false;
    defer A.free(body);
    const p = std.fmt.allocPrint(A, "/channels/{s}/messages/{s}", .{ channel, msg_id }) catch return false;
    defer A.free(p);
    const st = rest(.PATCH, p, body, null) catch return false;
    return st < 300;
}

/// Split at <=1900 bytes on a UTF-8 boundary.
fn chunkEnd(text: []const u8, start: usize) usize {
    var end = @min(text.len, start + 1900);
    if (end < text.len) {
        while (end > start + 1 and (text[end] & 0xC0) == 0x80) end -= 1;
        // prefer a newline in the last 300 bytes
        var i = end;
        while (i > start + 1600) : (i -= 1) {
            if (text[i - 1] == '\n') return i;
        }
    }
    return end;
}

/// Deliver an answer: edit the notice (if any) with the first chunk, reply with the rest.
fn deliver(channel: []const u8, reply_to: []const u8, notice: ?[]const u8, text_in: []const u8) void {
    const text = if (text_in.len == 0) "(empty reply)" else text_in;
    var start: usize = 0;
    var first = true;
    while (start < text.len) {
        const end = chunkEnd(text, start);
        const part = text[start..end];
        if (first and notice != null) {
            if (!editMsg(channel, notice.?, part)) {
                if (postMsg(channel, reply_to, part)) |id| A.free(id);
            }
        } else {
            if (postMsg(channel, reply_to, part)) |id| A.free(id);
        }
        first = false;
        start = end;
    }
}

// ---------------------------------------------------------------- brain (plain HTTP over the loopback forward)
const Resp = struct { status: u16, body: []u8 };

fn brainReq(method: []const u8, path: []const u8, body: []const u8, ctype: []const u8, timeout_s: i64) !Resp {
    const addr = try net.Address.parseIp4(cfg.brain_host, cfg.brain_port);
    const s = try net.tcpConnectToAddress(addr);
    defer s.close();
    setTimeouts(s.handle, timeout_s);
    const hdr = try std.fmt.allocPrint(A, "{s} {s} HTTP/1.0\r\nHost: arcis-brain\r\nUser-Agent: arcis-discord-gw\r\nContent-Type: {s}\r\nContent-Length: {d}\r\nX-Arcis-GW-Key: {s}\r\nConnection: close\r\n\r\n", .{ method, path, ctype, body.len, cfg.gw_key });
    defer A.free(hdr);
    try s.writeAll(hdr);
    try s.writeAll(body);
    var buf = std.ArrayList(u8).init(A);
    defer buf.deinit();
    var tmp: [8192]u8 = undefined;
    while (true) {
        const n = try s.read(&tmp);
        if (n == 0) break;
        try buf.appendSlice(tmp[0..n]);
        if (buf.items.len > 8 << 20) return error.ResponseTooBig;
    }
    const sep = std.mem.indexOf(u8, buf.items, "\r\n\r\n") orelse return error.BadResponse;
    if (buf.items.len < 12 or !std.mem.startsWith(u8, buf.items, "HTTP/1.")) return error.BadResponse;
    const status = std.fmt.parseInt(u16, buf.items[9..12], 10) catch return error.BadResponse;
    return .{ .status = status, .body = try A.dupe(u8, buf.items[sep + 4 ..]) };
}

const BrainMsg = struct {
    id: []const u8,
    channel_id: []const u8,
    author_id: []const u8,
    author_name: []const u8,
    is_dm: bool,
    content: []const u8,
    replay: bool = false,
};

const Answer = union(enum) { reply: []u8, down, failed };

/// Ask the brain. `down` means queue it (brain or its chat path unreachable).
fn askBrain(m: BrainMsg) Answer {
    const body = stringify(m) catch return .failed;
    defer A.free(body);
    const r = brainReq("POST", "/discord/message", body, "application/json", @intCast(cfg.max_wait_s + 60)) catch |e| {
        logf("brain call failed ({s}); treating as down", .{@errorName(e)});
        return .down;
    };
    defer A.free(r.body);
    if (r.status == 503 or r.status == 502) return .down;
    const parsed = json.parseFromSlice(json.Value, A, r.body, .{}) catch return .failed;
    defer parsed.deinit();
    if (gbool(parsed.value, "down")) return .down;
    if (gs(parsed.value, "reply")) |rep| {
        const d = A.dupe(u8, rep) catch return .failed;
        return .{ .reply = d };
    }
    return .failed;
}

// ---------------------------------------------------------------- conversation log (local, synced back)
const ConvLine = struct {
    t: i64,
    id: []const u8,
    channel_id: []const u8,
    author_id: []const u8,
    author: []const u8,
    dm: bool,
    content: []const u8,
    reply: []const u8,
    mode: []const u8,
    ms: i64,
};

fn convLog(line: ConvLine) void {
    const s = stringify(line) catch return;
    defer A.free(s);
    const p = path2(cfg.dir, "log/conv.jsonl") catch return;
    defer A.free(p);
    conv_mu.lock();
    defer conv_mu.unlock();
    const f = std.fs.cwd().createFile(p, .{ .truncate = false, .mode = 0o600 }) catch return;
    defer f.close();
    f.seekFromEnd(0) catch return;
    f.writeAll(s) catch return;
    f.writeAll("\n") catch return;
}

// ---------------------------------------------------------------- queue (brain down)
const QItem = struct {
    id: []const u8,
    channel_id: []const u8,
    author_id: []const u8,
    author_name: []const u8,
    is_dm: bool,
    content: []const u8,
    notice_id: []const u8 = "",
    t: i64 = 0,
};

fn enqueue(job: *Job, notice_in: ?[]const u8) void {
    var notice_owned: ?[]u8 = null;
    defer if (notice_owned) |n| A.free(n);
    var notice: []const u8 = "";
    if (notice_in) |n| {
        _ = editMsg(job.channel_id, n, QUEUED_TEXT);
        notice = n;
    } else {
        notice_owned = postMsg(job.channel_id, job.id, QUEUED_TEXT);
        if (notice_owned) |n| notice = n;
    }
    const q = QItem{ .id = job.id, .channel_id = job.channel_id, .author_id = job.author_id, .author_name = job.author_name, .is_dm = job.is_dm, .content = job.content, .notice_id = notice, .t = std.time.milliTimestamp() };
    const s = stringify(q) catch return;
    defer A.free(s);
    const name = std.fmt.allocPrint(A, "queue/{s}.json", .{job.id}) catch return;
    defer A.free(name);
    const p = path2(cfg.dir, name) catch return;
    defer A.free(p);
    queue_mu.lock();
    defer queue_mu.unlock();
    const f = std.fs.cwd().createFile(p, .{ .mode = 0o600 }) catch |e| {
        logf("queue write failed: {s}", .{@errorName(e)});
        return;
    };
    defer f.close();
    f.writeAll(s) catch {};
    logf("queued message {s} (brain down)", .{job.id});
    convLog(.{ .t = std.time.milliTimestamp(), .id = job.id, .channel_id = job.channel_id, .author_id = job.author_id, .author = job.author_name, .dm = job.is_dm, .content = job.content, .reply = "", .mode = "queued", .ms = 0 });
}

/// Deliver queued messages in order while the brain stays up. Single caller (health thread).
fn drainQueue() void {
    const qdir_p = path2(cfg.dir, "queue") catch return;
    defer A.free(qdir_p);
    var names = std.ArrayList([]u8).init(A);
    defer {
        for (names.items) |n| A.free(n);
        names.deinit();
    }
    {
        queue_mu.lock();
        defer queue_mu.unlock();
        var d = std.fs.cwd().openDir(qdir_p, .{ .iterate = true }) catch return;
        defer d.close();
        var it = d.iterate();
        while (it.next() catch null) |e| {
            if (e.kind == .file and std.mem.endsWith(u8, e.name, ".json"))
                names.append(A.dupe(u8, e.name) catch continue) catch {};
        }
    }
    if (names.items.len == 0) return;
    std.mem.sort([]u8, names.items, {}, struct {
        fn lt(_: void, a: []u8, b: []u8) bool {
            if (a.len != b.len) return a.len < b.len; // snowflakes: shorter = older
            return std.mem.lessThan(u8, a, b);
        }
    }.lt);
    logf("brain is back: delivering {d} queued message(s)", .{names.items.len});
    for (names.items) |n| {
        if (!brain_up.load(.acquire)) return;
        const p = path2(qdir_p, n) catch continue;
        defer A.free(p);
        const data = std.fs.cwd().readFileAlloc(A, p, 1 << 20) catch continue;
        defer A.free(data);
        const parsed = json.parseFromSlice(QItem, A, data, .{ .ignore_unknown_fields = true, .allocate = .alloc_always }) catch {
            logf("bad queue file {s}; leaving it", .{n});
            continue;
        };
        defer parsed.deinit();
        const q = parsed.value;
        const t0 = std.time.milliTimestamp();
        typing(q.channel_id);
        const ans = askBrain(.{ .id = q.id, .channel_id = q.channel_id, .author_id = q.author_id, .author_name = q.author_name, .is_dm = q.is_dm, .content = q.content, .replay = true });
        switch (ans) {
            .down => {
                brain_up.store(false, .release);
                return;
            },
            .failed => {
                deliver(q.channel_id, q.id, if (q.notice_id.len > 0) q.notice_id else null, "Arcis came back but hit an error answering this one. Please send it again.");
            },
            .reply => |rep| {
                defer A.free(rep);
                deliver(q.channel_id, q.id, if (q.notice_id.len > 0) q.notice_id else null, rep);
                convLog(.{ .t = std.time.milliTimestamp(), .id = q.id, .channel_id = q.channel_id, .author_id = q.author_id, .author = q.author_name, .dm = q.is_dm, .content = q.content, .reply = rep, .mode = "queued-delivered", .ms = std.time.milliTimestamp() - t0 });
            },
        }
        queue_mu.lock();
        std.fs.cwd().deleteFile(p) catch {};
        queue_mu.unlock();
        logf("delivered queued message {s}", .{q.id});
    }
}

// ---------------------------------------------------------------- message jobs
const Job = struct {
    id: []u8,
    channel_id: []u8,
    author_id: []u8,
    author_name: []u8,
    content: []u8,
    is_dm: bool,
    t0: i64,
    done: std.Thread.ResetEvent = .{},
    answer: Answer = .failed,
    refs: std.atomic.Value(u8) = std.atomic.Value(u8).init(1),

    fn release(self: *Job) void {
        if (self.refs.fetchSub(1, .acq_rel) != 1) return;
        switch (self.answer) {
            .reply => |r| A.free(r),
            else => {},
        }
        A.free(self.id);
        A.free(self.channel_id);
        A.free(self.author_id);
        A.free(self.author_name);
        A.free(self.content);
        A.destroy(self);
    }
    fn msg(self: *Job) BrainMsg {
        return .{ .id = self.id, .channel_id = self.channel_id, .author_id = self.author_id, .author_name = self.author_name, .is_dm = self.is_dm, .content = self.content };
    }
};

fn brainThread(job: *Job) void {
    job.answer = askBrain(job.msg());
    job.done.set();
    job.release();
}

fn worker(job: *Job) void {
    defer _ = workers.fetchSub(1, .monotonic);
    defer job.release();
    typing(job.channel_id); // instant "Arcis is typing…"
    if (!brain_up.load(.acquire)) {
        enqueue(job, null);
        return;
    }
    _ = job.refs.fetchAdd(1, .acq_rel);
    if (std.Thread.spawn(.{}, brainThread, .{job})) |t| t.detach() else |_| {
        brainThread(job);
    }
    var notice: ?[]u8 = null;
    defer if (notice) |n| A.free(n);
    var mode: []const u8 = "direct";
    if (job.done.timedWait(cfg.hold_ms * std.time.ns_per_ms)) |_| {} else |_| {
        notice = postMsg(job.channel_id, job.id, HOLD_TEXT);
        mode = "held";
        const deadline = job.t0 + @as(i64, @intCast(cfg.max_wait_s * 1000));
        while (std.time.milliTimestamp() < deadline) {
            typing(job.channel_id);
            if (job.done.timedWait(8 * std.time.ns_per_s)) |_| break else |_| {}
        }
    }
    if (!job.done.isSet()) {
        deliver(job.channel_id, job.id, notice, TIMEOUT_TEXT);
        convLog(.{ .t = std.time.milliTimestamp(), .id = job.id, .channel_id = job.channel_id, .author_id = job.author_id, .author = job.author_name, .dm = job.is_dm, .content = job.content, .reply = "", .mode = "timeout", .ms = std.time.milliTimestamp() - job.t0 });
        return;
    }
    switch (job.answer) {
        .down => {
            brain_up.store(false, .release);
            enqueue(job, notice);
        },
        .failed => deliver(job.channel_id, job.id, notice, "Arcis Bot hit an error answering that. Try again in a moment."),
        .reply => |rep| {
            deliver(job.channel_id, job.id, notice, rep);
            const ms = std.time.milliTimestamp() - job.t0;
            logf("answered {s} mode={s} in {d} ms", .{ job.id, mode, ms });
            convLog(.{ .t = std.time.milliTimestamp(), .id = job.id, .channel_id = job.channel_id, .author_id = job.author_id, .author = job.author_name, .dm = job.is_dm, .content = job.content, .reply = rep, .mode = mode, .ms = ms });
        },
    }
}

/// Strip <@id> and <@!id> mentions of this bot.
fn stripMention(content: []const u8) ![]u8 {
    var out = std.ArrayList(u8).init(A);
    errdefer out.deinit();
    const a = try std.fmt.allocPrint(A, "<@{s}>", .{bot_id});
    defer A.free(a);
    const b = try std.fmt.allocPrint(A, "<@!{s}>", .{bot_id});
    defer A.free(b);
    var i: usize = 0;
    while (i < content.len) {
        if (bot_id.len > 0 and std.mem.startsWith(u8, content[i..], a)) {
            i += a.len;
        } else if (bot_id.len > 0 and std.mem.startsWith(u8, content[i..], b)) {
            i += b.len;
        } else {
            try out.append(content[i]);
            i += 1;
        }
    }
    const trimmed = std.mem.trim(u8, out.items, " \t\r\n");
    const r = try A.dupe(u8, trimmed);
    out.deinit();
    return r;
}

/// MESSAGE_CREATE payload (`d`). Only DMs and @mentions of the bot are handled (same as the old bridge).
fn onMessage(d: json.Value) void {
    const author = gobj(d, "author") orelse return;
    if (gbool(author, "bot")) return;
    const aid = gs(author, "id") orelse return;
    if (bot_id.len > 0 and std.mem.eql(u8, aid, bot_id)) return;
    const is_dm = gobj(d, "guild_id") == null;
    var mentioned = false;
    if (gobj(d, "mentions")) |ms| {
        if (ms == .array) for (ms.array.items) |m| {
            if (gs(m, "id")) |mid| if (std.mem.eql(u8, mid, bot_id)) {
                mentioned = true;
            };
        };
    }
    if (!is_dm and !mentioned) return;
    const id = gs(d, "id") orelse return;
    const ch = gs(d, "channel_id") orelse return;
    const content = stripMention(gs(d, "content") orelse "") catch return;
    if (workers.load(.monotonic) >= cfg.max_workers) {
        A.free(content);
        if (postMsg(ch, id, "I'm handling a lot of messages right now. Try again in a minute.")) |x| A.free(x);
        return;
    }
    const job = A.create(Job) catch return;
    job.* = .{
        .id = A.dupe(u8, id) catch return,
        .channel_id = A.dupe(u8, ch) catch return,
        .author_id = A.dupe(u8, aid) catch return,
        .author_name = A.dupe(u8, gs(author, "username") orelse "") catch return,
        .content = content,
        .is_dm = is_dm,
        .t0 = std.time.milliTimestamp(),
    };
    _ = workers.fetchAdd(1, .monotonic);
    if (std.Thread.spawn(.{}, worker, .{job})) |t| t.detach() else |_| worker(job);
}

// ---------------------------------------------------------------- websocket over TLS
const Ws = struct {
    stream: net.Stream,
    tc: *tls.Client,
    wmu: std.Thread.Mutex = .{},
    closed: std.atomic.Value(bool) = std.atomic.Value(bool).init(false),

    fn readExact(self: *Ws, buf: []u8) !void {
        var got: usize = 0;
        while (got < buf.len) {
            const n = try self.tc.read(self.stream, buf[got..]);
            if (n == 0) return error.EndOfStream;
            got += n;
        }
    }
    fn sendFrame(self: *Ws, op: u8, payload: []const u8) !void {
        var hdr: [14]u8 = undefined;
        var hl: usize = 2;
        hdr[0] = 0x80 | op;
        if (payload.len < 126) {
            hdr[1] = 0x80 | @as(u8, @intCast(payload.len));
        } else if (payload.len < 65536) {
            hdr[1] = 0x80 | 126;
            std.mem.writeInt(u16, hdr[2..4], @intCast(payload.len), .big);
            hl = 4;
        } else {
            hdr[1] = 0x80 | 127;
            std.mem.writeInt(u64, hdr[2..10], payload.len, .big);
            hl = 10;
        }
        var mask: [4]u8 = undefined;
        std.crypto.random.bytes(&mask);
        @memcpy(hdr[hl .. hl + 4], &mask);
        hl += 4;
        const buf = try A.alloc(u8, hl + payload.len);
        defer A.free(buf);
        @memcpy(buf[0..hl], hdr[0..hl]);
        for (payload, 0..) |c, i| buf[hl + i] = c ^ mask[i % 4];
        self.wmu.lock();
        defer self.wmu.unlock();
        if (self.closed.load(.acquire)) return error.WsClosed;
        try self.tc.writeAll(self.stream, buf);
    }
    fn kill(self: *Ws) void {
        self.closed.store(true, .release);
        posix.shutdown(self.stream.handle, .both) catch {};
    }
    /// Read one complete text/binary message into `out`. Answers pings; returns error.WsClosed on close.
    fn readMsg(self: *Ws, out: *std.ArrayList(u8)) !void {
        out.clearRetainingCapacity();
        while (true) {
            var h: [2]u8 = undefined;
            try self.readExact(&h);
            const fin = h[0] & 0x80 != 0;
            const op = h[0] & 0x0f;
            var len: u64 = h[1] & 0x7f;
            if (len == 126) {
                var b: [2]u8 = undefined;
                try self.readExact(&b);
                len = std.mem.readInt(u16, &b, .big);
            } else if (len == 127) {
                var b: [8]u8 = undefined;
                try self.readExact(&b);
                len = std.mem.readInt(u64, &b, .big);
            }
            var mask: ?[4]u8 = null;
            if (h[1] & 0x80 != 0) {
                var m: [4]u8 = undefined;
                try self.readExact(&m);
                mask = m;
            }
            if (len > 32 * 1024 * 1024) return error.FrameTooBig;
            const ln: usize = @intCast(len);
            if (op >= 8) {
                const p = try A.alloc(u8, ln);
                defer A.free(p);
                try self.readExact(p);
                if (mask) |m| for (p, 0..) |*c, i| {
                    c.* ^= m[i % 4];
                };
                if (op == 9) try self.sendFrame(10, p);
                if (op == 8) {
                    if (ln >= 2) last_close.store(std.mem.readInt(u16, p[0..2], .big), .release);
                    return error.WsClosed;
                }
                continue;
            }
            const start = out.items.len;
            try out.resize(start + ln);
            try self.readExact(out.items[start..]);
            if (mask) |m| for (out.items[start..], 0..) |*c, i| {
                c.* ^= m[i % 4];
            };
            if (fin) return;
        }
    }
};

fn wsConnect(host: []const u8) !*Ws {
    const stream = try net.tcpConnectToHost(A, host, 443);
    errdefer stream.close();
    setTimeouts(stream.handle, 120); // a link silent for 2 min (heartbeats are ~41 s) is dead
    const tc = try A.create(tls.Client);
    errdefer A.destroy(tc);
    tc.* = try tls.Client.init(stream, .{ .host = .{ .explicit = host }, .ca = .{ .bundle = bundle } });
    var keyraw: [16]u8 = undefined;
    std.crypto.random.bytes(&keyraw);
    var key: [24]u8 = undefined;
    _ = std.base64.standard.Encoder.encode(&key, &keyraw);
    const req = try std.fmt.allocPrint(A, "GET /?v=10&encoding=json HTTP/1.1\r\nHost: {s}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {s}\r\nSec-WebSocket-Version: 13\r\nUser-Agent: {s}\r\n\r\n", .{ host, key, UA });
    defer A.free(req);
    try tc.writeAll(stream, req);
    var hb: [8192]u8 = undefined;
    var n: usize = 0;
    while (n < hb.len) {
        const r = try tc.read(stream, hb[n .. n + 1]);
        if (r == 0) return error.EndOfStream;
        n += 1;
        if (n >= 4 and std.mem.eql(u8, hb[n - 4 .. n], "\r\n\r\n")) break;
    }
    if (!std.mem.startsWith(u8, hb[0..n], "HTTP/1.1 101")) {
        logf("websocket upgrade refused: {s}", .{hb[0..@min(n, 40)]});
        return error.UpgradeFailed;
    }
    const ws = try A.create(Ws);
    ws.* = .{ .stream = stream, .tc = tc };
    return ws;
}

fn wsFree(ws: *Ws) void {
    ws.stream.close();
    A.destroy(ws.tc);
    A.destroy(ws);
}

const Hb = struct {
    ws: *Ws,
    interval_ms: u64,
    stop: std.atomic.Value(bool) = std.atomic.Value(bool).init(false),
    acked: std.atomic.Value(bool) = std.atomic.Value(bool).init(true),
};

fn sendHeartbeat(ws: *Ws) !void {
    var buf: [64]u8 = undefined;
    const s = seq.load(.acquire);
    const msg = if (s < 0) "{\"op\":1,\"d\":null}" else try std.fmt.bufPrint(&buf, "{{\"op\":1,\"d\":{d}}}", .{s});
    try ws.sendFrame(1, msg);
}

fn hbLoop(hb: *Hb) void {
    var wait = std.crypto.random.intRangeAtMost(u64, 500, hb.interval_ms);
    while (!hb.stop.load(.acquire)) {
        var slept: u64 = 0;
        while (slept < wait and !hb.stop.load(.acquire)) : (slept += 250) sleepMs(250);
        if (hb.stop.load(.acquire)) return;
        if (!hb.acked.swap(false, .acq_rel)) {
            logf("heartbeat not acknowledged; reconnecting", .{});
            hb.ws.kill();
            return;
        }
        sendHeartbeat(hb.ws) catch {
            hb.ws.kill();
            return;
        };
        wait = hb.interval_ms;
    }
}

const Identify = struct {
    op: u8 = 2,
    d: struct {
        token: []const u8,
        intents: u32,
        properties: struct { os: []const u8 = "linux", browser: []const u8 = "arcis-discord-gw", device: []const u8 = "arcis-discord-gw" } = .{},
    },
};
const Resume = struct {
    op: u8 = 6,
    d: struct { token: []const u8, session_id: []const u8, seq: i64 },
};

var ready_ok = std.atomic.Value(bool).init(false);

fn clearSession() void {
    if (session_id) |s| A.free(s);
    if (resume_host) |s| A.free(s);
    session_id = null;
    resume_host = null;
}

fn hostFromUrl(url: []const u8) []const u8 {
    var u = url;
    if (std.mem.startsWith(u8, u, "wss://")) u = u[6..];
    if (std.mem.indexOfAny(u8, u, "/?")) |i| u = u[0..i];
    return u;
}

fn runSession() !void {
    const resuming = session_id != null and resume_host != null and seq.load(.acquire) >= 0;
    const host = if (resuming) resume_host.? else "gateway.discord.gg";
    const ws = try wsConnect(host);
    defer wsFree(ws);
    var msg = std.ArrayList(u8).init(A);
    defer msg.deinit();
    try ws.readMsg(&msg);
    var interval: u64 = 41250;
    {
        const p = try json.parseFromSlice(json.Value, A, msg.items, .{});
        defer p.deinit();
        if (gnum(p.value, "op") != 10) return error.NoHello;
        if (gobj(p.value, "d")) |d| if (gnum(d, "heartbeat_interval")) |hi| {
            interval = @intFromFloat(hi);
        };
    }
    var hb = Hb{ .ws = ws, .interval_ms = interval };
    const hbt = try std.Thread.spawn(.{}, hbLoop, .{&hb});
    defer {
        hb.stop.store(true, .release);
        ws.kill();
        hbt.join();
    }
    if (resuming) {
        const s = try stringify(Resume{ .d = .{ .token = cfg.token, .session_id = session_id.?, .seq = seq.load(.acquire) } });
        defer A.free(s);
        try ws.sendFrame(1, s);
        logf("gateway: resuming session", .{});
    } else {
        const s = try stringify(Identify{ .d = .{ .token = cfg.token, .intents = cfg.intents } });
        defer A.free(s);
        try ws.sendFrame(1, s);
    }
    while (true) {
        try ws.readMsg(&msg);
        const p = json.parseFromSlice(json.Value, A, msg.items, .{}) catch continue;
        defer p.deinit();
        const v = p.value;
        const op: i64 = @intFromFloat(gnum(v, "op") orelse -1);
        switch (op) {
            0 => {
                if (gnum(v, "s")) |s| seq.store(@intFromFloat(s), .release);
                const t = gs(v, "t") orelse continue;
                const d = gobj(v, "d") orelse continue;
                if (std.mem.eql(u8, t, "MESSAGE_CREATE")) {
                    onMessage(d);
                } else if (std.mem.eql(u8, t, "READY")) {
                    clearSession();
                    if (gs(d, "session_id")) |sid| session_id = A.dupe(u8, sid) catch null;
                    if (gs(d, "resume_gateway_url")) |ru| resume_host = A.dupe(u8, hostFromUrl(ru)) catch null;
                    var name: []const u8 = "?";
                    var guilds: usize = 0;
                    if (gobj(d, "user")) |u| {
                        if (gs(u, "id")) |uid| {
                            const n = @min(uid.len, bot_id_buf.len);
                            @memcpy(bot_id_buf[0..n], uid[0..n]);
                            bot_id = bot_id_buf[0..n];
                        }
                        name = gs(u, "username") orelse "?";
                    }
                    if (gobj(d, "guilds")) |g| if (g == .array) {
                        guilds = g.array.items.len;
                    };
                    ready_ok.store(true, .release);
                    logf("gateway READY as {s} id={s} guilds={d} (zig gateway, brain {s}:{d})", .{ name, bot_id, guilds, cfg.brain_host, cfg.brain_port });
                } else if (std.mem.eql(u8, t, "RESUMED")) {
                    ready_ok.store(true, .release);
                    logf("gateway RESUMED", .{});
                }
            },
            1 => sendHeartbeat(ws) catch return error.WsClosed,
            7 => {
                logf("gateway asked us to reconnect", .{});
                return;
            },
            9 => {
                const resumable = gbool(v, "d");
                logf("gateway: invalid session (resumable={})", .{resumable});
                if (!resumable) clearSession();
                sleepMs(std.crypto.random.intRangeAtMost(u64, 1000, 5000));
                return;
            },
            11 => hb.acked.store(true, .release),
            else => {},
        }
    }
}

// ---------------------------------------------------------------- background loops
fn healthLoop() void {
    var was_up = false;
    var tick: u32 = 0;
    while (true) : (tick += 1) {
        var up = false;
        if (brainReq("GET", "/discord/health", "", "text/plain", 6)) |r| {
            up = r.status == 200;
            A.free(r.body);
        } else |_| {}
        brain_up.store(up, .release);
        if (up != was_up or tick == 0) logf("brain is {s}", .{if (up) "UP" else "DOWN"});
        was_up = up;
        if (up) drainQueue();
        sleepMs(if (up) 10_000 else 5_000);
    }
}

fn forwardLoop() void {
    var dm_channel: ?[]u8 = null;
    var dm_for: ?[]u8 = null;
    while (true) {
        sleepMs(60_000);
        if (!brain_up.load(.acquire) or (!cfg.no_gateway and !ready_ok.load(.acquire))) continue;
        const r = brainReq("GET", "/discord/forward", "", "text/plain", 20) catch continue;
        defer A.free(r.body);
        if (r.status != 200) continue;
        const p = json.parseFromSlice(json.Value, A, r.body, .{}) catch continue;
        defer p.deinit();
        const pin = gs(p.value, "pin") orelse continue;
        const items = gobj(p.value, "items") orelse continue;
        if (items != .array or items.array.items.len == 0) continue;
        if (dm_for == null or !std.mem.eql(u8, dm_for.?, pin)) {
            const body = std.fmt.allocPrint(A, "{{\"recipient_id\":\"{s}\"}}", .{pin}) catch continue;
            defer A.free(body);
            var out = std.ArrayList(u8).init(A);
            defer out.deinit();
            const st = rest(.POST, "/users/@me/channels", body, &out) catch continue;
            if (st >= 300) continue;
            const cp = json.parseFromSlice(json.Value, A, out.items, .{}) catch continue;
            defer cp.deinit();
            const cid = gs(cp.value, "id") orelse continue;
            if (dm_channel) |x| A.free(x);
            if (dm_for) |x| A.free(x);
            dm_channel = A.dupe(u8, cid) catch null;
            dm_for = A.dupe(u8, pin) catch null;
            if (dm_channel == null or dm_for == null) continue;
        }
        var last_t: f64 = 0;
        var sent: usize = 0;
        for (items.array.items) |it| {
            const text = gs(it, "text") orelse continue;
            if (postMsg(dm_channel.?, "", text[0..@min(text.len, 1990)])) |x| {
                A.free(x);
                sent += 1;
                last_t = @max(last_t, gnum(it, "t") orelse 0);
            } else break;
        }
        if (sent > 0) {
            const ack = std.fmt.allocPrint(A, "{{\"last_t\":{d}}}", .{@as(i64, @intFromFloat(last_t))}) catch continue;
            defer A.free(ack);
            if (brainReq("POST", "/discord/forward/ack", ack, "application/json", 10)) |ar| A.free(ar.body) else |_| {}
            logf("forwarded {d} inbox item(s) to the owner DM", .{sent});
        }
    }
}

fn syncLoop() void {
    const logp = path2(cfg.dir, "log/conv.jsonl") catch return;
    const offp = path2(cfg.dir, "log/sync.offset") catch return;
    while (true) {
        sleepMs(30_000);
        if (!brain_up.load(.acquire)) continue;
        var off: u64 = 0;
        if (std.fs.cwd().readFileAlloc(A, offp, 64)) |s| {
            defer A.free(s);
            off = std.fmt.parseInt(u64, std.mem.trim(u8, s, " \n"), 10) catch 0;
        } else |_| {}
        const f = std.fs.cwd().openFile(logp, .{}) catch continue;
        defer f.close();
        const size = f.getEndPos() catch continue;
        if (size < off) off = 0; // log was rotated
        if (size == off) continue;
        const n: usize = @intCast(@min(size - off, 256 * 1024));
        const buf = A.alloc(u8, n) catch continue;
        defer A.free(buf);
        const got = f.preadAll(buf, off) catch continue;
        const last_nl = std.mem.lastIndexOfScalar(u8, buf[0..got], '\n') orelse continue;
        const chunk = buf[0 .. last_nl + 1];
        const r = brainReq("POST", "/discord/sync", chunk, "application/x-ndjson", 20) catch continue;
        A.free(r.body);
        if (r.status != 200) continue;
        var ob: [32]u8 = undefined;
        const os = std.fmt.bufPrint(&ob, "{d}\n", .{off + chunk.len}) catch continue;
        std.fs.cwd().writeFile(.{ .sub_path = offp, .data = os }) catch {};
    }
}

/// Test-only: accept fake MESSAGE_CREATE `d` objects (one JSON per line) on 127.0.0.1:GW_INJECT_PORT.
fn injectLoop() void {
    const addr = net.Address.parseIp4("127.0.0.1", cfg.inject_port) catch return;
    var srv = addr.listen(.{ .reuse_address = true }) catch |e| {
        logf("inject listen failed: {s}", .{@errorName(e)});
        return;
    };
    logf("TEST inject port 127.0.0.1:{d} open", .{cfg.inject_port});
    while (true) {
        const c = srv.accept() catch continue;
        defer c.stream.close();
        var buf = std.ArrayList(u8).init(A);
        defer buf.deinit();
        var tmp: [4096]u8 = undefined;
        while (std.mem.indexOfScalar(u8, buf.items, '\n') == null and buf.items.len < 65536) {
            const n = c.stream.read(&tmp) catch break;
            if (n == 0) break;
            buf.appendSlice(tmp[0..n]) catch break;
        }
        const p = json.parseFromSlice(json.Value, A, buf.items, .{}) catch {
            _ = c.stream.write("bad json\n") catch {};
            continue;
        };
        defer p.deinit();
        onMessage(p.value);
        _ = c.stream.write("ok\n") catch {};
    }
}

// ---------------------------------------------------------------- main
pub fn main() !void {
    cfg.dir = env("GW_DIR") orelse "data";
    cfg.brain_host = env("GW_BRAIN_HOST") orelse "127.0.0.1";
    cfg.brain_port = envInt(u16, "GW_BRAIN_PORT", 18152);
    cfg.hold_ms = envInt(u64, "GW_HOLD_MS", 8000);
    cfg.max_wait_s = envInt(u64, "GW_MAX_WAIT_S", 900);
    cfg.intents = envInt(u32, "GW_INTENTS", cfg.intents);
    cfg.dry = envBool("GW_DRY");
    cfg.no_gateway = envBool("GW_NO_GATEWAY");
    cfg.inject_port = envInt(u16, "GW_INJECT_PORT", 0);
    cfg.max_workers = envInt(u32, "GW_MAX_WORKERS", 24);
    if (env("GW_BOT_ID")) |b| {
        const n = @min(b.len, bot_id_buf.len);
        @memcpy(bot_id_buf[0..n], b[0..n]);
        bot_id = bot_id_buf[0..n];
    }

    // one gateway per data dir (and so per token) at a time
    std.fs.cwd().makePath(cfg.dir) catch {};
    const lockp = try path2(cfg.dir, "gw.lock");
    const lf = try std.fs.cwd().createFile(lockp, .{ .truncate = false, .mode = 0o600 });
    posix.flock(lf.handle, posix.LOCK.EX | posix.LOCK.NB) catch {
        logf("another arcis-discord-gw holds {s}; exiting", .{lockp});
        std.process.exit(0);
    };
    for ([_][]const u8{ "queue", "log" }) |sub| {
        const p = try path2(cfg.dir, sub);
        std.fs.cwd().makePath(p) catch {};
    }

    if (env("GW_KEY_FILE")) |kp| cfg.gw_key = readSecret(kp) catch "";
    if (!cfg.dry) {
        const tp = env("GW_TOKEN_FILE") orelse {
            logf("GW_TOKEN_FILE is not set", .{});
            std.process.exit(2);
        };
        cfg.token = readSecret(tp) catch |e| {
            logf("cannot read the bot token file: {s}", .{@errorName(e)});
            std.process.exit(2);
        };
    }
    try bundle.rescan(A);
    http_client = .{ .allocator = A };
    http_client.ca_bundle = bundle;
    http_client.next_https_rescan_certs = false;

    if (envBool("GW_SELFTEST")) {
        // read-only check of the REST path (TLS + bot auth): GET /users/@me, then exit
        var out = std.ArrayList(u8).init(A);
        defer out.deinit();
        const st = rest(.GET, "/users/@me", null, &out) catch |e| {
            logf("SELFTEST REST failed: {s}", .{@errorName(e)});
            std.process.exit(1);
        };
        var uname: []const u8 = "?";
        const parsed = json.parseFromSlice(json.Value, A, out.items, .{}) catch null;
        if (parsed) |pv| uname = gs(pv.value, "username") orelse "?";
        logf("SELFTEST REST GET /users/@me -> {d} (bot {s})", .{ st, uname });
        std.process.exit(if (st == 200) 0 else 1);
    }
    logf("arcis-discord-gw starting (dir={s} brain={s}:{d} hold={d}ms max_wait={d}s dry={} gateway={})", .{ cfg.dir, cfg.brain_host, cfg.brain_port, cfg.hold_ms, cfg.max_wait_s, cfg.dry, !cfg.no_gateway });
    (try std.Thread.spawn(.{}, healthLoop, .{})).detach();
    (try std.Thread.spawn(.{}, forwardLoop, .{})).detach();
    (try std.Thread.spawn(.{}, syncLoop, .{})).detach();
    if (cfg.inject_port != 0) (try std.Thread.spawn(.{}, injectLoop, .{})).detach();

    if (cfg.no_gateway) {
        while (true) sleepMs(3_600_000);
    }
    var backoff: u64 = 1000;
    while (true) {
        ready_ok.store(false, .release);
        last_close.store(0, .release);
        runSession() catch |e| logf("gateway session ended: {s} (close code {d})", .{ @errorName(e), last_close.load(.acquire) });
        const code = last_close.load(.acquire);
        switch (code) {
            4004 => fatal("the bot token was rejected (4004)"),
            4010, 4011, 4012, 4013 => fatal("gateway refused our identify settings"),
            4014 => fatal("disallowed intents (4014): enable the needed intents in the Discord developer portal"),
            4007, 4009 => clearSession(),
            else => {},
        }
        if (ready_ok.load(.acquire)) backoff = 1000;
        sleepMs(backoff);
        backoff = @min(backoff * 2, 60_000);
    }
}

fn fatal(why: []const u8) noreturn {
    logf("FATAL: {s}; not reconnecting (remove {s}/FATAL after fixing)", .{ why, cfg.dir });
    const p = path2(cfg.dir, "FATAL") catch std.process.exit(4);
    std.fs.cwd().writeFile(.{ .sub_path = p, .data = why }) catch {};
    std.process.exit(4);
}
