//! evidence: ids for every datum a trading answer or paper call uses (goj30 / t361u; idea borrowed from
//! TradingAgents' evidence store with cited ids, written fresh for Arcis).
//!
//! A Store hands out short ids (e1, e2, ...) for feed data, desk lines, cached closes or other sources. Prompts
//! list the items with their ids and ask the model to cite [eN] for each number or signal; after the reply,
//! `check` finds the cited ids, flags any id that was never registered, and `sourcesInto` renders a numbered
//! Sources list for the cited items. Decision records store the items and their ids. Pure Zig, no IO.
const std = @import("std");
const Allocator = std.mem.Allocator;
pub const Item = @import("decision_log").EvidenceRef;

pub const max_items: usize = 64;

pub const Store = struct {
    a: Allocator,
    items: std.ArrayList(Item) = .empty,

    pub fn init(a: Allocator) Store {
        return .{ .a = a };
    }

    /// Register one datum; returns its id ("e<n>"). Summaries are capped at 240 bytes.
    pub fn add(self: *Store, kind: []const u8, source: []const u8, symbol: []const u8, ts: i64, value: f64, summary: []const u8) ![]const u8 {
        if (self.items.items.len >= max_items) return error.TooManyEvidence;
        const id = try std.fmt.allocPrint(self.a, "e{d}", .{self.items.items.len + 1});
        try self.items.append(self.a, .{ .id = id, .kind = kind, .source = source, .symbol = symbol, .ts = ts, .value = value, .summary = summary[0..@min(summary.len, 240)] });
        return id;
    }

    pub fn get(self: *const Store, id: []const u8) ?Item {
        for (self.items.items) |it| if (std.mem.eql(u8, it.id, id)) return it;
        return null;
    }

    pub fn ids(self: *const Store) ![]const []const u8 {
        const out = try self.a.alloc([]const u8, self.items.items.len);
        for (self.items.items, 0..) |it, i| out[i] = it.id;
        return out;
    }

    /// "- [e1] kind source symbol: summary" lines for a prompt.
    pub fn promptInto(self: *const Store, w: *std.Io.Writer) !void {
        for (self.items.items) |it| {
            try w.print("- [{s}] {s} {s}", .{ it.id, it.kind, it.source });
            if (it.symbol.len > 0) try w.print(" {s}", .{it.symbol});
            try w.print(": {s}\n", .{it.summary});
        }
    }

    /// Numbered Sources list for the cited ids (unknown ids are listed as such).
    pub fn sourcesInto(self: *const Store, w: *std.Io.Writer, c: Check) !void {
        if (c.cited.len == 0 and c.unknown.len == 0) return;
        try w.writeAll("\n\nSources:");
        for (c.cited) |id| if (self.get(id)) |it| {
            try w.print("\n[{s}] {s} {s}", .{ it.id, it.kind, it.source });
            if (it.symbol.len > 0) try w.print(" {s}", .{it.symbol});
            try w.print(": {s}", .{it.summary[0..@min(it.summary.len, 120)]});
        };
        for (c.unknown) |id| try w.print("\n[{s}] not a known source (flagged)", .{id});
    }

    /// Cited items (for storing with a decision).
    pub fn citedItems(self: *const Store, c: Check) ![]const Item {
        var out: std.ArrayList(Item) = .empty;
        for (c.cited) |id| if (self.get(id)) |it| try out.append(self.a, it);
        return out.items;
    }
};

pub const Check = struct { cited: []const []const u8, unknown: []const []const u8 };

/// Evidence ids cited in `text`: [e3], [e1, e2], [e1][e4] (deduplicated, in order of first use).
pub fn citedIds(a: Allocator, text: []const u8) ![]const []const u8 {
    var out: std.ArrayList([]const u8) = .empty;
    var i: usize = 0;
    while (std.mem.indexOfScalarPos(u8, text, i, '[')) |lb| {
        const rb = std.mem.indexOfScalarPos(u8, text, lb + 1, ']') orelse break;
        i = lb + 1;
        const inner = text[lb + 1 .. rb];
        if (inner.len == 0 or inner.len > 80) continue;
        var ok = true;
        var it = std.mem.tokenizeAny(u8, inner, ", ");
        var found: std.ArrayList([]const u8) = .empty;
        while (it.next()) |tok| {
            if (!isId(tok)) {
                ok = false;
                break;
            }
            try found.append(a, tok);
        }
        if (!ok) continue;
        for (found.items) |id| {
            var dup = false;
            for (out.items) |x| if (std.mem.eql(u8, x, id)) {
                dup = true;
            };
            if (!dup) try out.append(a, id);
        }
        i = rb + 1;
    }
    return out.items;
}

fn isId(s: []const u8) bool {
    if (s.len < 2 or s.len > 4 or s[0] != 'e') return false;
    for (s[1..]) |c| if (!std.ascii.isDigit(c)) return false;
    return s[1] != '0';
}

/// Split the cited ids of `text` into known and unknown for this store.
pub fn check(store: *const Store, text: []const u8) !Check {
    const all = try citedIds(store.a, text);
    var known: std.ArrayList([]const u8) = .empty;
    var unknown: std.ArrayList([]const u8) = .empty;
    for (all) |id| try (if (store.get(id) != null) &known else &unknown).append(store.a, id);
    return .{ .cited = known.items, .unknown = unknown.items };
}

// ---------------------------------------------------------------- tests
const t = std.testing;

test "ids are assigned in order and looked up" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    var s = Store.init(arena.allocator());
    try t.expectEqualStrings("e1", try s.add("price", "cache:cryptocom", "DGB", 1, 0.0025, "DGB close 0.0025"));
    try t.expectEqualStrings("e2", try s.add("spot", "cache:cryptocom", "BTC", 1, 59000, "BTC 59000"));
    try t.expectEqual(@as(f64, 59000), s.get("e2").?.value);
    try t.expect(s.get("e3") == null);
    try t.expectEqual(@as(usize, 2), (try s.ids()).len);
}

test "citation parsing: single, grouped, adjacent, junk ignored" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    const ids = try citedIds(a, "DGB is up [e1]; basket flat [e2, e3][e4]. See [1] and [link] and [e1] again, [e0] [ex].");
    try t.expectEqual(@as(usize, 4), ids.len);
    try t.expectEqualStrings("e1", ids[0]);
    try t.expectEqualStrings("e4", ids[3]);
    try t.expectEqual(@as(usize, 0), (try citedIds(a, "no citations here [m12] [1]")).len);
}

test "unknown citations are flagged; sources render for cited items only" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    var s = Store.init(a);
    _ = try s.add("desk", "desk:latest", "", 1, 0, "S1 score=1 usd=963.91");
    _ = try s.add("price", "cache", "DGB", 1, 0.0025, "DGB close 0.0025");
    const c = try check(&s, "S1 is at $963.91 [e1] and DGB at 0.0025 [e2]; volume spiked [e7].");
    try t.expectEqual(@as(usize, 2), c.cited.len);
    try t.expectEqual(@as(usize, 1), c.unknown.len);
    try t.expectEqualStrings("e7", c.unknown[0]);
    var w: std.Io.Writer.Allocating = .init(a);
    try s.sourcesInto(&w.writer, c);
    try t.expect(std.mem.indexOf(u8, w.written(), "[e1] desk desk:latest: S1 score=1") != null);
    try t.expect(std.mem.indexOf(u8, w.written(), "[e7] not a known source (flagged)") != null);
    try t.expectEqual(@as(usize, 2), (try s.citedItems(c)).len);
    var p: std.Io.Writer.Allocating = .init(a);
    try s.promptInto(&p.writer);
    try t.expect(std.mem.indexOf(u8, p.written(), "- [e2] price cache DGB: DGB close 0.0025") != null);
}
