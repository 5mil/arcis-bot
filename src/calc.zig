//! calc: deterministic calculator for Arcis Bot (goj30 / t361u, idea borrowed from TradingAgents' safe calculator).
//!
//! The bot does arithmetic, returns, drawdown, volatility and correlation by computation, never by the model.
//! Safe by construction: a small recursive-descent parser over bytes. There is no eval, no code, no allocation,
//! and the only names it knows are a fixed whitelist of functions/constants plus caller-supplied variables.
//! Bounded input length and nesting depth; every failure is an error value, never a panic. Local only.
const std = @import("std");

pub const Error = error{ Empty, TooLong, TooDeep, Syntax, UnknownName, DivByZero, Domain, BadArgs };

pub const Var = struct { name: []const u8, value: f64 };

pub const max_len: usize = 512;
pub const max_depth: usize = 32;
pub const max_series: usize = 4096;

/// Evaluate `src` (numbers, + - * / ^, parentheses, postfix % = /100, whitelisted functions, constants pi/e,
/// and the given variables). `-2^2` is -4 (power binds tighter than unary minus); `^` is right-associative.
pub fn eval(src: []const u8, vars: []const Var) Error!f64 {
    const s = std.mem.trim(u8, src, " \t\r\n");
    if (s.len == 0) return error.Empty;
    if (s.len > max_len) return error.TooLong;
    var p: Parser = .{ .s = s, .vars = vars };
    const v = try p.expr(0);
    p.ws();
    if (p.i != p.s.len) return error.Syntax;
    return finite(v);
}

fn finite(v: f64) Error!f64 {
    if (std.math.isNan(v) or std.math.isInf(v)) return error.Domain;
    return v;
}

const Parser = struct {
    s: []const u8,
    i: usize = 0,
    vars: []const Var,

    fn ws(p: *Parser) void {
        while (p.i < p.s.len and (p.s[p.i] == ' ' or p.s[p.i] == '\t')) p.i += 1;
    }
    fn peek(p: *Parser) u8 {
        p.ws();
        return if (p.i < p.s.len) p.s[p.i] else 0;
    }
    fn expr(p: *Parser, d: usize) Error!f64 {
        if (d > max_depth) return error.TooDeep;
        var v = try p.term(d);
        while (true) switch (p.peek()) {
            '+' => {
                p.i += 1;
                v += try p.term(d);
            },
            '-' => {
                p.i += 1;
                v -= try p.term(d);
            },
            else => return v,
        };
    }
    fn term(p: *Parser, d: usize) Error!f64 {
        var v = try p.unary(d);
        while (true) switch (p.peek()) {
            '*', 'x' => {
                // 'x' as multiply only between operands like "3 x 4" (never part of a name: names start the operand)
                if (p.s[p.i] == 'x' and !(p.i + 1 < p.s.len and (p.s[p.i + 1] == ' ' or std.ascii.isDigit(p.s[p.i + 1])))) return v;
                p.i += 1;
                v *= try p.unary(d);
            },
            'o' => {
                // "15% of 2400": "of" between operands is multiply
                if (!(p.i + 2 < p.s.len and p.s[p.i + 1] == 'f' and p.s[p.i + 2] == ' ')) return v;
                p.i += 2;
                v *= try p.unary(d);
            },
            '/' => {
                p.i += 1;
                const r = try p.unary(d);
                if (r == 0) return error.DivByZero;
                v /= r;
            },
            else => return v,
        };
    }
    fn unary(p: *Parser, d: usize) Error!f64 {
        if (d > max_depth) return error.TooDeep;
        switch (p.peek()) {
            '-' => {
                p.i += 1;
                return -(try p.unary(d + 1));
            },
            '+' => {
                p.i += 1;
                return p.unary(d + 1);
            },
            else => return p.power(d),
        }
    }
    fn power(p: *Parser, d: usize) Error!f64 {
        var base = try p.postfix(d);
        if (p.peek() == '^') {
            p.i += 1;
            const e = try p.unary(d + 1);
            base = try finite(std.math.pow(f64, base, e));
        }
        return base;
    }
    fn postfix(p: *Parser, d: usize) Error!f64 {
        var v = try p.primary(d);
        while (p.peek() == '%') {
            p.i += 1;
            v /= 100.0;
        }
        return v;
    }
    fn primary(p: *Parser, d: usize) Error!f64 {
        const c = p.peek();
        if (c == '(') {
            p.i += 1;
            const v = try p.expr(d + 1);
            if (p.peek() != ')') return error.Syntax;
            p.i += 1;
            return v;
        }
        if (std.ascii.isDigit(c) or c == '.') return p.number();
        if (std.ascii.isAlphabetic(c) or c == '_') return p.name(d);
        return error.Syntax;
    }
    fn number(p: *Parser) Error!f64 {
        const st = p.i;
        while (p.i < p.s.len and (std.ascii.isDigit(p.s[p.i]) or p.s[p.i] == '.')) p.i += 1;
        if (p.i < p.s.len and (p.s[p.i] == 'e' or p.s[p.i] == 'E')) {
            var j = p.i + 1;
            if (j < p.s.len and (p.s[j] == '+' or p.s[j] == '-')) j += 1;
            if (j < p.s.len and std.ascii.isDigit(p.s[j])) {
                p.i = j;
                while (p.i < p.s.len and std.ascii.isDigit(p.s[p.i])) p.i += 1;
            }
        }
        return std.fmt.parseFloat(f64, p.s[st..p.i]) catch error.Syntax;
    }
    fn name(p: *Parser, d: usize) Error!f64 {
        const st = p.i;
        while (p.i < p.s.len and (std.ascii.isAlphanumeric(p.s[p.i]) or p.s[p.i] == '_')) p.i += 1;
        const n = p.s[st..p.i];
        if (p.peek() == '(') {
            p.i += 1;
            var args: [8]f64 = undefined;
            var na: usize = 0;
            if (p.peek() != ')') while (true) {
                if (na == args.len) return error.BadArgs;
                args[na] = try p.expr(d + 1);
                na += 1;
                const ch = p.peek();
                if (ch == ',') {
                    p.i += 1;
                    continue;
                }
                break;
            };
            if (p.peek() != ')') return error.Syntax;
            p.i += 1;
            return call(n, args[0..na]);
        }
        if (eqi(n, "pi")) return std.math.pi;
        if (eqi(n, "e")) return std.math.e;
        for (p.vars) |v| if (std.mem.eql(u8, v.name, n)) return v.value;
        return error.UnknownName;
    }
};

fn eqi(a: []const u8, b: []const u8) bool {
    return std.ascii.eqlIgnoreCase(a, b);
}

fn call(n: []const u8, a: []const f64) Error!f64 {
    const one = a.len == 1;
    if (eqi(n, "abs") and one) return @abs(a[0]);
    if (eqi(n, "sqrt") and one) return if (a[0] < 0) error.Domain else @sqrt(a[0]);
    if (eqi(n, "ln") and one) return if (a[0] <= 0) error.Domain else @log(a[0]);
    if (eqi(n, "log10") and one) return if (a[0] <= 0) error.Domain else std.math.log10(a[0]);
    if (eqi(n, "exp") and one) return finite(@exp(a[0]));
    if (eqi(n, "round") and one) return @round(a[0]);
    if (eqi(n, "floor") and one) return @floor(a[0]);
    if (eqi(n, "ceil") and one) return @ceil(a[0]);
    if (eqi(n, "round") and a.len == 2) {
        if (a[1] < 0 or a[1] > 12) return error.BadArgs;
        const m = std.math.pow(f64, 10, @round(a[1]));
        return @round(a[0] * m) / m;
    }
    if ((eqi(n, "min") or eqi(n, "max")) and a.len >= 1) {
        var v = a[0];
        for (a[1..]) |x| v = if (eqi(n, "min")) @min(v, x) else @max(v, x);
        return v;
    }
    if (a.len == 0 or a.len > 8) return error.BadArgs;
    return error.UnknownName;
}

// ---------------------------------------------------------------- series helpers (no allocation)

/// b / a - 1.
pub fn simpleReturn(a: f64, b: f64) Error!f64 {
    if (a == 0) return error.DivByZero;
    return finite(b / a - 1);
}

/// ln(b / a).
pub fn logReturn(a: f64, b: f64) Error!f64 {
    if (a <= 0 or b <= 0) return error.Domain;
    return @log(b / a);
}

/// last / first - 1.
pub fn cumulativeReturn(xs: []const f64) Error!f64 {
    if (xs.len < 2) return error.BadArgs;
    return simpleReturn(xs[0], xs[xs.len - 1]);
}

/// (peak - value) / peak, 0 when value >= peak.
pub fn drawdownFrom(peak: f64, value: f64) Error!f64 {
    if (peak <= 0) return error.Domain;
    return if (value >= peak) 0 else (peak - value) / peak;
}

/// Largest peak-to-trough fall as a fraction (0 = never fell).
pub fn maxDrawdown(xs: []const f64) Error!f64 {
    if (xs.len == 0) return error.BadArgs;
    var peak = xs[0];
    var dd: f64 = 0;
    for (xs) |x| {
        if (x <= 0) return error.Domain;
        if (x > peak) peak = x;
        dd = @max(dd, (peak - x) / peak);
    }
    return dd;
}

pub fn mean(xs: []const f64) Error!f64 {
    if (xs.len == 0) return error.BadArgs;
    var s: f64 = 0;
    for (xs) |x| s += x;
    return s / @as(f64, @floatFromInt(xs.len));
}

/// Sample standard deviation (n - 1).
pub fn stdev(xs: []const f64) Error!f64 {
    if (xs.len < 2) return error.BadArgs;
    const m = try mean(xs);
    var s: f64 = 0;
    for (xs) |x| s += (x - m) * (x - m);
    return @sqrt(s / @as(f64, @floatFromInt(xs.len - 1)));
}

/// Sample stdev of period-over-period simple returns of a price series (not annualized).
pub fn volatility(prices: []const f64) Error!f64 {
    if (prices.len < 3) return error.BadArgs;
    const n = prices.len - 1;
    var s: f64 = 0;
    for (1..prices.len) |i| s += try simpleReturn(prices[i - 1], prices[i]);
    const m = s / @as(f64, @floatFromInt(n));
    var v: f64 = 0;
    for (1..prices.len) |i| {
        const r = try simpleReturn(prices[i - 1], prices[i]);
        v += (r - m) * (r - m);
    }
    return @sqrt(v / @as(f64, @floatFromInt(n - 1)));
}

/// Pearson correlation of two equal-length series.
pub fn correlation(xs: []const f64, ys: []const f64) Error!f64 {
    if (xs.len != ys.len or xs.len < 2) return error.BadArgs;
    const mx = try mean(xs);
    const my = try mean(ys);
    var sxy: f64 = 0;
    var sxx: f64 = 0;
    var syy: f64 = 0;
    for (xs, ys) |x, y| {
        sxy += (x - mx) * (y - my);
        sxx += (x - mx) * (x - mx);
        syy += (y - my) * (y - my);
    }
    if (sxx == 0 or syy == 0) return error.Domain;
    return finite(sxy / @sqrt(sxx * syy));
}

/// Parse "1, 2 3;4" style number lists into `buf` (separators: comma, space, tab).
pub fn parseSeries(s: []const u8, buf: []f64) Error![]f64 {
    var n: usize = 0;
    var it = std.mem.tokenizeAny(u8, s, ", \t\r\n");
    while (it.next()) |tok| {
        if (n == buf.len) return error.TooLong;
        buf[n] = std.fmt.parseFloat(f64, tok) catch return error.Syntax;
        if (std.math.isNan(buf[n]) or std.math.isInf(buf[n])) return error.Domain;
        n += 1;
    }
    if (n == 0) return error.Empty;
    return buf[0..n];
}

// ---------------------------------------------------------------- formatting + bot surface

/// Integers print without decimals; others are rounded to 10 decimals.
pub fn fmtNum(buf: []u8, x: f64) []const u8 {
    if (@abs(x) < 1e15 and x == @round(x)) return std.fmt.bufPrint(buf, "{d:.0}", .{x}) catch "?";
    const r = @round(x * 1e10) / 1e10;
    return std.fmt.bufPrint(buf, "{d}", .{r}) catch "?";
}

pub const Op = enum { expr, ret, logret, cumret, drawdown, vol, corr, mean, stdev };

pub fn opFromName(n: []const u8) ?Op {
    const map = [_]struct { []const u8, Op }{
        .{ "return", .ret },     .{ "ret", .ret },           .{ "logreturn", .logret }, .{ "logret", .logret },
        .{ "cumret", .cumret },  .{ "cumulative", .cumret }, .{ "drawdown", .drawdown }, .{ "maxdd", .drawdown },
        .{ "dd", .drawdown },    .{ "vol", .vol },           .{ "volatility", .vol },   .{ "corr", .corr },
        .{ "correlation", .corr }, .{ "mean", .mean },       .{ "avg", .mean },         .{ "stdev", .stdev },
        .{ "sd", .stdev },
    };
    for (map) |m| if (eqi(m[0], n)) return m[1];
    return null;
}

/// Run a series operation. `ys` is only used by corr; `xs` holds [a, b] for ret/logret.
pub fn runOp(op: Op, xs: []const f64, ys: []const f64) Error!f64 {
    return switch (op) {
        .expr => error.BadArgs,
        .ret => if (xs.len == 2) simpleReturn(xs[0], xs[1]) else error.BadArgs,
        .logret => if (xs.len == 2) logReturn(xs[0], xs[1]) else error.BadArgs,
        .cumret => cumulativeReturn(xs),
        .drawdown => maxDrawdown(xs),
        .vol => volatility(xs),
        .corr => correlation(xs, ys),
        .mean => mean(xs),
        .stdev => stdev(xs),
    };
}

fn isPct(op: Op) bool {
    return op == .ret or op == .cumret or op == .drawdown or op == .vol;
}

/// Chat command: "/calc <expr>" or "/calc <op> <numbers> [; <numbers>]" (also "calc: ..."). Returns null when the
/// message is not a calc command. The reply is computed here, deterministically; no model is involved.
pub fn command(a: std.mem.Allocator, message: []const u8) !?[]const u8 {
    const m = std.mem.trim(u8, message, " \t\r\n");
    const rest = blk: {
        inline for (.{ "/calc ", "calc: ", "calc:" }) |pre| {
            if (m.len >= pre.len and eqi(m[0..pre.len], pre)) break :blk std.mem.trim(u8, m[pre.len..], " \t");
        }
        return null;
    };
    return try answer(a, rest);
}

/// Text answer for a calc request body (shared by the chat command and POST /calc).
pub fn answer(a: std.mem.Allocator, body: []const u8) ![]const u8 {
    var nb: [64]u8 = undefined;
    const sp = std.mem.indexOfAny(u8, body, " \t") orelse body.len;
    if (opFromName(body[0..sp])) |op| {
        const args = body[sp..];
        var xb: [max_series]f64 = undefined;
        var yb: [max_series]f64 = undefined;
        const semi = std.mem.indexOfAny(u8, args, ";|");
        const xs = parseSeries(if (semi) |i| args[0..i] else args, &xb) catch |e| return std.fmt.allocPrint(a, "calculator error: {s}", .{@errorName(e)});
        const ys = if (semi) |i| (parseSeries(args[i + 1 ..], &yb) catch |e| return std.fmt.allocPrint(a, "calculator error: {s}", .{@errorName(e)})) else xb[0..0];
        const v = runOp(op, xs, ys) catch |e| return std.fmt.allocPrint(a, "calculator error: {s}", .{@errorName(e)});
        if (isPct(op)) {
            var pb: [64]u8 = undefined;
            return std.fmt.allocPrint(a, "{s} = {s} ({s}%) [calculator, deterministic]", .{ @tagName(op), fmtNum(&nb, v), fmtNum(&pb, v * 100) });
        }
        return std.fmt.allocPrint(a, "{s} = {s} [calculator, deterministic]", .{ @tagName(op), fmtNum(&nb, v) });
    }
    const v = eval(body, &.{}) catch |e| return std.fmt.allocPrint(a, "calculator error: {s}", .{@errorName(e)});
    return std.fmt.allocPrint(a, "{s} = {s} [calculator, deterministic]", .{ body, fmtNum(&nb, v) });
}

/// Arithmetic spans inside a free-text message (e.g. "what is 37*41 + 2?"). Dates like 2026-12-03 or 12/03/2026,
/// lone numbers and version strings are skipped. At most `max` spans.
pub fn findExpressions(a: std.mem.Allocator, msg: []const u8, max: usize) ![]const []const u8 {
    var out: std.ArrayList([]const u8) = .empty;
    var i: usize = 0;
    while (i < msg.len and out.items.len < max) {
        if (!(std.ascii.isDigit(msg[i]) or msg[i] == '(' or msg[i] == '.')) {
            i += 1;
            continue;
        }
        var j = i;
        while (j < msg.len and isExprChar(msg[j])) j += 1;
        const span = std.mem.trim(u8, msg[i..j], " .");
        i = if (j > i) j else i + 1;
        if (span.len < 3 or !looksArithmetic(span)) continue;
        _ = eval(span, &.{}) catch continue;
        try out.append(a, span);
    }
    return out.items;
}

fn isExprChar(c: u8) bool {
    return std.ascii.isDigit(c) or switch (c) {
        ' ', '.', '+', '-', '*', '/', '^', '(', ')', '%' => true,
        else => false,
    };
}

fn looksArithmetic(s: []const u8) bool {
    var ops: usize = 0;
    var slashes: usize = 0;
    var dashes_tight: usize = 0;
    var digits_seen = false;
    for (s, 0..) |c, k| {
        if (std.ascii.isDigit(c)) digits_seen = true;
        switch (c) {
            '+', '*', '^' => ops += 1,
            '/' => slashes += 1,
            '-' => {
                const tight = k > 0 and k + 1 < s.len and std.ascii.isDigit(s[k - 1]) and std.ascii.isDigit(s[k + 1]);
                if (tight) dashes_tight += 1 else ops += 1;
            },
            else => {},
        }
    }
    if (!digits_seen) return false;
    if (ops == 0 and slashes == 0 and dashes_tight == 0) return false;
    if (ops == 0 and slashes == 0 and dashes_tight >= 1) return false; // 2026-12-03, 555-1234
    if (ops == 0 and slashes >= 2) return false; // 12/03/2026
    if (ops == 0 and dashes_tight > 0 and slashes > 0) return false;
    return true;
}

/// System-prompt hint: computed values for arithmetic found in the user's message, so the model quotes them.
pub fn hintInto(a: std.mem.Allocator, w: *std.Io.Writer, message: []const u8) !void {
    const spans = try findExpressions(a, message, 4);
    if (spans.len == 0) return;
    try w.writeAll("\nCalculator results (computed deterministically; quote these exact values, do not redo the math):\n");
    var nb: [64]u8 = undefined;
    for (spans) |s| {
        const v = eval(s, &.{}) catch continue;
        try w.print("- {s} = {s}\n", .{ s, fmtNum(&nb, v) });
    }
}

// ---------------------------------------------------------------- tests
const t = std.testing;

fn approx(want: f64, got: f64) !void {
    try t.expectApproxEqAbs(want, got, 1e-9);
}

test "calc precedence, associativity, unary, percent" {
    try approx(14, try eval("2 + 3 * 4", &.{}));
    try approx(20, try eval("(2 + 3) * 4", &.{}));
    try approx(-4, try eval("-2^2", &.{}));
    try approx(512, try eval("2^3^2", &.{}));
    try approx(0.25, try eval("2^-2", &.{}));
    try approx(7.5, try eval("50% * 15", &.{}));
    try approx(1519, try eval("37*41+2", &.{}));
    try approx(12, try eval("3 x 4", &.{}));
    try approx(360, try eval("15% of 2400", &.{}));
    try std.testing.expectError(error.Syntax, eval("15 off 2", &.{}));
    try approx(1.5e3, try eval("1.5e3", &.{}));
}

test "calc functions, constants, variables" {
    try approx(3, try eval("sqrt(9)", &.{}));
    try approx(1, try eval("ln(e)", &.{}));
    try approx(2, try eval("log10(100)", &.{}));
    try approx(5, try eval("max(1, 5, 3)", &.{}));
    try approx(-1, try eval("min(2, -1)", &.{}));
    try approx(3.14, try eval("round(pi, 2)", &.{}));
    try approx(7, try eval("abs(-7)", &.{}));
    try approx(110, try eval("entry * (1 + gain)", &.{ .{ .name = "entry", .value = 100 }, .{ .name = "gain", .value = 0.1 } }));
}

test "calc errors are values, never panics" {
    try t.expectError(error.DivByZero, eval("1/0", &.{}));
    try t.expectError(error.DivByZero, eval("5 / (2 - 2)", &.{}));
    try t.expectError(error.Domain, eval("sqrt(-1)", &.{}));
    try t.expectError(error.Domain, eval("ln(0)", &.{}));
    try t.expectError(error.Domain, eval("10^400", &.{}));
    try t.expectError(error.Empty, eval("   ", &.{}));
    try t.expectError(error.Syntax, eval("2 +", &.{}));
    try t.expectError(error.Syntax, eval("(1 + 2", &.{}));
    try t.expectError(error.Syntax, eval("1 2", &.{}));
    try t.expectError(error.UnknownName, eval("foo + 1", &.{}));
    try t.expectError(error.UnknownName, eval("system(1)", &.{}));
    try t.expectError(error.BadArgs, eval("round(1, 99)", &.{}));
}

test "calc rejects hostile input" {
    const hostile = [_][]const u8{
        "__import__('os').system('id')", "`rm -rf /`", "$(reboot)", "1; drop table x", "eval(1)",
        "exec(\"x\")", "\x00", "1 + \"2\"", "a.b.c", "[1,2]", "{}", "1 == 1", "x = 1", "1 && 2",
    };
    for (hostile) |h| {
        if (eval(h, &.{})) |_| return error.TestUnexpectedResult else |_| {}
    }
    var deep: [200]u8 = undefined;
    @memset(deep[0..100], '(');
    @memset(deep[100..200], ')');
    try t.expectError(error.TooDeep, eval(&deep, &.{}));
    var long: [600]u8 = undefined;
    @memset(&long, '1');
    try t.expectError(error.TooLong, eval(&long, &.{}));
}

test "series: returns, drawdown, volatility, correlation (hand-computed)" {
    try approx(0.1, try simpleReturn(100, 110));
    try approx(@log(1.1), try logReturn(100, 110));
    try approx(0.3, try cumulativeReturn(&.{ 100, 90, 130 }));
    // peak 120 -> trough 90 = 25%, later 130 is a new peak (no larger fall)
    try approx(0.25, try maxDrawdown(&.{ 100, 120, 90, 130 }));
    try approx(0, try maxDrawdown(&.{ 1, 2, 3 }));
    try approx(0.1, try drawdownFrom(1000, 900));
    try approx(0, try drawdownFrom(1000, 1100));
    try approx(2, try mean(&.{ 1, 2, 3 }));
    try approx(1, try stdev(&.{ 1, 2, 3 }));
    // returns +10%, -10% -> mean 0, sample sd = sqrt((0.01+0.01)/1)
    try approx(@sqrt(0.02), try volatility(&.{ 100, 110, 99 }));
    try approx(1, try correlation(&.{ 1, 2, 3 }, &.{ 2, 4, 6 }));
    try approx(-1, try correlation(&.{ 1, 2, 3 }, &.{ 3, 2, 1 }));
    // x=1..4, y=1,3,2,4: sxy 4, sxx 5, syy 5 -> 0.8
    try approx(0.8, try correlation(&.{ 1, 2, 3, 4 }, &.{ 1, 3, 2, 4 }));
    try t.expectError(error.Domain, correlation(&.{ 1, 1, 1 }, &.{ 1, 2, 3 }));
    try t.expectError(error.BadArgs, correlation(&.{ 1, 2 }, &.{1}));
    try t.expectError(error.DivByZero, simpleReturn(0, 1));
}

test "calc chat command and answers" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    try t.expect((try command(a, "hello there")) == null);
    try t.expectEqualStrings("37*41+2 = 1519 [calculator, deterministic]", (try command(a, "/calc 37*41+2")).?);
    try t.expectEqualStrings("drawdown = 0.25 (25%) [calculator, deterministic]", (try command(a, "calc: drawdown 100, 120, 90, 130")).?);
    try t.expectEqualStrings("corr = 0.8 [calculator, deterministic]", (try command(a, "/calc corr 1 2 3 4 ; 1 3 2 4")).?);
    try t.expectEqualStrings("calculator error: DivByZero", (try command(a, "/calc 1/0")).?);
}

test "findExpressions picks arithmetic, skips dates and plain numbers" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    const r = try findExpressions(a, "what is 37*41 + 2? and (1000 - 870) / 1000 please", 4);
    try t.expectEqual(@as(usize, 2), r.len);
    try t.expectEqualStrings("37*41 + 2", r[0]);
    try t.expectEqualStrings("(1000 - 870) / 1000", r[1]);
    try t.expectEqual(@as(usize, 0), (try findExpressions(a, "on 2026-12-03 or 12/03/2026 call 555-1234, zig 0.16", 4)).len);
    try t.expectEqual(@as(usize, 0), (try findExpressions(a, "I have 3 cats", 4)).len);
    var aw: std.Io.Writer.Allocating = .init(a);
    try hintInto(a, &aw.writer, "how much is 12 * 12");
    try t.expect(std.mem.indexOf(u8, aw.written(), "12 * 12 = 144") != null);
}
