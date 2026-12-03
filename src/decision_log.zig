//! decision_log: record each trading call and settle it later against actual closes (goj30 / t361u; idea borrowed
//! from TradingAgents' decision memory + settlement, written fresh for Arcis).
//!
//! A Decision is one call: symbol, rating, thesis, entry price, time, the data it used (and, from feature 4, the
//! evidence ids). Settlement marks it against real closes at fixed horizons (1d, 7d, 30d) from the local price
//! cache, stores the return and outcome, and writes a short deterministic lesson that later calls can read.
//! Pure logic here (no IO); arcis-botd keeps the log in the hearth (decisions.json) and the lessons in memory.json.
//! PAPER ONLY: a decision is a record, never an order.
const std = @import("std");
const Allocator = std.mem.Allocator;

pub const hour_ms: i64 = 3_600_000;
pub const day_ms: i64 = 86_400_000;

pub const Horizon = struct { label: []const u8, ms: i64 };
pub const horizons = [_]Horizon{
    .{ .label = "1d", .ms = day_ms },
    .{ .label = "7d", .ms = 7 * day_ms },
    .{ .label = "30d", .ms = 30 * day_ms },
};
/// A close may be up to this late after the due time and still count for it.
pub const close_tolerance_ms: i64 = 6 * hour_ms;
/// |return| under this is "flat" for directional calls.
pub const flat_band: f64 = 0.005;
/// A hold "wins" when the price stayed within this band.
pub const hold_band: f64 = 0.03;
pub const max_records: usize = 5000;

pub const Mark = struct {
    h: []const u8,
    due: i64,
    t: i64 = 0,
    close: f64 = 0,
    ret: f64 = 0,
    /// pending | win | loss | flat | missed
    outcome: []const u8 = "pending",
};

/// One evidence datum a call used (see evidence.zig; feature 4 fills these).
pub const EvidenceRef = struct {
    id: []const u8,
    kind: []const u8 = "",
    source: []const u8 = "",
    symbol: []const u8 = "",
    ts: i64 = 0,
    value: f64 = 0,
    summary: []const u8 = "",
};

pub const Decision = struct {
    id: []const u8,
    ts: i64,
    symbol: []const u8,
    /// chat | desk:S1 | desk:S5 | api | healthcheck
    source: []const u8 = "api",
    thesis: []const u8 = "",
    /// buy | overweight | hold | underweight | sell | veto
    rating: []const u8,
    entry_price: f64 = 0,
    data_used: []const []const u8 = &.{},
    evidence: []const EvidenceRef = &.{},
    /// open | settled | veto | no_price
    status: []const u8 = "open",
    marks: []const Mark = &.{},
    lesson: []const u8 = "",
    /// memory.json fact id holding the current lesson (replaced on each new mark)
    lesson_fact: []const u8 = "",
    /// risk-review veto reason (feature 3), empty otherwise
    veto_reason: []const u8 = "",
};

pub const ratings = [_][]const u8{ "buy", "overweight", "hold", "underweight", "sell" };

pub fn validRating(r: []const u8) bool {
    for (ratings) |x| if (std.mem.eql(u8, x, r)) return true;
    return false;
}

/// +1 long-leaning, -1 short/exit-leaning, 0 hold.
pub fn direction(r: []const u8) i8 {
    if (std.mem.eql(u8, r, "buy") or std.mem.eql(u8, r, "overweight")) return 1;
    if (std.mem.eql(u8, r, "sell") or std.mem.eql(u8, r, "underweight")) return -1;
    return 0;
}

pub const symbols = [_][]const u8{ "DGB", "BTC", "LTC", "SOL" };

pub fn validSymbol(s: []const u8) bool {
    for (symbols) |x| if (std.mem.eql(u8, x, s)) return true;
    return false;
}

pub fn newMarks(a: Allocator, ts: i64) ![]Mark {
    const out = try a.alloc(Mark, horizons.len);
    for (horizons, 0..) |h, i| out[i] = .{ .h = h.label, .due = ts + h.ms };
    return out;
}

pub const Bar = struct { t: i64, c: f64 };

/// Hourly closes for `symbol` from the paper desk price cache (dgb/cache/latest.json:
/// {"hourly":[[t, o, h, l, dgb_close, btc, ltc, sol], ...]}), oldest first.
pub fn parseCache(a: Allocator, raw: []const u8, symbol: []const u8) ![]Bar {
    const C = struct { hourly: []const []const f64 = &.{} };
    const c = try std.json.parseFromSliceLeaky(C, a, raw, .{ .ignore_unknown_fields = true });
    const col: usize = if (std.mem.eql(u8, symbol, "DGB")) 4 else if (std.mem.eql(u8, symbol, "BTC")) 5 else if (std.mem.eql(u8, symbol, "LTC")) 6 else if (std.mem.eql(u8, symbol, "SOL")) 7 else return error.UnknownSymbol;
    var out: std.ArrayList(Bar) = .empty;
    for (c.hourly) |row| {
        if (row.len <= col or !(row[col] > 0)) continue;
        try out.append(a, .{ .t = @intFromFloat(row[0]), .c = row[col] });
    }
    // The cache has two writers (desk_aux refresh: oldest first; dgb-routine live feed: currently newest first),
    // so order by time here; latestClose/closeAt rely on ascending bars.
    std.mem.sort(Bar, out.items, {}, struct {
        fn lt(_: void, x: Bar, y: Bar) bool {
            return x.t < y.t;
        }
    }.lt);
    return out.items;
}

test "parseCache orders bars oldest first whatever the writer's order" {
    var arena: std.heap.ArenaAllocator = .init(std.testing.allocator);
    defer arena.deinit();
    const raw = "{\"hourly\":[[3600000,1,1,1,0.3,9,9,9],[0,1,1,1,0.1,9,9,9],[7200000,1,1,1,0.5,9,9,9]]}";
    const bars = try parseCache(arena.allocator(), raw, "DGB");
    try std.testing.expectEqual(@as(i64, 7200000), latestClose(bars).?.t);
    try std.testing.expectEqual(@as(f64, 0.3), closeAt(bars, 3600000).?.c);
}

pub fn latestClose(bars: []const Bar) ?Bar {
    return if (bars.len == 0) null else bars[bars.len - 1];
}

/// First close at or after `due`, no later than due + tolerance.
pub fn closeAt(bars: []const Bar, due: i64) ?Bar {
    for (bars) |b| {
        if (b.t >= due) return if (b.t <= due + close_tolerance_ms) b else null;
    }
    return null;
}

pub fn outcome(dir: i8, ret: f64) []const u8 {
    if (dir == 0) return if (@abs(ret) <= hold_band) "win" else "loss";
    if (@abs(ret) < flat_band) return "flat";
    const up = ret > 0;
    return if ((dir > 0) == up) "win" else "loss";
}

/// Settle due marks of one decision. Returns the updated decision when any mark changed (caller rewrites lesson).
pub fn settle(a: Allocator, d: Decision, bars: []const Bar, now: i64) !?Decision {
    if (!std.mem.eql(u8, d.status, "open")) return null;
    if (!(d.entry_price > 0)) return null;
    const marks = try a.dupe(Mark, d.marks);
    var changed = false;
    var open_left = false;
    for (marks) |*m| {
        if (!std.mem.eql(u8, m.outcome, "pending")) continue;
        if (now < m.due) {
            open_left = true;
            continue;
        }
        if (closeAt(bars, m.due)) |b| {
            const ret = b.c / d.entry_price - 1;
            m.* = .{ .h = m.h, .due = m.due, .t = b.t, .close = b.c, .ret = ret, .outcome = outcome(direction(d.rating), ret) };
            changed = true;
        } else if (now > m.due + close_tolerance_ms) {
            m.outcome = "missed";
            changed = true;
        } else open_left = true;
    }
    if (!changed) return null;
    var out = d;
    out.marks = marks;
    if (!open_left) out.status = "settled";
    out.lesson = try lessonText(a, out);
    return out;
}

/// Short, factual, deterministic lesson from the settled marks (no model involved).
pub fn lessonText(a: Allocator, d: Decision) ![]const u8 {
    var w: std.Io.Writer.Allocating = .init(a);
    var pb: [32]u8 = undefined;
    try w.writer.print("Lesson [{s}] {s} {s} ({s}) at {s}:", .{ d.id, d.symbol, d.rating, d.source, fmtPrice(&pb, d.entry_price) });
    var wins: usize = 0;
    var losses: usize = 0;
    var n: usize = 0;
    for (d.marks) |m| {
        if (std.mem.eql(u8, m.outcome, "pending")) continue;
        if (std.mem.eql(u8, m.outcome, "missed")) {
            try w.writer.print(" {s} no close;", .{m.h});
            continue;
        }
        n += 1;
        if (std.mem.eql(u8, m.outcome, "win")) wins += 1;
        if (std.mem.eql(u8, m.outcome, "loss")) losses += 1;
        try w.writer.print(" {s} {s}{d:.1}% {s};", .{ m.h, if (m.ret >= 0) "+" else "", m.ret * 100, m.outcome });
    }
    if (n > 0) {
        const verdict = if (wins > losses) "the call held up" else if (losses > wins) "the call did not hold up" else "mixed result";
        try w.writer.print(" {s}.", .{verdict});
    }
    if (d.thesis.len > 0) try w.writer.print(" Thesis was: {s}", .{d.thesis[0..@min(d.thesis.len, 120)]});
    return w.written();
}

pub fn fmtPrice(buf: []u8, p: f64) []const u8 {
    return std.fmt.bufPrint(buf, "{d}", .{@round(p * 1e8) / 1e8}) catch "?";
}

/// Latest lessons for a symbol (newest first), for prompts.
pub fn lessonsFor(a: Allocator, log: []const Decision, symbol: []const u8, max: usize) ![]const []const u8 {
    var out: std.ArrayList([]const u8) = .empty;
    var i = log.len;
    while (i > 0 and out.items.len < max) {
        i -= 1;
        const d = log[i];
        if (d.lesson.len == 0) continue;
        if (symbol.len > 0 and !std.ascii.eqlIgnoreCase(d.symbol, symbol)) continue;
        try out.append(a, d.lesson);
    }
    return out.items;
}

/// "/call DGB buy <thesis>" chat command -> parsed fields (null when not a /call command).
pub const CallCmd = struct { symbol: []const u8, rating: []const u8, thesis: []const u8 };
pub fn parseCallCommand(a: Allocator, message: []const u8) !?CallCmd {
    const m = std.mem.trim(u8, message, " \t\r\n");
    if (!(m.len > 6 and std.ascii.eqlIgnoreCase(m[0..6], "/call "))) return null;
    var it = std.mem.tokenizeAny(u8, m[6..], " \t");
    const sym = it.next() orelse return error.BadCall;
    const rat = it.next() orelse return error.BadCall;
    const symbol = try std.ascii.allocUpperString(a, sym);
    const rating = try std.ascii.allocLowerString(a, rat);
    if (!validSymbol(symbol) or !validRating(rating)) return error.BadCall;
    return .{ .symbol = symbol, .rating = rating, .thesis = std.mem.trim(u8, it.rest(), " \t") };
}

/// Words that make a chat turn "about trading" (adds lessons/evidence to the prompt).
pub fn isTradingTopic(message: []const u8) bool {
    const words = [_][]const u8{ "trade", "trading", "desk", "paper", "dgb", "digibyte", "btc", "bitcoin", "ltc", "litecoin", "sol ", "solana", "s1", "s5", "price", "buy", "sell", "position", "drawdown", "portfolio", "lesson" };
    for (words) |w| if (std.ascii.indexOfIgnoreCase(message, w) != null) return true;
    return false;
}

// ---------------------------------------------------------------- tests
const t = std.testing;

fn sampleBars(a: Allocator, t0: i64, closes: []const f64, step_ms: i64) ![]Bar {
    const out = try a.alloc(Bar, closes.len);
    for (closes, 0..) |c, i| out[i] = .{ .t = t0 + @as(i64, @intCast(i)) * step_ms, .c = c };
    return out;
}

test "ratings and direction" {
    try t.expect(validRating("buy") and validRating("underweight") and !validRating("moon"));
    try t.expectEqual(@as(i8, 1), direction("overweight"));
    try t.expectEqual(@as(i8, -1), direction("sell"));
    try t.expectEqual(@as(i8, 0), direction("hold"));
    try t.expectEqualStrings("win", outcome(1, 0.05));
    try t.expectEqualStrings("loss", outcome(1, -0.05));
    try t.expectEqualStrings("flat", outcome(-1, 0.001));
    try t.expectEqualStrings("win", outcome(-1, -0.02));
    try t.expectEqualStrings("win", outcome(0, 0.01));
    try t.expectEqualStrings("loss", outcome(0, -0.2));
}

test "parse price cache columns" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    const raw = "{\"source\":\"x\",\"hourly\":[[1000,1,1,1,0.0025,59000,44,70],[4600000,1,1,1,0.0026,59100,45,71]]}";
    const dgb = try parseCache(a, raw, "DGB");
    try t.expectEqual(@as(usize, 2), dgb.len);
    try t.expectEqual(@as(f64, 0.0026), latestClose(dgb).?.c);
    const btc = try parseCache(a, raw, "BTC");
    try t.expectEqual(@as(f64, 59000), btc[0].c);
    try t.expectError(error.UnknownSymbol, parseCache(a, raw, "DOGE"));
}

test "settle at each horizon, idempotent, lesson text" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    const t0: i64 = 1_800_000_000_000;
    const d: Decision = .{ .id = "d1", .ts = t0, .symbol = "DGB", .rating = "buy", .entry_price = 1.0, .thesis = "grid level after a dip", .marks = try newMarks(a, t0) };
    // closes every day for 31 days: +1% per day
    var closes: [32]f64 = undefined;
    for (&closes, 0..) |*c, i| c.* = 1.0 + 0.01 * @as(f64, @floatFromInt(i));
    const bars = try sampleBars(a, t0, &closes, day_ms);

    // before 1d: nothing to do
    try t.expect((try settle(a, d, bars, t0 + 3 * hour_ms)) == null);
    // after 1d
    const d1 = (try settle(a, d, bars, t0 + day_ms + hour_ms)).?;
    try t.expectEqualStrings("win", d1.marks[0].outcome);
    try t.expectApproxEqAbs(@as(f64, 0.01), d1.marks[0].ret, 1e-9);
    try t.expectEqualStrings("pending", d1.marks[1].outcome);
    try t.expectEqualStrings("open", d1.status);
    // same time again: idempotent
    try t.expect((try settle(a, d1, bars, t0 + day_ms + hour_ms)) == null);
    // after 30d: all settled
    const d3 = (try settle(a, d1, bars, t0 + 30 * day_ms + hour_ms)).?;
    try t.expectEqualStrings("settled", d3.status);
    try t.expectApproxEqAbs(@as(f64, 0.07), d3.marks[1].ret, 1e-9);
    try t.expectApproxEqAbs(@as(f64, 0.30), d3.marks[2].ret, 1e-9);
    try t.expect(std.mem.indexOf(u8, d3.lesson, "Lesson [d1] DGB buy") != null);
    try t.expect(std.mem.indexOf(u8, d3.lesson, "30d +30.0% win") != null);
    try t.expect(std.mem.indexOf(u8, d3.lesson, "the call held up") != null);
    // settled decisions never change again
    try t.expect((try settle(a, d3, bars, t0 + 60 * day_ms)) == null);
}

test "missing closes become missed, not invented" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    const t0: i64 = 1_800_000_000_000;
    const d: Decision = .{ .id = "d2", .ts = t0, .symbol = "DGB", .rating = "sell", .entry_price = 2.0, .marks = try newMarks(a, t0) };
    const bars = try sampleBars(a, t0 + 40 * day_ms, &.{ 1.0, 1.1 }, hour_ms); // cache only has much later data
    const out = (try settle(a, d, bars, t0 + 41 * day_ms)).?;
    for (out.marks) |m| try t.expectEqualStrings("missed", m.outcome);
    try t.expectEqualStrings("settled", out.status);
    try t.expect(std.mem.indexOf(u8, out.lesson, "1d no close") != null);
}

test "lessons recalled by symbol, newest first; /call parsing" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    const log = [_]Decision{
        .{ .id = "a", .ts = 1, .symbol = "DGB", .rating = "buy", .lesson = "L-a" },
        .{ .id = "b", .ts = 2, .symbol = "BTC", .rating = "buy", .lesson = "L-b" },
        .{ .id = "c", .ts = 3, .symbol = "DGB", .rating = "sell", .lesson = "L-c" },
        .{ .id = "d", .ts = 4, .symbol = "DGB", .rating = "hold" },
    };
    const ls = try lessonsFor(a, &log, "dgb", 5);
    try t.expectEqual(@as(usize, 2), ls.len);
    try t.expectEqualStrings("L-c", ls[0]);
    try t.expectEqualStrings("L-a", ls[1]);
    const c = (try parseCallCommand(a, "/call dgb Buy cheap vs basket")).?;
    try t.expectEqualStrings("DGB", c.symbol);
    try t.expectEqualStrings("buy", c.rating);
    try t.expectEqualStrings("cheap vs basket", c.thesis);
    try t.expect((try parseCallCommand(a, "hello")) == null);
    try t.expectError(error.BadCall, parseCallCommand(a, "/call DOGE buy x"));
    try t.expectError(error.BadCall, parseCallCommand(a, "/call DGB moon x"));
    try t.expect(isTradingTopic("how is the paper desk doing?"));
    try t.expect(!isTradingTopic("write me a poem about tea"));
}
