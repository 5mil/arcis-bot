//! tools_hook: optional bridge from arcis-botd to the arcis-tools gateway (Track C).
//!
//! When ARCIS_TOOLS is set (e.g. http://127.0.0.1:8145), chat turns go through the gateway's
//! tool-calling loop (web search with citations, page reader, paper desk, and for the owner
//! read-only status/logs/KB plus proposal-only drafts). If the gateway is unset, down or slow,
//! the caller falls back to the plain engine path, so nothing depends on it.
//!
//! Role: member chats (memory=false, coven members) are sent as role "member"; the gateway only
//! grants admin tools when the admin key (systemd credential "tools-key") is presented AND the
//! role is not "member". Gateway write actions are parked as single-use 5-minute confirm tokens
//! ("tc-..."), surfaced in this daemon's inbox and approved through the existing /confirm route.
const std = @import("std");
const Io = std.Io;
const Allocator = std.mem.Allocator;

pub const Cfg = struct {
    url: []const u8 = "",
    key: []const u8 = "",
};

pub const Card = struct { token: []const u8, text: []const u8, expires: f64 = 0 };

pub fn isToolsToken(tok: []const u8) bool {
    return std.mem.startsWith(u8, tok, "tc-");
}

fn call(io: Io, a: Allocator, cfg: Cfg, method: std.http.Method, path: []const u8, body: ?[]const u8) !std.json.Value {
    const url = try std.fmt.allocPrint(a, "{s}{s}", .{ cfg.url, path });
    var client: std.http.Client = .{ .allocator = a, .io = io };
    defer client.deinit();
    var aw: Io.Writer.Allocating = .init(a);
    const hdrs = [_]std.http.Header{.{ .name = "x-arcis-tools-key", .value = cfg.key }};
    const res = try client.fetch(.{
        .location = .{ .url = url },
        .method = method,
        .payload = body,
        .headers = .{ .content_type = .{ .override = "application/json" } },
        .extra_headers = if (cfg.key.len > 0) &hdrs else &.{},
        .response_writer = &aw.writer,
    });
    const v = std.json.parseFromSliceLeaky(std.json.Value, a, aw.written(), .{}) catch return error.ToolsShape;
    if (res.status != .ok and res.status != .gone) return error.ToolsHttp;
    return v;
}

/// Returns the gateway's final (cited) reply, or null to make the caller use the plain engine path.
pub fn chat(io: Io, a: Allocator, cfg: Cfg, msgs: anytype, member: bool) ?[]const u8 {
    if (cfg.url.len == 0) return null;
    const body = std.json.Stringify.valueAlloc(a, .{ .messages = msgs, .role = if (member) "member" else "admin" }, .{}) catch return null;
    const v = call(io, a, cfg, .POST, "/agent/chat", body) catch |e| {
        std.log.warn("tools gateway unavailable ({s}); using engine directly", .{@errorName(e)});
        return null;
    };
    if (v != .object) return null;
    const c = v.object.get("content") orelse return null;
    return switch (c) {
        .string => |s| if (s.len > 0) s else null,
        else => null,
    };
}

/// Forward a "tc-" confirm token to the gateway (single use there). Returns its result string.
pub fn confirm(io: Io, a: Allocator, cfg: Cfg, token: []const u8) ![]const u8 {
    if (cfg.url.len == 0) return "tools_disabled";
    const path = try std.fmt.allocPrint(a, "/confirm/{s}", .{token});
    const v = try call(io, a, cfg, .POST, path, "{}");
    if (v != .object) return "bad_reply";
    const r = v.object.get("result") orelse return "bad_reply";
    return switch (r) {
        .string => |s| s,
        else => "bad_reply",
    };
}

/// Take not-yet-delivered gateway confirm cards (each is returned once).
pub fn takeCards(io: Io, a: Allocator, cfg: Cfg) []const Card {
    if (cfg.url.len == 0 or cfg.key.len == 0) return &.{};
    const v = call(io, a, cfg, .GET, "/pending?consume=1", null) catch return &.{};
    const P = struct { items: []const Card = &.{} };
    const p = std.json.parseFromValueLeaky(P, a, v, .{ .ignore_unknown_fields = true }) catch return &.{};
    return p.items;
}

test "tools tokens are recognised by prefix only" {
    try std.testing.expect(isToolsToken("tc-0123456789abcdef01234567"));
    try std.testing.expect(!isToolsToken("abc123"));
    try std.testing.expect(!isToolsToken(""));
}

test "chat without a gateway url falls back" {
    const msgs = [_]struct { role: []const u8, content: []const u8 }{.{ .role = "user", .content = "hi" }};
    try std.testing.expect(chat(std.testing.io, std.testing.allocator, .{}, msgs, true) == null);
}
