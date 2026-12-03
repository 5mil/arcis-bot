//! decisions_hook: arcis-botd side of the decision log (goj30 / t361u).
//!
//! Hearth files (under ARCIS_HEARTH, default /var/lib/arcis):
//!   decisions.json          [Decision]  every call (desk trades, /call chat commands, POST /decisions), newest last
//!   decisions_state.json    {last_import, last_settle}
//!   memory.json             lesson facts ("Lesson [d-...] ...") written on each settlement, one per decision
//!   dgb/zig-out/hearth/decisions/outbox/*.json   calls written by the paper tick (dgb-routine); imported here
//!   dgb/cache/latest.json   price cache used for entry prices and settlement closes (read-only)
//!
//! The scheduler tick imports the desk outbox every 10 minutes and settles due marks every hour.
//! PAPER ONLY: nothing here places an order.
const std = @import("std");
const Allocator = std.mem.Allocator;
const botd = @import("arcis_botd.zig");
const dl = @import("decision_log");
pub const Decision = dl.Decision;

pub const log_path = "decisions.json";
pub const state_path = "decisions_state.json";
pub const outbox_dir = "dgb/zig-out/hearth/decisions/outbox";
pub const cache_path = "dgb/cache/latest.json";
pub const import_every_ms: i64 = 10 * 60 * 1000;
pub const settle_every_ms: i64 = 60 * 60 * 1000;

const State = struct { last_import: i64 = 0, last_settle: i64 = 0 };

/// Caller holds bot.mu.
pub fn loadLog(bot: *botd.Bot, a: Allocator) []dl.Decision {
    return bot.loadOr(dl.Decision, a, log_path);
}

fn saveLog(bot: *botd.Bot, a: Allocator, items: []const dl.Decision) !void {
    const start = if (items.len > dl.max_records) items.len - dl.max_records else 0;
    try bot.saveJson(a, log_path, items[start..]);
}

pub fn bars(bot: *botd.Bot, a: Allocator, symbol: []const u8) []const dl.Bar {
    const raw = (bot.readFile(a, cache_path) catch null) orelse return &.{};
    return dl.parseCache(a, raw, symbol) catch &.{};
}

pub const RecordIn = struct {
    symbol: []const u8,
    rating: []const u8,
    thesis: []const u8 = "",
    entry_price: f64 = 0,
    source: []const u8 = "api",
    data_used: []const []const u8 = &.{},
    evidence: []const dl.EvidenceRef = &.{},
};

/// Validate and append one call. Entry price defaults to the latest cached close. Takes bot.mu.
pub fn record(bot: *botd.Bot, a: Allocator, in: RecordIn) !dl.Decision {
    const symbol = try std.ascii.allocUpperString(a, in.symbol);
    const rating = try std.ascii.allocLowerString(a, in.rating);
    if (!dl.validSymbol(symbol)) return error.BadSymbol;
    if (!dl.validRating(rating)) return error.BadRating;
    if (in.thesis.len > 2000 or in.source.len > 32 or in.data_used.len > 32 or in.evidence.len > 32) return error.TooLong;
    const now = bot.nowMs();
    var entry = in.entry_price;
    var data_used: std.ArrayList([]const u8) = .empty;
    try data_used.appendSlice(a, in.data_used);
    var ev: std.ArrayList(dl.EvidenceRef) = .empty;
    try ev.appendSlice(a, in.evidence);
    if (!(entry > 0)) {
        if (dl.latestClose(bars(bot, a, symbol))) |b| {
            entry = b.c;
            // goj30 4/6: the entry price is itself evidence (id after any caller-supplied items)
            const id = try std.fmt.allocPrint(a, "e{d}", .{ev.items.len + 1});
            var pb: [32]u8 = undefined;
            try ev.append(a, .{ .id = id, .kind = "close", .source = "price-cache", .symbol = symbol, .ts = b.t, .value = b.c, .summary = try std.fmt.allocPrint(a, "{s} hourly close {s} at t={d} (entry price)", .{ symbol, dl.fmtPrice(&pb, b.c), b.t }) });
            try data_used.append(a, id);
        }
    }
    for (in.evidence) |e| try data_used.append(a, e.id);
    const d: dl.Decision = .{
        .id = try bot.newId(a, "d"),
        .ts = now,
        .symbol = symbol,
        .source = in.source,
        .thesis = in.thesis,
        .rating = rating,
        .entry_price = entry,
        .data_used = data_used.items,
        .evidence = ev.items,
        .status = if (entry > 0) "open" else "no_price",
        .marks = try dl.newMarks(a, now),
    };
    bot.mu.lockUncancelable(bot.io);
    defer bot.mu.unlock(bot.io);
    var list: std.ArrayList(dl.Decision) = .empty;
    try list.appendSlice(a, loadLog(bot, a));
    try list.append(a, d);
    try saveLog(bot, a, list.items);
    return d;
}

/// Import calls the paper tick left in the desk outbox (dedup by id), then delete the imported files. Takes bot.mu.
pub fn importOutbox(bot: *botd.Bot, a: Allocator) !usize {
    bot.mu.lockUncancelable(bot.io);
    defer bot.mu.unlock(bot.io);
    var d = bot.dir.openDir(bot.io, outbox_dir, .{ .iterate = true }) catch return 0;
    defer d.close(bot.io);
    var names: std.ArrayList([]const u8) = .empty;
    var it = d.iterate();
    while (try it.next(bot.io)) |e| {
        if (e.kind == .file and std.mem.endsWith(u8, e.name, ".json")) try names.append(a, try a.dupe(u8, e.name));
    }
    if (names.items.len == 0) return 0;
    std.mem.sort([]const u8, names.items, {}, struct {
        fn lt(_: void, x: []const u8, y: []const u8) bool {
            return std.mem.order(u8, x, y) == .lt;
        }
    }.lt);
    var list: std.ArrayList(dl.Decision) = .empty;
    try list.appendSlice(a, loadLog(bot, a));
    var added: usize = 0;
    for (names.items) |n| {
        const raw = d.readFileAlloc(bot.io, n, a, .limited(1 << 20)) catch continue;
        const rec = std.json.parseFromSliceLeaky(dl.Decision, a, raw, .{ .ignore_unknown_fields = true, .allocate = .alloc_always }) catch {
            std.log.warn("decisions: bad outbox file {s}; left in place", .{n});
            continue;
        };
        var dup = false;
        for (list.items) |x| if (std.mem.eql(u8, x.id, rec.id)) {
            dup = true;
        };
        if (!dup) {
            var r = rec;
            if (r.marks.len == 0 and std.mem.eql(u8, r.status, "open")) r.marks = try dl.newMarks(a, r.ts);
            try list.append(a, r);
            added += 1;
        }
        d.deleteFile(bot.io, n) catch {};
    }
    if (added > 0) try saveLog(bot, a, list.items);
    return added;
}

pub const SettleStats = struct { checked: usize = 0, updated: usize = 0, lessons: usize = 0 };

/// Settle every open decision whose marks are due, and keep one lesson fact per decision in memory.json. Takes bot.mu.
pub fn settleAll(bot: *botd.Bot, a: Allocator, now: i64) !SettleStats {
    var st: SettleStats = .{};
    var cache: [dl.symbols.len][]const dl.Bar = undefined;
    for (dl.symbols, 0..) |s, i| cache[i] = bars(bot, a, s);
    bot.mu.lockUncancelable(bot.io);
    defer bot.mu.unlock(bot.io);
    const log = loadLog(bot, a);
    const out = try a.dupe(dl.Decision, log);
    for (out) |*d| {
        if (!std.mem.eql(u8, d.status, "open")) continue;
        st.checked += 1;
        var sb: []const dl.Bar = &.{};
        for (dl.symbols, 0..) |s, i| if (std.mem.eql(u8, s, d.symbol)) {
            sb = cache[i];
        };
        const upd = (try dl.settle(a, d.*, sb, now)) orelse continue;
        var u = upd;
        if (u.lesson_fact.len > 0) _ = bot.memDelete(a, u.lesson_fact) catch false;
        const f = try bot.memAdd(a, u.lesson);
        u.lesson_fact = f.id;
        d.* = u;
        st.updated += 1;
        st.lessons += 1;
    }
    if (st.updated > 0) try saveLog(bot, a, out);
    return st;
}

/// Scheduler hook: import every 10 minutes, settle every hour.
pub fn maybeRun(bot: *botd.Bot, a: Allocator) !void {
    const now = bot.nowMs();
    bot.mu.lockUncancelable(bot.io);
    const raw = bot.readFile(a, state_path) catch null;
    bot.mu.unlock(bot.io);
    var st: State = if (raw) |r| (std.json.parseFromSliceLeaky(State, a, r, .{ .ignore_unknown_fields = true }) catch State{}) else State{};
    var dirty = false;
    if (now - st.last_import >= import_every_ms) {
        const n = importOutbox(bot, a) catch |e| blk: {
            std.log.warn("decisions import: {s}", .{@errorName(e)});
            break :blk 0;
        };
        if (n > 0) std.log.info("decisions: imported {d} desk call(s)", .{n});
        st.last_import = now;
        dirty = true;
    }
    if (now - st.last_settle >= settle_every_ms) {
        const s = settleAll(bot, a, now) catch |e| blk: {
            std.log.warn("decisions settle: {s}", .{@errorName(e)});
            break :blk SettleStats{};
        };
        if (s.updated > 0) std.log.info("decisions: settled {d} mark update(s), {d} lesson(s)", .{ s.updated, s.lessons });
        st.last_settle = now;
        dirty = true;
    }
    if (dirty) {
        bot.mu.lockUncancelable(bot.io);
        defer bot.mu.unlock(bot.io);
        try bot.saveJson(a, state_path, st);
    }
}

/// Past lessons for a prompt (owner chats only). Takes bot.mu.
pub fn lessonsInto(bot: *botd.Bot, a: Allocator, w: *std.Io.Writer, message: []const u8) !void {
    if (!dl.isTradingTopic(message)) return;
    bot.mu.lockUncancelable(bot.io);
    const log = loadLog(bot, a);
    bot.mu.unlock(bot.io);
    var sym: []const u8 = "";
    for (dl.symbols) |s| if (std.ascii.indexOfIgnoreCase(message, s) != null) {
        sym = s;
    };
    const ls = try dl.lessonsFor(a, log, sym, 5);
    if (ls.len == 0) return;
    try w.writeAll("\nPast paper-desk lessons (settled against actual closes; paper only, not advice):\n");
    for (ls) |l| try w.print("- {s}\n", .{l});
}

/// "/call SYMBOL RATING thesis" chat command: record a call, reply with its id (no model). Null when not a /call.
pub fn callCommand(bot: *botd.Bot, a: Allocator, message: []const u8, source: []const u8) !?[]const u8 {
    const c = dl.parseCallCommand(a, message) catch return "Usage: /call SYMBOL RATING thesis (symbols DGB BTC LTC SOL; ratings buy overweight hold underweight sell). Paper only.";
    const cmd = c orelse return null;
    const d = try record(bot, a, .{ .symbol = cmd.symbol, .rating = cmd.rating, .thesis = cmd.thesis, .source = source });
    var pb: [32]u8 = undefined;
    return try std.fmt.allocPrint(a, "Recorded paper call {s}: {s} {s} at {s} ({s}). It will be settled against actual closes at 1d, 7d and 30d, and the lesson saved to hearth memory. Paper only, not an order.", .{ d.id, d.symbol, d.rating, if (d.entry_price > 0) dl.fmtPrice(&pb, d.entry_price) else "no cached price", d.status });
}

test "hearth round trip: record, import desk outbox, settle, lesson in memory, idempotent" {
    var arena: std.heap.ArenaAllocator = .init(std.testing.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    const io = std.testing.io;
    var tmp = std.testing.tmpDir(.{});
    defer tmp.cleanup();
    var bot: botd.Bot = .{ .gpa = std.testing.allocator, .io = io, .cfg = .{}, .dir = tmp.dir };
    try tmp.dir.createDirPath(io, "dgb/cache");
    try tmp.dir.createDirPath(io, outbox_dir);
    try tmp.dir.writeFile(io, .{ .sub_path = cache_path, .data = "{\"hourly\":[[1000,1,1,1,0.0020,59000,44,70]]}" });

    const d = try record(&bot, a, .{ .symbol = "dgb", .rating = "Buy", .thesis = "test call", .source = "chat" });
    try std.testing.expectEqualStrings("DGB", d.symbol);
    try std.testing.expectEqual(@as(f64, 0.0020), d.entry_price); // from the cache
    try std.testing.expectError(error.BadRating, record(&bot, a, .{ .symbol = "DGB", .rating = "moon" }));

    // a desk call left by the paper tick
    try tmp.dir.writeFile(io, .{ .sub_path = outbox_dir ++ "/1-S1.json", .data = "{\"id\":\"d1-S1\",\"ts\":" ++ "1000" ++ ",\"symbol\":\"DGB\",\"source\":\"desk:S1\",\"rating\":\"buy\",\"entry_price\":0.0020}" });
    try std.testing.expectEqual(@as(usize, 1), try importOutbox(&bot, a));
    try std.testing.expectEqual(@as(usize, 0), try importOutbox(&bot, a)); // file consumed

    // closes one day after each call: +10%
    const cache = try std.fmt.allocPrint(a, "{{\"hourly\":[[{d},1,1,1,0.0022,1,1,1],[{d},1,1,1,0.0022,1,1,1]]}}", .{ 1000 + dl.day_ms, d.ts + dl.day_ms });
    try tmp.dir.writeFile(io, .{ .sub_path = cache_path, .data = cache });
    const st = try settleAll(&bot, a, d.ts + dl.day_ms + 1);
    try std.testing.expectEqual(@as(usize, 2), st.updated);
    const log = loadLog(&bot, a);
    try std.testing.expectEqual(@as(usize, 2), log.len);
    for (log) |x| try std.testing.expectEqualStrings("win", x.marks[0].outcome);
    const facts = bot.loadOr(botd.Fact, a, "memory.json");
    try std.testing.expectEqual(@as(usize, 2), facts.len);
    try std.testing.expect(std.mem.indexOf(u8, facts[0].text, "Lesson [") != null);
    // same time again: nothing new, no duplicate lessons
    try std.testing.expectEqual(@as(usize, 0), (try settleAll(&bot, a, d.ts + dl.day_ms + 1)).updated);
    try std.testing.expectEqual(@as(usize, 2), bot.loadOr(botd.Fact, a, "memory.json").len);

    // lessons reach trading prompts only
    var w: std.Io.Writer.Allocating = .init(a);
    try lessonsInto(&bot, a, &w.writer, "how did my DGB calls do?");
    try std.testing.expect(std.mem.indexOf(u8, w.written(), "Past paper-desk lessons") != null);
    var w2: std.Io.Writer.Allocating = .init(a);
    try lessonsInto(&bot, a, &w2.writer, "write a haiku about tea");
    try std.testing.expectEqual(@as(usize, 0), w2.written().len);

    // /call command
    const reply = (try callCommand(&bot, a, "/call BTC hold waiting for range break", "chat")).?;
    try std.testing.expect(std.mem.indexOf(u8, reply, "Recorded paper call") != null);
    try std.testing.expect((try callCommand(&bot, a, "just chatting", "chat")) == null);
}
