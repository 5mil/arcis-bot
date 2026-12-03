//! trading_ctx: evidence-backed context for trading answers in arcis-botd (goj30 / t361u).
//!
//! When a chat turn (or a routine's {desk}) is about trading, the latest paper desk observation lines and the
//! cached closes are registered as evidence items e1..eN, listed in the prompt with their ids, and the model is
//! asked to cite [eN] for every number or signal. After the reply, cited ids are checked (unknown ones flagged)
//! and a Sources list is appended. Paper only; read-only hearth files.
const std = @import("std");
const Allocator = std.mem.Allocator;
const botd = @import("arcis_botd.zig");
const evidence = @import("evidence");
const dl = @import("decision_log");
const untrusted = @import("untrusted.zig");

pub const desk_obs = "dgb/zig-out/hearth/observations/latest.log";

/// Desk lines + latest cached closes as evidence (empty store if nothing is available).
pub fn deskStore(bot: *botd.Bot, a: Allocator) !evidence.Store {
    var s = evidence.Store.init(a);
    if (bot.readFile(a, desk_obs) catch null) |obs| {
        var it = std.mem.tokenizeScalar(u8, obs, '\n');
        var first = true;
        var ts: i64 = 0;
        while (it.next()) |line0| {
            const line = std.mem.trim(u8, line0, " \r\t");
            if (line.len == 0) continue;
            if (first) {
                ts = std.fmt.parseInt(i64, line[0 .. std.mem.indexOfScalar(u8, line, ' ') orelse line.len], 10) catch 0;
                first = false;
            }
            if (s.items.items.len >= 16) break;
            // The tick's own feed-evidence lines/tags ([e1,e5]) use the tick's id space; botd re-issues ids, so
            // drop those lines (the cached closes below carry the prices) and strip the tags to avoid collisions.
            if (std.mem.startsWith(u8, line, "evidence [")) continue;
            _ = try s.add("desk", "paper-desk:latest", "", ts, 0, stripTickTags(line));
        }
    }
    for (dl.symbols) |sym| {
        const b = dl.latestClose(botd.decisions.bars(bot, a, sym)) orelse continue;
        var pb: [32]u8 = undefined;
        _ = try s.add("close", "price-cache", sym, b.t, b.c, try std.fmt.allocPrint(a, "{s} hourly close {s} at t={d}", .{ sym, dl.fmtPrice(&pb, b.c), b.t }));
    }
    return s;
}

/// "S1 score=1 lots=0 [e1,e5]" -> "S1 score=1 lots=0".
pub fn stripTickTags(line: []const u8) []const u8 {
    if (line.len > 0 and line[line.len - 1] == ']') {
        if (std.mem.lastIndexOf(u8, line, " [e")) |i| return std.mem.trimEnd(u8, line[0..i], " ");
    }
    return line;
}

test "stripTickTags" {
    try std.testing.expectEqualStrings("S1 score=1 lots=0", stripTickTags("S1 score=1 lots=0 [e1,e5]"));
    try std.testing.expectEqualStrings("risk S1 VETO rule=position", stripTickTags("risk S1 VETO rule=position"));
}

/// Evidence for a chat turn about trading (null when the turn is not about trading or nothing is available).
pub fn forMessage(bot: *botd.Bot, a: Allocator, message: []const u8) !?evidence.Store {
    if (!dl.isTradingTopic(message)) return null;
    const s = try deskStore(bot, a);
    if (s.items.items.len == 0) return null;
    return s;
}

pub const cite_rule = "Cite the evidence id in brackets, like [e2], right after every number, price or signal you take from it. Do not cite ids that are not listed. Paper trading only; no advice, no orders.";

/// Prompt block listing the evidence, wrapped as untrusted data (goj30 6/6). Returns the injection-guard flags.
pub fn promptInto(a: Allocator, s: *const evidence.Store, w: *std.Io.Writer) ![]const []const u8 {
    var items: std.Io.Writer.Allocating = .init(a);
    try s.promptInto(&items.writer);
    const wr = try untrusted.wrap(a, "paper-desk", items.written());
    try w.writeAll("\nPaper desk evidence. ");
    try w.writeAll(cite_rule);
    try w.writeAll(" ");
    try w.writeAll(untrusted.rule);
    try w.writeAll("\n");
    try w.writeAll(wr.text);
    try w.writeAll("\n");
    return wr.flags;
}

pub const Finished = struct { text: []const u8, cited: []const evidence.Item, unknown: []const []const u8 };

/// Reply + Sources list, with the cited items and any unknown ids.
pub fn finish(a: Allocator, s: *const evidence.Store, reply: []const u8) !Finished {
    const c = try evidence.check(s, reply);
    var w: std.Io.Writer.Allocating = .init(a);
    try w.writer.writeAll(reply);
    try s.sourcesInto(&w.writer, c);
    return .{ .text = w.written(), .cited = try s.citedItems(c), .unknown = c.unknown };
}

test "desk store and finish over a temp hearth" {
    var arena: std.heap.ArenaAllocator = .init(std.testing.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    const io = std.testing.io;
    var tmp = std.testing.tmpDir(.{});
    defer tmp.cleanup();
    var bot: botd.Bot = .{ .gpa = std.testing.allocator, .io = io, .cfg = .{}, .dir = tmp.dir };
    try std.testing.expect((try forMessage(&bot, a, "how is the paper desk?")) == null); // nothing on disk yet
    try tmp.dir.createDirPath(io, "dgb/zig-out/hearth/observations");
    try tmp.dir.createDirPath(io, "dgb/cache");
    try tmp.dir.writeFile(io, .{ .sub_path = desk_obs, .data = "1796306412669 dgb-desk-tick source=cryptocom stale=false bars=99 events=0\n  S1 score=385528 usd=963.91 mode=DGB fills=0 lots=0 [e1,e5]\n  evidence [e1] DGB hourly close 0.0025 at t=1 source=cryptocom\n" });
    try tmp.dir.writeFile(io, .{ .sub_path = "dgb/cache/latest.json", .data = "{\"hourly\":[[1000,1,1,1,0.0025,59000,44,70]]}" });
    try std.testing.expect((try forMessage(&bot, a, "write a poem")) == null);
    const s = (try forMessage(&bot, a, "how is the paper desk?")).?;
    try std.testing.expectEqual(@as(usize, 6), s.items.items.len); // 2 desk lines + 4 closes
    try std.testing.expectEqual(@as(i64, 1796306412669), s.items.items[0].ts);
    var w: std.Io.Writer.Allocating = .init(a);
    const flags = try promptInto(a, &s, &w.writer);
    try std.testing.expectEqual(@as(usize, 0), flags.len);
    try std.testing.expect(std.mem.indexOf(u8, w.written(), "[e2] desk paper-desk:latest: S1 score=385528") != null);
    try std.testing.expect(std.mem.indexOf(u8, w.written(), "lots=0 [e1,e5]") == null);
    try std.testing.expect(std.mem.indexOf(u8, w.written(), "evidence [e1]") == null);
    try std.testing.expect(std.mem.indexOf(u8, w.written(), "<<untrusted source=\"paper-desk\">>") != null);
    const f = try finish(a, &s, "S1 is at $963.91 [e2] and DGB 0.0025 [e3]; RSI is 80 [e40].");
    try std.testing.expectEqual(@as(usize, 2), f.cited.len);
    try std.testing.expectEqualStrings("e40", f.unknown[0]);
    try std.testing.expect(std.mem.indexOf(u8, f.text, "\n\nSources:\n[e2]") != null);
}
