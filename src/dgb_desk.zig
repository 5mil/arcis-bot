//! Thin paper desk for the arcis bot.
//! Owns S1 and S5 ledgers under a hearth directory, loads/saves state,
//! and drives one tick via the arcis-dgb engine.
//!
//! PAPER ONLY. No exchange clients, keys, orders or wallets.
//!
//! Usage (from a bot binary that has arcis_dgb on its module path):
//!   const desk = @import("dgb_desk");
//!   var d = try desk.Desk.init(gpa, io, hearth_dir);
//!   defer d.deinit();
//!   try d.tickOnce(now_ms, feed, sink);
const std = @import("std");
const dgb = @import("arcis_dgb");
/// goj30 (t361u): risk-review gate used by tickReviewed.
pub const risk = @import("risk_review");

pub const LedgerName = enum { S1, S5 };

pub const Desk = struct {
    gpa: std.mem.Allocator,
    io: std.Io,
    hearth: std.Io.Dir,
    cfg: dgb.Config = dgb.config.default,
    ledgers: [2]?dgb.Ledger = .{ null, null },

    pub fn init(gpa: std.mem.Allocator, io: std.Io, hearth: std.Io.Dir) !Desk {
        var self = Desk{ .gpa = gpa, .io = io, .hearth = hearth };
        try self.load();
        return self;
    }

    pub fn deinit(self: *Desk) void {
        // Ledgers are value types; nothing to free beyond what the caller owns.
        _ = self;
    }

    fn statePath(name: LedgerName) []const u8 {
        return switch (name) {
            .S1 => "state/S1.json",
            .S5 => "state/S5.json",
        };
    }

    fn params(name: LedgerName) dgb.Params {
        return switch (name) {
            .S1 => dgb.config.s1,
            .S5 => dgb.config.s5,
        };
    }

    fn load(self: *Desk) !void {
        inline for ([_]LedgerName{ .S1, .S5 }) |n| {
            const path = statePath(n);
            self.ledgers[@intFromEnum(n)] = dgb.state.loadFile(self.gpa, self.io, self.hearth, path) catch null;
        }
    }

    fn save(self: *Desk, name: LedgerName, led: *const dgb.Ledger) !void {
        try dgb.state.saveFile(self.gpa, self.io, self.hearth, statePath(name), led);
    }

    /// One routine tick for both ledgers.
    /// Feed failure leaves the corresponding ledger untouched.
    pub fn tickOnce(self: *Desk, now_ms: i64, feed: dgb.Feed, sink: dgb.Sink) !void {
        inline for ([_]LedgerName{ .S1, .S5 }) |n| {
            var stats: dgb.desk.RunStats = .{};
            const name_str = @tagName(n);
            try dgb.desk.tickOnce(&self.cfg, feed, name_str, params(n), &self.ledgers[@intFromEnum(n)], now_ms, sink, &stats);
            if (self.ledgers[@intFromEnum(n)]) |*led| {
                try self.save(n, led);
            }
        }
    }

    pub const Veto = struct { ledger: LedgerName, verdict: risk.Verdict, proposal: risk.Proposal };

    /// goj30: one routine tick where every ledger's trades must pass the risk review first. Each ledger is ticked
    /// on a copy; an approved copy is committed (saved, events forwarded to `sink`), a vetoed one is dropped so the
    /// ledger stays exactly as it was. The feed is fetched once and shared by both ledgers. A feed failure leaves
    /// everything untouched, like tickOnce. Returns the vetoes (allocated with `a`).
    pub fn tickReviewed(self: *Desk, a: std.mem.Allocator, now_ms: i64, feed: dgb.Feed, sink: dgb.Sink, caps: risk.Caps) ![]const Veto {
        var vetoes: std.ArrayList(Veto) = .empty;
        const snap = feed.fetch(now_ms) catch return vetoes.items;
        if (snap.hourly.len == 0) return vetoes.items;
        var fixed: FixedFeed = .{ .snap = snap };
        const px: dgb.Prices = .{ .dgb = snap.hourly[snap.hourly.len - 1].c, .maj = snap.spot };
        inline for ([_]LedgerName{ .S1, .S5 }) |n| {
            const i = @intFromEnum(n);
            const before = self.ledgers[i];
            var trial = before;
            var ls = dgb.ListSink.init(self.gpa);
            defer ls.deinit();
            var stats: dgb.desk.RunStats = .{};
            try dgb.desk.tickOnce(&self.cfg, fixed.feed(), @tagName(n), params(n), &trial, now_ms, ls.sink(), &stats);
            var ok = true;
            if (before) |b| if (trial) |*tr| {
                const p = proposalFor(&self.cfg, @tagName(n), &b, tr, ls.list.items, px);
                const v = try risk.review(a, caps, p);
                if (!v.approve) {
                    ok = false;
                    try vetoes.append(a, .{ .ledger = n, .verdict = v, .proposal = p });
                }
            };
            if (ok) {
                self.ledgers[i] = trial;
                for (ls.list.items) |ev| try sink.emit(ev);
                if (self.ledgers[i]) |*led| try self.save(n, led);
            }
        }
        return vetoes.items;
    }

    /// Numbers the risk review sees for one ledger tick.
    pub fn proposalFor(cfg: *const dgb.Config, name: []const u8, before: *const dgb.Ledger, after: *const dgb.Ledger, evs: []const dgb.Event, px: dgb.Prices) risk.Proposal {
        var p: risk.Proposal = .{
            .ledger = name,
            .equity_before = dgb.score.usdTotal(cfg, before, px),
            .equity_after = dgb.score.usdTotal(cfg, after, px),
            .peak = @max(before.peak_usd, after.peak_usd),
            .exposure_before = riskAssets(before, px),
            .exposure_after = riskAssets(after, px),
        };
        for (evs) |ev| switch (ev.action) {
            .buy => {
                p.buys += 1;
                p.largest_buy_usd = @max(p.largest_buy_usd, ev.usd);
            },
            .sell => p.sells += 1,
            else => {},
        };
        return p;
    }

    /// Non-USD book value (DGB + BTC/LTC/SOL held in the trading book; the siphon vault is excluded).
    pub fn riskAssets(l: *const dgb.Ledger, px: dgb.Prices) f64 {
        var v = l.h.dgb * px.dgb;
        for (0..3) |k| v += l.h.maj[k] * px.maj[k];
        return v;
    }

    /// Score report for a ledger (null if not yet created).
    pub fn report(self: *const Desk, name: LedgerName, px: dgb.Prices) ?dgb.score.Report {
        const led = self.ledgers[@intFromEnum(name)] orelse return null;
        return dgb.score.report(&self.cfg, &led, px);
    }
};

/// A feed that always returns one already-fetched snapshot (so both ledgers and the review see the same data).
const FixedFeed = struct {
    snap: dgb.iface.Snapshot,
    fn feed(self: *FixedFeed) dgb.Feed {
        return .{ .ptr = self, .vtable = &.{ .fetch = fetchImpl } };
    }
    fn fetchImpl(ptr: *anyopaque, _: i64) dgb.iface.FeedError!dgb.iface.Snapshot {
        const self: *FixedFeed = @ptrCast(@alignCast(ptr));
        return self.snap;
    }
};

test "tickReviewed: caps off matches tickOnce; strict caps veto buys and keep the ledger unchanged" {
    const gpa = std.testing.allocator;
    const io = std.testing.io;
    var arena: std.heap.ArenaAllocator = .init(gpa);
    defer arena.deinit();
    const a = arena.allocator();
    var bars = try dgb.data.loadFile(gpa, io, "src/arcis-dgb/testdata/bars.json");
    defer bars.deinit(gpa);
    var tmp = std.testing.tmpDir(.{});
    defer tmp.cleanup();
    try tmp.dir.createDirPath(io, "plain/state");
    try tmp.dir.createDirPath(io, "off/state");
    try tmp.dir.createDirPath(io, "strict/state");
    var plain = try Desk.init(gpa, io, try tmp.dir.openDir(io, "plain", .{}));
    var off = try Desk.init(gpa, io, try tmp.dir.openDir(io, "off", .{}));
    var strict = try Desk.init(gpa, io, try tmp.dir.openDir(io, "strict", .{}));
    var rf: dgb.iface.ReplayFeed = .{ .bars = &bars };
    const t0 = bars.hourly[bars.hourly.len / 2].t;
    var vetoes: usize = 0;
    var tick: i64 = 0;
    while (tick < 12 * 45) : (tick += 1) { // 45 days of 2-hour ticks
        const now = t0 + tick * 2 * dgb.engine.hour_ms;
        try plain.tickOnce(now, rf.feed(), dgb.engine.null_sink);
        _ = try off.tickReviewed(a, now, rf.feed(), dgb.engine.null_sink, .{ .enabled = false });
        const before = strict.ledgers;
        const v = try strict.tickReviewed(a, now, rf.feed(), dgb.engine.null_sink, .{ .max_position_frac = 1e-9 });
        for (v) |x| {
            vetoes += 1;
            try std.testing.expectEqualStrings("position", x.verdict.rule);
            // vetoed ledger is exactly what it was before the tick
            const i = @intFromEnum(x.ledger);
            try std.testing.expectEqual(before[i].?.fills, strict.ledgers[i].?.fills);
            try std.testing.expectEqual(before[i].?.h.dgb, strict.ledgers[i].?.h.dgb);
        }
    }
    inline for (.{ LedgerName.S1, LedgerName.S5 }) |n| {
        const i = @intFromEnum(n);
        try std.testing.expectEqual(plain.ledgers[i].?.fills, off.ledgers[i].?.fills);
        try std.testing.expectEqual(plain.ledgers[i].?.h.dgb, off.ledgers[i].?.h.dgb);
    }
    try std.testing.expect(vetoes > 0);
    // strict caps never let a buy through
    try std.testing.expect(strict.ledgers[0].?.grid.inv_len == 0);
}
