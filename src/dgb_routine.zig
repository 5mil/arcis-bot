//! 2-hour paper routine for the DGB desk.
//! Ticks both ledgers via the live (or any) Feed and appends an observation
//! to the hearth. PAPER ONLY.
//!
//! Callable from the Arcis workflow runner or run standalone:
//!   zig build routine          # one tick now
//!   zig build routine -- --loop  # every 2h
const std = @import("std");
const dgb = @import("arcis_dgb");
const desk_mod = @import("dgb_desk");
const live = @import("live_feed");
/// goj30 (t361u): each tick's trades are recorded as calls for arcis-botd's decision log (settled later).
const dlog = @import("decision_log");
/// goj30: every tick's trades pass the risk review (caps in hearth risk.json) before they are committed.
const risk = @import("risk_review");
/// goj30: evidence ids for the feed data behind every observation line and decision record.
const evidence = @import("evidence");

pub const Routine = struct {
    desk: desk_mod.Desk,
    feed: live.LiveFeed,
    gpa: std.mem.Allocator,
    io: std.Io,
    hearth: std.Io.Dir,
    /// goj30: vetoes from the last runOnce (shown in the observation)
    vetoes: []const desk_mod.Desk.Veto = &.{},
    /// goj30: evidence for the current tick's feed data (e1 DGB close, e2-e4 BTC/LTC/SOL, e5 feed status)
    ev: ?evidence.Store = null,

    pub fn init(gpa: std.mem.Allocator, io: std.Io, hearth: std.Io.Dir) !Routine {
        return .{
            .desk = try desk_mod.Desk.init(gpa, io, hearth),
            .feed = live.LiveFeed.init(gpa, io),
            .gpa = gpa,
            .io = io,
            .hearth = hearth,
        };
    }

    pub fn deinit(self: *Routine) void {
        self.desk.deinit();
        self.feed.deinit();
    }

    /// One paper tick + observation. Feed failure leaves ledgers untouched.
    /// goj30: trades are risk-reviewed first; a vetoed ledger is left as it was and the veto is logged.
    pub fn runOnce(self: *Routine, now_ms: i64) !void {
        var ls = dgb.ListSink.init(self.gpa);
        defer ls.deinit();
        var arena: std.heap.ArenaAllocator = .init(self.gpa);
        defer arena.deinit();
        const a = arena.allocator();
        defer {
            self.vetoes = &.{};
            self.ev = null;
        }
        const caps = self.loadCaps(a);
        const vetoes = self.desk.tickReviewed(a, now_ms, self.feed.feed(), ls.sink(), caps) catch |err| {
            try self.writeFail(now_ms, err);
            return;
        };
        self.vetoes = vetoes;
        self.ev = try feedEvidence(a, now_ms, self.feed.source, self.feed.stale, self.feed.hourly, self.feed.spot);
        self.writeVetoes(a, now_ms, vetoes) catch |e| std.debug.print("risk log: {s}\n", .{@errorName(e)});
        try self.writeObservation(now_ms, &ls);
    }

    /// Caps from hearth risk.json; a missing file is created with the defaults so they are easy to edit.
    fn loadCaps(self: *Routine, a: std.mem.Allocator) risk.Caps {
        const raw = self.hearth.readFileAlloc(self.io, "risk.json", a, .limited(64 << 10)) catch {
            const s = std.json.Stringify.valueAlloc(a, risk.default_caps, .{ .whitespace = .indent_1 }) catch return risk.default_caps;
            self.hearth.writeFile(self.io, .{ .sub_path = "risk.json", .data = s }) catch {};
            return risk.default_caps;
        };
        return risk.parseCaps(a, raw);
    }

    /// Veto log: risk/vetoes/<t>-<ledger>.json (reason + numbers), risk/latest.json (last tick's verdicts), and a
    /// "veto" record in the decision outbox so the decision log shows what was blocked and why.
    fn writeVetoes(self: *Routine, a: std.mem.Allocator, now_ms: i64, vetoes: []const desk_mod.Desk.Veto) !void {
        try self.hearth.createDirPath(self.io, "risk/vetoes");
        const Latest = struct { t: i64, vetoes: []const desk_mod.Desk.Veto };
        try self.hearth.writeFile(self.io, .{ .sub_path = "risk/latest.json", .data = try std.json.Stringify.valueAlloc(a, Latest{ .t = now_ms, .vetoes = vetoes }, .{}) });
        if (vetoes.len == 0) return;
        try self.hearth.createDirPath(self.io, "decisions/outbox");
        const px = if (self.feed.hourly.len > 0) self.feed.hourly[self.feed.hourly.len - 1].c else 0;
        for (vetoes) |v| {
            const led = @tagName(v.ledger);
            try self.hearth.writeFile(self.io, .{ .sub_path = try std.fmt.allocPrint(a, "risk/vetoes/{d}-{s}.json", .{ now_ms, led }), .data = try std.json.Stringify.valueAlloc(a, .{ .t = now_ms, .ledger = led, .verdict = v.verdict, .proposal = v.proposal }, .{}) });
            const rec: dlog.Decision = .{
                .id = try std.fmt.allocPrint(a, "v{d}-{s}", .{ now_ms, led }),
                .ts = now_ms,
                .symbol = "DGB",
                .source = try std.fmt.allocPrint(a, "desk:{s}", .{led}),
                .thesis = try std.fmt.allocPrint(a, "{s} tick proposed {d} BUY / {d} SELL; blocked by risk review", .{ led, v.proposal.buys, v.proposal.sells }),
                .rating = if (v.proposal.buys >= v.proposal.sells) "buy" else "sell",
                .entry_price = px,
                .status = "veto",
                .veto_reason = v.verdict.reason,
                .evidence = if (self.ev) |*s| s.items.items else &.{},
                .data_used = if (self.ev) |*s| try s.ids() else &.{},
            };
            try self.hearth.writeFile(self.io, .{ .sub_path = try std.fmt.allocPrint(a, "decisions/outbox/{d}-{s}-veto.json", .{ now_ms, led }), .data = try std.json.Stringify.valueAlloc(a, rec, .{}) });
        }
    }

    fn writeObservation(self: *Routine, now_ms: i64, ls: *dgb.ListSink) !void {
        var aw: std.Io.Writer.Allocating = .init(self.gpa);
        defer aw.deinit();
        const w = &aw.writer;
        try w.print("{d} dgb-desk-tick source={s} stale={s} bars={d} events={d}\n", .{ now_ms, self.feed.source, if (self.feed.stale) "true" else "false", self.feed.hourly.len, ls.list.items.len });
        const px = if (self.feed.hourly.len > 0)
            dgb.Prices{ .dgb = self.feed.hourly[self.feed.hourly.len - 1].c, .maj = self.feed.spot }
        else
            dgb.Prices{ .dgb = 0, .maj = .{ 0, 0, 0 } };
        inline for ([_]desk_mod.LedgerName{ .S1, .S5 }) |n| {
            if (self.desk.ledgers[@intFromEnum(n)]) |led| {
                const mode = if (led.halted) "HALTED" else @tagName(led.mode);
                if (self.desk.report(n, px)) |r| {
                    try w.print("  {s} score={d:.0} usd={d:.2} mode={s} fills={d} lots={d}", .{
                        @tagName(n), r.dgb_score, r.usd_total, mode, led.fills, led.grid.inv_len,
                    });
                    // goj30: the data each ledger line rests on (S1: DGB + feed; S5 also the BTC/LTC/SOL basket)
                    if (self.ev != null) try w.writeAll(if (n == .S1) " [e1,e5]" else " [e1,e2,e3,e4,e5]");
                    try w.writeAll("\n");
                }
            } else {
                try w.print("  {s} (not yet created)\n", .{@tagName(n)});
            }
        }
        if (self.ev) |*s| for (s.items.items) |it| try w.print("  evidence [{s}] {s}\n", .{ it.id, it.summary });
        // goj30: risk review verdicts (lines start with two spaces + "risk", so existing parsers ignore them)
        for (self.vetoes) |v| try w.print("  risk {s} VETO rule={s}: {s}\n", .{ @tagName(v.ledger), v.verdict.rule, v.verdict.reason });
        // last few events
        const evs = ls.list.items;
        const start = if (evs.len > 5) evs.len - 5 else 0;
        for (evs[start..]) |ev| {
            try w.print("  event {s} {s} qty={d:.4} usd={d:.2}\n", .{ ev.action.pyName(), @tagName(ev.asset), ev.qty, ev.usd });
        }
        const text = aw.written();
        self.writeCalls(now_ms, ls, px) catch |e| std.debug.print("decision outbox: {s}\n", .{@errorName(e)});
        try self.hearth.createDirPath(self.io, "observations");
        var name_buf: [64]u8 = undefined;
        const name = try std.fmt.bufPrint(&name_buf, "observations/{d}.log", .{now_ms});
        try self.hearth.writeFile(self.io, .{ .sub_path = name, .data = text });
        // also keep a latest pointer
        try self.hearth.writeFile(self.io, .{ .sub_path = "observations/latest.log", .data = text });
    }

    /// goj30: one decision-log record per ledger that traded this tick, left in decisions/outbox/ for arcis-botd
    /// to import and settle. Paper only: a record of what the paper engine did, never an order.
    fn writeCalls(self: *Routine, now_ms: i64, ls: *dgb.ListSink, px: dgb.Prices) !void {
        var arena: std.heap.ArenaAllocator = .init(self.gpa);
        defer arena.deinit();
        const a = arena.allocator();
        const recs = try callsFromEvents(a, now_ms, ls.list.items, px.dgb, self.feed.source);
        if (self.ev) |*s| for (recs) |*r| {
            r.evidence = s.items.items;
            r.data_used = try s.ids();
        };
        if (recs.len == 0) return;
        try self.hearth.createDirPath(self.io, "decisions/outbox");
        for (recs) |r| {
            const name = try std.fmt.allocPrint(a, "decisions/outbox/{d}-{s}.json", .{ now_ms, r.source[5..] });
            const json = try std.json.Stringify.valueAlloc(a, r, .{});
            try self.hearth.writeFile(self.io, .{ .sub_path = name, .data = json });
        }
    }

    fn writeFail(self: *Routine, now_ms: i64, err: anyerror) !void {
        try self.hearth.createDirPath(self.io, "observations");
        var buf: [128]u8 = undefined;
        const msg = try std.fmt.bufPrint(&buf, "{d} FEED_FAIL {s}\n", .{ now_ms, @errorName(err) });
        try self.hearth.writeFile(self.io, .{ .sub_path = "observations/latest.log", .data = msg });
        try self.hearth.writeFile(self.io, .{ .sub_path = "feed_fail.flag", .data = msg });
    }
};

/// goj30: evidence items for one tick's feed data.
pub fn feedEvidence(a: std.mem.Allocator, now_ms: i64, source: []const u8, stale: bool, hourly: []const dgb.Bar, spot: [3]f64) !evidence.Store {
    var s = evidence.Store.init(a);
    const last: dgb.Bar = if (hourly.len > 0) hourly[hourly.len - 1] else .{ .t = 0, .o = 0, .h = 0, .l = 0, .c = 0 };
    const src = try std.fmt.allocPrint(a, "feed:{s}", .{source});
    _ = try s.add("close", src, "DGB", last.t, last.c, try std.fmt.allocPrint(a, "DGB hourly close {d} at t={d} source={s}", .{ last.c, last.t, source }));
    const syms = [_][]const u8{ "BTC", "LTC", "SOL" };
    for (syms, 0..) |sym, i| {
        _ = try s.add("spot", src, sym, now_ms, spot[i], try std.fmt.allocPrint(a, "{s} spot {d} source={s}", .{ sym, spot[i], source }));
    }
    _ = try s.add("feed", src, "", now_ms, @floatFromInt(hourly.len), try std.fmt.allocPrint(a, "feed status source={s} stale={s} bars={d}", .{ source, if (stale) "true" else "false", hourly.len }));
    return s;
}

test "feed evidence ids e1..e5" {
    var arena: std.heap.ArenaAllocator = .init(std.testing.allocator);
    defer arena.deinit();
    const bars = [_]dgb.Bar{.{ .t = 5, .o = 1, .h = 1, .l = 1, .c = 0.0025 }};
    const s = try feedEvidence(arena.allocator(), 10, "cryptocom", false, &bars, .{ 59000, 44, 70 });
    try std.testing.expectEqual(@as(usize, 5), s.items.items.len);
    try std.testing.expectEqualStrings("DGB hourly close 0.0025 at t=5 source=cryptocom", s.items.items[0].summary);
    try std.testing.expectEqualStrings("e5", s.items.items[4].id);
}

/// Group one tick's trade events by ledger into decision records (rating from net BUY/SELL count).
pub fn callsFromEvents(a: std.mem.Allocator, now_ms: i64, evs: []const dgb.Event, dgb_px: f64, source: []const u8) ![]dlog.Decision {
    var out: std.ArrayList(dlog.Decision) = .empty;
    inline for (.{ "S1", "S5" }) |led| {
        var buys: usize = 0;
        var sells: usize = 0;
        var usd: f64 = 0;
        var step: f64 = 0;
        for (evs) |ev| {
            if (!std.mem.eql(u8, ev.ledger, led) or ev.asset != .DGB) continue;
            switch (ev.action) {
                .buy => buys += 1,
                .sell => sells += 1,
                else => continue,
            }
            usd += ev.usd;
            if (ev.step > 0) step = ev.step;
        }
        if (buys + sells > 0) {
            const rating: []const u8 = if (buys > sells) "buy" else if (sells > buys) "sell" else "hold";
            const thesis = try std.fmt.allocPrint(a, "{s} paper engine: {d} BUY / {d} SELL fill(s), ${d:.2} notional, grid step {d:.1}%", .{ led, buys, sells, usd, step * 100 });
            const data_used = try a.alloc([]const u8, 1);
            data_used[0] = try std.fmt.allocPrint(a, "feed:{s}@{d}", .{ source, now_ms });
            try out.append(a, .{
                .id = try std.fmt.allocPrint(a, "d{d}-{s}", .{ now_ms, led }),
                .ts = now_ms,
                .symbol = "DGB",
                .source = "desk:" ++ led,
                .thesis = thesis,
                .rating = rating,
                .entry_price = dgb_px,
                .data_used = data_used,
            });
        }
    }
    return out.items;
}

test "tick trades become decision records per ledger" {
    var arena: std.heap.ArenaAllocator = .init(std.testing.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    const evs = [_]dgb.Event{
        .{ .ledger = "S1", .t_ms = 1, .action = .buy, .asset = .DGB, .qty = 100, .price = 0.0025, .usd = 25, .reason = .grid_level, .step = 0.04 },
        .{ .ledger = "S1", .t_ms = 2, .action = .buy, .asset = .DGB, .qty = 100, .price = 0.0024, .usd = 24, .reason = .grid_level, .step = 0.04 },
        .{ .ledger = "S5", .t_ms = 2, .action = .sell, .asset = .DGB, .qty = 50, .price = 0.0026, .usd = 13, .reason = .round_trip },
        .{ .ledger = "S5", .t_ms = 3, .action = .siphon, .asset = .BTC, .usd = 1, .reason = .siphon_cheapest },
    };
    const recs = try callsFromEvents(a, 1000, &evs, 0.0025, "cryptocom");
    try std.testing.expectEqual(@as(usize, 2), recs.len);
    try std.testing.expectEqualStrings("buy", recs[0].rating);
    try std.testing.expectEqualStrings("desk:S1", recs[0].source);
    try std.testing.expectEqualStrings("sell", recs[1].rating);
    try std.testing.expect(std.mem.indexOf(u8, recs[0].thesis, "2 BUY / 0 SELL") != null);
    try std.testing.expectEqual(@as(usize, 0), (try callsFromEvents(a, 1000, evs[3..], 0.0025, "x")).len);
}

pub fn main(init: std.process.Init) !void {
    const gpa = init.arena.allocator();
    const io = init.io;
    const cwd = std.Io.Dir.cwd();
    const args = try init.minimal.args.toSlice(gpa);
    const loop = args.len > 1 and std.mem.eql(u8, args[1], "--loop");

    try cwd.createDirPath(io, "zig-out/hearth/state");
    try cwd.createDirPath(io, "zig-out/hearth/observations");
    const hdir = try cwd.openDir(io, "zig-out/hearth", .{});

    var r = try Routine.init(gpa, io, hdir);
    defer r.deinit();
    if (init.environ_map.get("ARCIS_FEED_CACHE")) |p| {
        if (p.len > 0) r.feed.cache_path = p;
    }

    while (true) {
        const now_ts = std.Io.Clock.real.now(io);
        const now: i64 = now_ts.toMilliseconds();
        r.runOnce(now) catch |e| std.debug.print("routine error: {s}\n", .{@errorName(e)});
        std.debug.print("tick at {d} done\n", .{now});
        if (!loop) break;
        // sleep 2h
        std.Io.Clock.Duration.sleep(.{ .raw = .{ .nanoseconds = 2 * 3600 * 1_000_000_000 }, .clock = .real }, io) catch break;
    }
}
