//! Track B (ROADMAP items 7 + 10): semantic hearth recall through arcis-kb, plus a session listing.
//!
//! arcis-kb (127.0.0.1:8160) ranks the hearth facts for a chat message with dense embeddings
//! (bge-m3, falling back to qwen3-embedding-0.6b), BM25, reciprocal-rank fusion and a cross-encoder
//! reranker (bge-reranker-v2-m3, falling back to qwen3-reranker-0.6b). The daemon still owns
//! memory.json; arcis-kb only sees the facts for the length of one request.
//!
//! Any failure (kb down, not loopback, bad JSON) returns null and the caller keeps the original
//! keyword + recency recall, so chat never depends on arcis-kb being up.
const std = @import("std");
const Io = std.Io;
const Allocator = std.mem.Allocator;

fn loopback(base: []const u8) bool {
    return std.mem.startsWith(u8, base, "http://127.0.0.1:") or std.mem.startsWith(u8, base, "http://localhost:");
}

/// Rank `facts` (any struct with `id` and `text`) for `query`; best first, at most `k`.
pub fn rank(comptime T: type, io: Io, a: Allocator, base: []const u8, query: []const u8, facts: []const T, k: usize) ?[]const T {
    if (base.len == 0 or facts.len == 0 or !loopback(base)) return null;
    const ids = rankIds(T, io, a, base, query, facts, k) catch |e| {
        std.log.warn("arcis-kb recall failed ({s}); keyword fallback", .{@errorName(e)});
        return null;
    };
    return pick(T, a, facts, ids, k) catch null;
}

fn rankIds(comptime T: type, io: Io, a: Allocator, base: []const u8, query: []const u8, facts: []const T, k: usize) ![]const []const u8 {
    const Item = struct { id: []const u8, text: []const u8 };
    const items = try a.alloc(Item, facts.len);
    for (facts, 0..) |f, i| items[i] = .{ .id = f.id, .text = f.text };
    const body = try std.json.Stringify.valueAlloc(a, .{ .query = query, .items = items, .k = k }, .{});
    const url = try std.fmt.allocPrint(a, "{s}/recall", .{base});
    var client: std.http.Client = .{ .allocator = a, .io = io };
    defer client.deinit();
    var aw: Io.Writer.Allocating = .init(a);
    const res = try client.fetch(.{
        .location = .{ .url = url },
        .method = .POST,
        .payload = body,
        .headers = .{ .content_type = .{ .override = "application/json" } },
        .response_writer = &aw.writer,
    });
    if (res.status != .ok) return error.RecallHttp;
    const Out = struct { ids: []const []const u8 };
    const out = try std.json.parseFromSliceLeaky(Out, a, aw.written(), .{ .ignore_unknown_fields = true });
    return out.ids;
}

/// Map ranked ids back onto the daemon's own facts (unknown ids are dropped, so arcis-kb can
/// never inject text that is not in memory.json).
pub fn pick(comptime T: type, a: Allocator, facts: []const T, ids: []const []const u8, k: usize) ![]const T {
    var out: std.ArrayList(T) = .empty;
    for (ids) |id| {
        if (out.items.len >= k) break;
        for (facts) |f| if (std.mem.eql(u8, f.id, id)) {
            try out.append(a, f);
            break;
        };
    }
    return out.items;
}

/// Session ids in the hearth (sessions/<id>.json), for the memory-review scanner.
pub fn sessionIds(io: Io, dir: Io.Dir, a: Allocator) ![]const []const u8 {
    var names: std.ArrayList([]const u8) = .empty;
    var d = dir.openDir(io, "sessions", .{ .iterate = true }) catch return names.items;
    defer d.close(io);
    var it = d.iterate();
    while (try it.next(io)) |e| {
        if (e.kind != .file or !std.mem.endsWith(u8, e.name, ".json")) continue;
        const stem = e.name[0 .. e.name.len - ".json".len];
        if (std.mem.indexOfScalar(u8, stem, '.') != null) continue; // e.g. sync conflict copies
        try names.append(a, try a.dupe(u8, stem));
    }
    return names.items;
}

test "pick keeps only known ids, in ranked order, capped at k" {
    var arena: std.heap.ArenaAllocator = .init(std.testing.allocator);
    defer arena.deinit();
    const F = struct { id: []const u8, t: i64 = 0, text: []const u8 };
    const facts = [_]F{ .{ .id = "m1", .text = "a" }, .{ .id = "m2", .text = "b" }, .{ .id = "m3", .text = "c" } };
    const ids = [_][]const u8{ "m3", "zz", "m1", "m2" };
    const r = try pick(F, arena.allocator(), &facts, &ids, 2);
    try std.testing.expectEqual(@as(usize, 2), r.len);
    try std.testing.expectEqualStrings("m3", r[0].id);
    try std.testing.expectEqualStrings("m1", r[1].id);
}

test "non-loopback recall url is refused" {
    try std.testing.expect(!loopback("http://10.0.0.1:8160"));
    try std.testing.expect(!loopback("https://example.com"));
    try std.testing.expect(loopback("http://127.0.0.1:8160"));
}
