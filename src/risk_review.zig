//! risk_review: a risk-review stage every paper trade must pass (goj30 / t361u; idea borrowed from TradingAgents'
//! separate risk stage, written fresh for Arcis as a framework gate, not a strategy).
//!
//! The paper tick first runs a ledger on a copy, then this review looks at what the tick would do: the largest
//! single buy against equity, risk-asset exposure after the tick, drawdown from peak equity, and the number of
//! fills. Approve commits the copy; veto keeps the ledger as it was and logs a human-readable reason with the
//! numbers. Exposure-reducing ticks (sells only) are never blocked by the position/exposure/drawdown caps.
//! Caps are configurable (hearth risk.json); all math goes through the deterministic calculator. PAPER ONLY.
const std = @import("std");
const calc = @import("calc");

pub const Caps = struct {
    enabled: bool = true,
    /// largest single buy / equity before the tick
    max_position_frac: f64 = 0.25,
    /// risk-asset (non-USD) book value / equity after the tick, when the tick increases exposure
    max_exposure_frac: f64 = 0.90,
    /// (peak equity - equity after) / peak; blocks new buys while deeper than this
    max_drawdown_from_peak: f64 = 0.25,
    /// fills (buys + sells) in one tick
    max_trades_per_tick: u32 = 24,
};

pub const default_caps: Caps = .{};

pub const Proposal = struct {
    ledger: []const u8 = "",
    equity_before: f64,
    equity_after: f64,
    peak: f64,
    exposure_before: f64,
    exposure_after: f64,
    largest_buy_usd: f64 = 0,
    buys: u32 = 0,
    sells: u32 = 0,
};

pub const Verdict = struct {
    approve: bool,
    /// "" | trades | position | exposure | drawdown | invalid
    rule: []const u8 = "",
    reason: []const u8 = "",
    value: f64 = 0,
    cap: f64 = 0,
};

fn pct(buf: []u8, x: f64) []const u8 {
    return std.fmt.bufPrint(buf, "{d:.1}%", .{x * 100}) catch "?";
}

pub fn review(a: std.mem.Allocator, caps: Caps, p: Proposal) !Verdict {
    if (!caps.enabled) return .{ .approve = true, .reason = "risk review disabled" };
    const trades = p.buys + p.sells;
    if (trades == 0) return .{ .approve = true, .reason = "no trades" };
    var b1: [32]u8 = undefined;
    var b2: [32]u8 = undefined;
    if (!(p.equity_before > 0) or !(p.equity_after > 0)) {
        return .{ .approve = false, .rule = "invalid", .reason = try std.fmt.allocPrint(a, "{s} veto: equity is not positive (before ${d:.2}, after ${d:.2})", .{ p.ledger, p.equity_before, p.equity_after }) };
    }
    if (trades > caps.max_trades_per_tick) {
        return .{ .approve = false, .rule = "trades", .value = @floatFromInt(trades), .cap = @floatFromInt(caps.max_trades_per_tick), .reason = try std.fmt.allocPrint(a, "{s} veto: {d} fills in one tick (cap {d})", .{ p.ledger, trades, caps.max_trades_per_tick }) };
    }
    if (p.buys == 0) return .{ .approve = true, .reason = "reduces exposure only" };

    const pos = try calc.eval("buy / equity", &.{ .{ .name = "buy", .value = p.largest_buy_usd }, .{ .name = "equity", .value = p.equity_before } });
    if (pos > caps.max_position_frac) {
        return .{ .approve = false, .rule = "position", .value = pos, .cap = caps.max_position_frac, .reason = try std.fmt.allocPrint(a, "{s} veto: single buy ${d:.2} is {s} of equity ${d:.2} (cap {s})", .{ p.ledger, p.largest_buy_usd, pct(&b1, pos), p.equity_before, pct(&b2, caps.max_position_frac) }) };
    }
    const exp_after = try calc.eval("x / equity", &.{ .{ .name = "x", .value = p.exposure_after }, .{ .name = "equity", .value = p.equity_after } });
    if (exp_after > caps.max_exposure_frac and p.exposure_after > p.exposure_before) {
        return .{ .approve = false, .rule = "exposure", .value = exp_after, .cap = caps.max_exposure_frac, .reason = try std.fmt.allocPrint(a, "{s} veto: exposure would be {s} of equity (${d:.2} of ${d:.2}; cap {s})", .{ p.ledger, pct(&b1, exp_after), p.exposure_after, p.equity_after, pct(&b2, caps.max_exposure_frac) }) };
    }
    const peak = @max(p.peak, p.equity_before);
    const dd = try calc.drawdownFrom(peak, p.equity_after);
    if (dd > caps.max_drawdown_from_peak) {
        return .{ .approve = false, .rule = "drawdown", .value = dd, .cap = caps.max_drawdown_from_peak, .reason = try std.fmt.allocPrint(a, "{s} veto: drawdown {s} from peak ${d:.2} blocks new buys (cap {s})", .{ p.ledger, pct(&b1, dd), peak, pct(&b2, caps.max_drawdown_from_peak) }) };
    }
    return .{ .approve = true, .reason = "within caps" };
}

/// Parse hearth risk.json; missing fields keep defaults, out-of-range values fall back to the default (logged).
pub fn parseCaps(a: std.mem.Allocator, raw: []const u8) Caps {
    var c = std.json.parseFromSliceLeaky(Caps, a, raw, .{ .ignore_unknown_fields = true }) catch |e| {
        std.log.warn("risk.json unreadable ({s}); using default caps", .{@errorName(e)});
        return default_caps;
    };
    inline for (.{ "max_position_frac", "max_exposure_frac", "max_drawdown_from_peak" }) |f| {
        const v = @field(c, f);
        if (!(v > 0 and v <= 1)) {
            std.log.warn("risk.json {s}={d} out of (0,1]; using default", .{ f, v });
            @field(c, f) = @field(default_caps, f);
        }
    }
    return c;
}

// ---------------------------------------------------------------- tests
const t = std.testing;

fn base() Proposal {
    return .{ .ledger = "S1", .equity_before = 1000, .equity_after = 1000, .peak = 1000, .exposure_before = 500, .exposure_after = 550, .largest_buy_usd = 50, .buys = 1 };
}

test "within caps approves; no trades approves" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    try t.expect((try review(a, .{}, base())).approve);
    var p = base();
    p.buys = 0;
    try t.expect((try review(a, .{}, p)).approve);
}

test "position cap and boundary" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    var p = base();
    p.largest_buy_usd = 250; // exactly 25%: allowed
    try t.expect((try review(a, .{}, p)).approve);
    p.largest_buy_usd = 312;
    const v = try review(a, .{}, p);
    try t.expect(!v.approve);
    try t.expectEqualStrings("position", v.rule);
    try t.expectEqualStrings("S1 veto: single buy $312.00 is 31.2% of equity $1000.00 (cap 25.0%)", v.reason);
}

test "exposure cap only when exposure grows" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    var p = base();
    p.exposure_before = 900;
    p.exposure_after = 950;
    const v = try review(a, .{}, p);
    try t.expect(!v.approve);
    try t.expectEqualStrings("exposure", v.rule);
    try t.expectApproxEqAbs(@as(f64, 0.95), v.value, 1e-9);
    p.exposure_after = 899; // shrinking: allowed even above the cap
    p.exposure_before = 960;
    try t.expect((try review(a, .{}, p)).approve);
}

test "drawdown from peak blocks buys, never sells" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    var p = base();
    p.peak = 1400;
    p.equity_after = 1000; // 28.6% below peak
    const v = try review(a, .{}, p);
    try t.expect(!v.approve);
    try t.expectEqualStrings("drawdown", v.rule);
    try t.expect(std.mem.indexOf(u8, v.reason, "drawdown 28.6% from peak $1400.00") != null);
    p.buys = 0;
    p.sells = 2;
    try t.expect((try review(a, .{}, p)).approve);
}

test "trade count cap, invalid equity, disabled flag" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    var p = base();
    p.buys = 20;
    p.sells = 5;
    try t.expectEqualStrings("trades", (try review(a, .{}, p)).rule);
    p = base();
    p.equity_after = 0;
    try t.expectEqualStrings("invalid", (try review(a, .{}, p)).rule);
    p.largest_buy_usd = 900;
    try t.expect((try review(a, .{ .enabled = false }, p)).approve);
}

test "caps config defaults and validation" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    const d = parseCaps(a, "{}");
    try t.expectEqual(@as(f64, 0.25), d.max_position_frac);
    try t.expect(d.enabled);
    const c = parseCaps(a, "{\"max_position_frac\":0.1,\"max_exposure_frac\":7,\"enabled\":false}");
    try t.expectEqual(@as(f64, 0.1), c.max_position_frac);
    try t.expectEqual(@as(f64, 0.90), c.max_exposure_frac);
    try t.expect(!c.enabled);
    try t.expectEqual(@as(f64, 0.25), parseCaps(a, "not json").max_position_frac);
}
