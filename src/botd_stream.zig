//! Track A: streaming chat for arcis-botd.
//!
//!   POST /chat/stream {session, message, memory?, think?: auto|on|off, check?: bool}
//!   -> text/event-stream: OpenAI-style `data: {chunk}` lines relayed as they arrive, then
//!      `data: {"arcis_done":true,"reply":..,"memory":[ids],"session":..}` and `data: [DONE]`.
//!
//! Goes through the chat-quality gateway (cfg.chatq, default http://127.0.0.1:8150: routing
//! qwen3-4b <-> gpt-oss-20b, thinking toggle, answer check, rolling summaries). Local-first fallback:
//! if the gateway fails before the first byte, the same request goes to the engine (cfg.engine) with
//! cfg.model and no extras. History and memory handling match POST /chat (same hearth files, same
//! memory:false isolation for coven members). Loopback only; no keys, wallets or orders.
const std = @import("std");
const Io = std.Io;
const Allocator = std.mem.Allocator;
const botd = @import("arcis_botd.zig");

/// Turns of session history sent upstream; the gateway compacts long ones (rolling summary).
pub const stream_history: usize = 200;

const Opts = struct { think: []const u8, check: bool, key: []const u8, compact: bool = true };
const UpBody = struct {
    model: []const u8,
    messages: []const botd.Msg,
    stream: bool = true,
    max_tokens: u32 = 1200,
    arcis: ?Opts = null,
};

fn errJson(req: *std.http.Server.Request, a: Allocator, status: std.http.Status, msg: []const u8) !void {
    const s = try std.json.Stringify.valueAlloc(a, .{ .@"error" = msg }, .{});
    try req.respond(s, .{ .status = status, .keep_alive = false, .extra_headers = &.{.{ .name = "content-type", .value = "application/json" }} });
}

pub fn validThink(t: []const u8) bool {
    return std.mem.eql(u8, t, "auto") or std.mem.eql(u8, t, "on") or std.mem.eql(u8, t, "off");
}

/// Hook for arcis_botd.handle(): returns true when the request was handled here.
pub fn route(bot: *botd.Bot, a: Allocator, req: *std.http.Server.Request, method: std.http.Method, path: []const u8, body: []const u8) !bool {
    if (!(method == .POST and std.mem.eql(u8, path, "/chat/stream"))) return false;
    const In = struct { session: []const u8 = "default", message: []const u8 = "", memory: bool = true, think: []const u8 = "auto", check: bool = false };
    const in = std.json.parseFromSliceLeaky(In, a, body, .{ .ignore_unknown_fields = true }) catch {
        try errJson(req, a, .bad_request, "bad_json");
        return true;
    };
    if (in.message.len == 0 or in.message.len > 16000) {
        try errJson(req, a, .bad_request, "bad_message");
        return true;
    }
    if (!validThink(in.think)) {
        try errJson(req, a, .bad_request, "bad_think");
        return true;
    }
    const session = botd.sanitize(a, if (in.session.len == 0) "default" else in.session) catch {
        try errJson(req, a, .bad_request, "bad_id");
        return true;
    };
    const spath = try std.fmt.allocPrint(a, "sessions/{s}.json", .{session});
    // goj30: "/calc ..." is answered by the deterministic calculator (one SSE chunk), never by a model.
    if (try botd.calc.command(a, in.message)) |ans| {
        try bot.appendTurn(a, spath, in.message, ans);
        try oneShot(req, a, session, ans, "calculator");
        return true;
    }
    // goj30: "/plan ..." parks a plan behind a confirm (owner only), same as POST /chat.
    if (try botd.planCommand(bot, a, in.message, in.memory)) |ans| {
        if (in.memory) try bot.appendTurn(a, spath, in.message, ans);
        try oneShot(req, a, session, ans, "plan-gate");
        return true;
    }
    // goj30: "/call ..." records a paper call (owner only), same as POST /chat.
    if (try botd.decisions.callCommand(bot, a, in.message, "chat")) |ans0| {
        const ans = if (in.memory) ans0 else "Recording paper calls is owner-only.";
        if (in.memory) try bot.appendTurn(a, spath, in.message, ans);
        try oneShot(req, a, session, ans, "decision-log");
        return true;
    }
    bot.mu.lockUncancelable(bot.io);
    const facts = bot.loadOr(botd.Fact, a, "memory.json");
    const hist = bot.loadOr(botd.Msg, a, spath);
    bot.mu.unlock(bot.io);

    const rel = if (!in.memory) &[_]botd.Fact{} else botd.recall.rank(botd.Fact, bot.io, a, bot.cfg.recall, in.message, facts, 8) orelse try botd.Bot.memRelevant(a, facts, in.message, 12); // track-b
    var sys: Io.Writer.Allocating = .init(a);
    try sys.writer.writeAll("You are Arcis, a local-first assistant running on the user's own hardware. Be concise and accurate.");
    var ids: std.ArrayList([]const u8) = .empty;
    if (rel.len > 0) {
        try sys.writer.writeAll("\nKnown facts about the user (cite [id] when you use one):\n");
        for (rel) |f| {
            try sys.writer.print("- [{s}] {s}\n", .{ f.id, f.text });
            try ids.append(a, f.id);
        }
    }
    try botd.calc.hintInto(a, &sys.writer, in.message); // goj30: computed values for arithmetic in the message
    if (in.memory) try botd.decisions.lessonsInto(bot, a, &sys.writer, in.message); // goj30: past settled lessons
    const ev = try botd.trading.forMessage(bot, a, in.message); // goj30: desk/price evidence with ids
    if (ev) |*s| {
        const flags = try botd.trading.promptInto(a, s, &sys.writer); // goj30 6/6: wrapped as untrusted data
        if (flags.len > 0) std.log.warn("chat/stream: injection guard flagged desk data ({d} flag(s))", .{flags.len});
    }
    var msgs: std.ArrayList(botd.Msg) = .empty;
    try msgs.append(a, .{ .role = "system", .content = sys.written() });
    const start = if (hist.len > stream_history) hist.len - stream_history else 0;
    try msgs.appendSlice(a, hist[start..]);
    try msgs.append(a, .{ .role = "user", .content = in.message });

    var sbuf: [4096]u8 = undefined;
    var bw = try req.respondStreaming(&sbuf, .{ .respond_options = .{ .keep_alive = false, .extra_headers = &.{
        .{ .name = "content-type", .value = "text/event-stream" },
        .{ .name = "cache-control", .value = "no-store" },
    } } });

    var reply: Io.Writer.Allocating = .init(a);
    var relayed = false;
    var used_fallback = false;
    const key = try std.fmt.allocPrint(a, "hearth-{s}", .{session});
    const primary: UpBody = .{ .model = "arcis-auto", .messages = msgs.items, .arcis = .{ .think = in.think, .check = in.check, .key = key } };
    streamFrom(bot, a, bot.cfg.chatq, primary, &bw, &reply, &relayed) catch |e| {
        if (relayed or bot.cfg.chatq.len == 0) {
            std.log.warn("chat/stream: gateway failed mid-stream ({s})", .{@errorName(e)});
        } else {
            std.log.warn("chat/stream: gateway unavailable ({s}); engine fallback", .{@errorName(e)});
            used_fallback = true;
            const note = try std.json.Stringify.valueAlloc(a, .{ .arcis = .{ .route = .{ .model = bot.cfg.model, .tier = "fallback", .note = "chat-quality gateway unavailable; answered by the engine directly" } } }, .{});
            try sse(&bw, note);
            streamFrom(bot, a, bot.cfg.engine, .{ .model = bot.cfg.model, .messages = msgs.items }, &bw, &reply, &relayed) catch |e2| {
                if (bot.cfg.engine_fallback.len > 0 and !relayed) {
                    streamFrom(bot, a, bot.cfg.engine_fallback, .{ .model = bot.cfg.model, .messages = msgs.items }, &bw, &reply, &relayed) catch |e3| {
                        try sseError(a, &bw, @errorName(e3));
                    };
                } else try sseError(a, &bw, @errorName(e2));
            };
        }
    };

    var text: []const u8 = reply.written();
    // goj30: Sources list for cited evidence, sent as one more content chunk.
    var cited: []const botd.evidence.Item = &.{};
    var unknown: []const []const u8 = &.{};
    if (ev) |*s| if (text.len > 0) {
        const f = try botd.trading.finish(a, s, text);
        if (f.text.len > text.len) try sse(&bw, try std.json.Stringify.valueAlloc(a, .{ .choices = .{.{ .index = 0, .delta = .{ .content = f.text[text.len..] } }} }, .{}));
        text = f.text;
        cited = f.cited;
        unknown = f.unknown;
    };
    if (text.len > 0) {
        bot.mu.lockUncancelable(bot.io);
        defer bot.mu.unlock(bot.io);
        const hist2 = bot.loadOr(botd.Msg, a, spath);
        var nh: std.ArrayList(botd.Msg) = .empty;
        try nh.appendSlice(a, hist2);
        try nh.append(a, .{ .role = "user", .content = in.message });
        try nh.append(a, .{ .role = "assistant", .content = text });
        try bot.saveJson(a, spath, nh.items);
    }
    const fin = try std.json.Stringify.valueAlloc(a, .{ .arcis_done = true, .reply = text, .memory = ids.items, .session = session, .fallback = used_fallback, .evidence = cited, .unknown_citations = unknown }, .{});
    try sse(&bw, fin);
    try sse(&bw, "[DONE]");
    try bw.end();
    return true;
}

/// goj30: a deterministic (no model) reply sent as one OpenAI-style chunk plus the usual done frame.
fn oneShot(req: *std.http.Server.Request, a: Allocator, session: []const u8, ans: []const u8, by: []const u8) !void {
    var cbuf: [4096]u8 = undefined;
    var cw = try req.respondStreaming(&cbuf, .{ .respond_options = .{ .keep_alive = false, .extra_headers = &.{
        .{ .name = "content-type", .value = "text/event-stream" },
        .{ .name = "cache-control", .value = "no-store" },
    } } });
    try sse(&cw, try std.json.Stringify.valueAlloc(a, .{ .choices = .{.{ .index = 0, .delta = .{ .content = ans } }} }, .{}));
    try sse(&cw, try std.json.Stringify.valueAlloc(a, .{ .arcis_done = true, .reply = ans, .memory = [_][]const u8{}, .session = session, .fallback = false, .answered_by = by }, .{}));
    try sse(&cw, "[DONE]");
    try cw.end();
}

fn sse(bw: *std.http.BodyWriter, data: []const u8) !void {
    try bw.writer.writeAll("data: ");
    try bw.writer.writeAll(data);
    try bw.writer.writeAll("\n\n");
    try bw.flush();
}

fn sseError(a: Allocator, bw: *std.http.BodyWriter, name: []const u8) !void {
    const s = try std.json.Stringify.valueAlloc(a, .{ .@"error" = .{ .message = name } }, .{});
    try sse(bw, s);
}

/// Extract choices[0].delta.content from one OpenAI chunk (null when absent).
pub fn deltaContent(a: Allocator, data: []const u8) ?[]const u8 {
    const v = std.json.parseFromSliceLeaky(std.json.Value, a, data, .{}) catch return null;
    if (v != .object) return null;
    const ch = v.object.get("choices") orelse return null;
    if (ch != .array or ch.array.items.len == 0) return null;
    const c0 = ch.array.items[0];
    if (c0 != .object) return null;
    const d = c0.object.get("delta") orelse return null;
    if (d != .object) return null;
    const c = d.object.get("content") orelse return null;
    return switch (c) {
        .string => |s| s,
        else => null,
    };
}

fn streamFrom(bot: *botd.Bot, a: Allocator, base: []const u8, up: UpBody, bw: *std.http.BodyWriter, reply: *Io.Writer.Allocating, relayed: *bool) !void {
    if (base.len == 0) return error.NoUpstream;
    const payload = try std.json.Stringify.valueAlloc(a, up, .{ .emit_null_optional_fields = false });
    const url = try std.fmt.allocPrint(a, "{s}/v1/chat/completions", .{base});
    const uri = try std.Uri.parse(url);
    var client: std.http.Client = .{ .allocator = a, .io = bot.io, .read_buffer_size = 64 * 1024 };
    defer client.deinit();
    var creq = try client.request(.POST, uri, .{ .keep_alive = false, .headers = .{ .content_type = .{ .override = "application/json" } } });
    defer creq.deinit();
    creq.transfer_encoding = .{ .content_length = payload.len };
    try creq.sendBodyComplete(payload);
    var redirect_buf: [1024]u8 = undefined;
    var resp = try creq.receiveHead(&redirect_buf);
    if (resp.head.status != .ok) return error.EngineHttp;
    const tbuf = try a.alloc(u8, 64 * 1024);
    const rd = resp.reader(tbuf);
    while (true) {
        const raw = (rd.takeDelimiter('\n') catch |e| switch (e) {
            error.ReadFailed => if (relayed.*) break else return e,
            else => return e,
        }) orelse break;
        const line = std.mem.trim(u8, raw, " \r\t");
        if (!std.mem.startsWith(u8, line, "data:")) continue;
        const data = std.mem.trim(u8, line[5..], " ");
        if (std.mem.eql(u8, data, "[DONE]")) break;
        if (deltaContent(a, data)) |c| try reply.writer.writeAll(c);
        try sse(bw, data);
        relayed.* = true;
    }
}

test "deltaContent picks streamed text" {
    var arena: std.heap.ArenaAllocator = .init(std.testing.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    try std.testing.expectEqualStrings("hi", deltaContent(a, "{\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"}}]}").?);
    try std.testing.expect(deltaContent(a, "{\"choices\":[{\"index\":0,\"delta\":{}}]}") == null);
    try std.testing.expect(deltaContent(a, "{\"arcis\":{\"done\":true}}") == null);
    try std.testing.expect(deltaContent(a, "not json") == null);
}

test "think values" {
    try std.testing.expect(validThink("auto") and validThink("on") and validThink("off"));
    try std.testing.expect(!validThink("max"));
}
