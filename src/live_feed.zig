//! Keyless public Feed for the DGB paper desk.
//! Crypto.com preferred (DGB_USD + *_USDT), data-api.binance.vision fallback.
//! Closed bars only (t + 1h <= now). PAPER ONLY — no keys, no orders.
const std = @import("std");
const dgb = @import("arcis_dgb");

const hour_ms = dgb.engine.hour_ms;
const day_ms = dgb.engine.day_ms;

pub const LiveFeed = struct {
    gpa: std.mem.Allocator,
    io: std.Io,
    hourly: []dgb.Bar = &.{},
    daily_dgb: []dgb.engine.DailyClose = &.{},
    daily_maj: [3][]dgb.engine.DailyClose = .{ &.{}, &.{}, &.{} },
    spot: [3]f64 = .{ 0, 0, 0 },
    /// BTC/LTC/SOL close aligned with `hourly` (kept so the on-disk cache is complete).
    spot_close: [][3]f64 = &.{},
    source: []const u8 = "none",
    /// True when the last successful fetch came from the local cache (online refresh failed).
    stale: bool = false,
    cache_path: []const u8 = "cache/latest.json",
    window: usize = 99,

    pub fn init(gpa: std.mem.Allocator, io: std.Io) LiveFeed {
        return .{ .gpa = gpa, .io = io };
    }

    pub fn deinit(self: *LiveFeed) void {
        self.gpa.free(self.hourly);
        self.gpa.free(self.spot_close);
        self.gpa.free(self.daily_dgb);
        for (self.daily_maj) |d| self.gpa.free(d);
        self.* = undefined;
    }

    pub fn feed(self: *LiveFeed) dgb.Feed {
        return .{ .ptr = self, .vtable = &.{ .fetch = fetchImpl } };
    }

    fn fetchImpl(ptr: *anyopaque, now_ms: i64) dgb.iface.FeedError!dgb.iface.Snapshot {
        const self: *LiveFeed = @ptrCast(@alignCast(ptr));
        self.fetchInto(now_ms) catch return error.FeedDown;
        if (self.hourly.len == 0) return error.NoData;
        return .{
            .source = self.source,
            .hourly = self.hourly,
            .daily = .{ .dgb = self.daily_dgb, .maj = self.daily_maj },
            .spot = self.spot,
        };
    }

    fn clear(self: *LiveFeed) void {
        self.gpa.free(self.hourly);
        self.gpa.free(self.spot_close);
        self.gpa.free(self.daily_dgb);
        for (self.daily_maj) |d| self.gpa.free(d);
        self.hourly = &.{};
        self.spot_close = &.{};
        self.daily_dgb = &.{};
        self.daily_maj = .{ &.{}, &.{}, &.{} };
        self.spot = .{ 0, 0, 0 };
    }

    /// Read cache first, then try an online refresh. On outage, serve the cache
    /// with source="cache" and stale=true. Never makes the desk offline-only.
    /// Override the path via `cache_path` (dgb-routine sets it from ARCIS_FEED_CACHE).
    fn fetchInto(self: *LiveFeed, now_ms: i64) !void {
        const cached = self.loadCache(now_ms);

        var client: std.http.Client = .{ .allocator = self.gpa, .io = self.io };
        defer client.deinit();

        const online: ?[]const u8 = blk: {
            if (self.fetchCrypto(&client, now_ms)) |_| break :blk "cryptocom" else |_| {}
            if (self.fetchBinance(&client, now_ms)) |_| break :blk "binance" else |_| {}
            break :blk null;
        };
        if (online) |src| {
            self.source = src;
            self.stale = false;
            self.writeCache(now_ms) catch {};
            if (cached) |c| {
                var tmp = c;
                tmp.deinit(self.gpa);
            }
            return;
        }
        if (cached) |c| {
            self.installCache(c);
            self.source = "cache";
            self.stale = true;
            return;
        }
        return error.FeedDown;
    }

    const Cached = struct {
        hourly: []dgb.Bar,
        spot_close: [][3]f64,
        daily_dgb: []dgb.engine.DailyClose,
        daily_maj: [3][]dgb.engine.DailyClose,
        spot: [3]f64,
        fn deinit(self: *const Cached, gpa: std.mem.Allocator) void {
            gpa.free(self.hourly);
            gpa.free(self.spot_close);
            gpa.free(self.daily_dgb);
            for (self.daily_maj) |d| gpa.free(d);
        }
    };

    fn installCache(self: *LiveFeed, c: Cached) void {
        self.clear();
        self.hourly = c.hourly;
        self.spot_close = c.spot_close;
        self.daily_dgb = c.daily_dgb;
        self.daily_maj = c.daily_maj;
        self.spot = c.spot;
    }

    fn loadCache(self: *LiveFeed, now_ms: i64) ?Cached {
        const path = self.cache_path;
        const bytes = readFileAuto(self.io, self.gpa, path) catch return null;
        defer self.gpa.free(bytes);
        var set = parseCache(self.gpa, bytes) catch return null;
        // keep only bars already closed by now_ms, last `window` hours
        var k: usize = set.hourly.len;
        while (k > 0 and set.hourly[k - 1].t + hour_ms > now_ms) k -= 1;
        if (k == 0) {
            set.deinit(self.gpa);
            return null;
        }
        const lo = if (k > self.window) k - self.window else 0;
        const hourly = self.gpa.alloc(dgb.Bar, k - lo) catch {
            set.deinit(self.gpa);
            return null;
        };
        const spots = self.gpa.alloc([3]f64, k - lo) catch {
            self.gpa.free(hourly);
            set.deinit(self.gpa);
            return null;
        };
        @memcpy(hourly, set.hourly[lo..k]);
        @memcpy(spots, set.spot_close[lo..k]);
        // daily: completed days only
        const dgb_d = trimDaily(self.gpa, set.daily_dgb, now_ms) catch {
            self.gpa.free(hourly);
            self.gpa.free(spots);
            set.deinit(self.gpa);
            return null;
        };
        var maj: [3][]dgb.engine.DailyClose = .{ &.{}, &.{}, &.{} };
        var mi: usize = 0;
        while (mi < 3) : (mi += 1) {
            maj[mi] = trimDaily(self.gpa, set.daily_maj[mi], now_ms) catch {
                self.gpa.free(hourly);
                self.gpa.free(spots);
                self.gpa.free(dgb_d);
                for (maj[0..mi]) |d| self.gpa.free(d);
                set.deinit(self.gpa);
                return null;
            };
        }
        const spot = spots[spots.len - 1];
        set.deinit(self.gpa);
        return .{
            .hourly = hourly,
            .spot_close = spots,
            .daily_dgb = dgb_d,
            .daily_maj = maj,
            .spot = spot,
        };
    }

    fn writeCache(self: *LiveFeed, now_ms: i64) !void {
        if (self.hourly.len == 0 or self.spot_close.len != self.hourly.len) return;
        const path = self.cache_path;
        const bytes = try stringifyCache(self.gpa, self.source, now_ms, self.hourly, self.spot_close, self.daily_dgb, self.daily_maj, self.spot);
        defer self.gpa.free(bytes);
        try writeFileAuto(self.io, path, bytes);
    }

    fn fetchCrypto(self: *LiveFeed, client: *std.http.Client, now_ms: i64) !void {
        self.clear();
        const dgb_raw = try get(self.gpa, client, "https://api.crypto.com/exchange/v1/public/get-candlestick?instrument_name=DGB_USD&timeframe=1h&count=120");
        defer self.gpa.free(dgb_raw);
        const btc_raw = try get(self.gpa, client, "https://api.crypto.com/exchange/v1/public/get-candlestick?instrument_name=BTC_USDT&timeframe=1h&count=120");
        defer self.gpa.free(btc_raw);
        const ltc_raw = try get(self.gpa, client, "https://api.crypto.com/exchange/v1/public/get-candlestick?instrument_name=LTC_USDT&timeframe=1h&count=120");
        defer self.gpa.free(ltc_raw);
        const sol_raw = try get(self.gpa, client, "https://api.crypto.com/exchange/v1/public/get-candlestick?instrument_name=SOL_USDT&timeframe=1h&count=120");
        defer self.gpa.free(sol_raw);

        const dgb_bars = try parseCrypto(self.gpa, dgb_raw, now_ms);
        defer self.gpa.free(dgb_bars);
        const btc_bars = try parseCrypto(self.gpa, btc_raw, now_ms);
        defer self.gpa.free(btc_bars);
        const ltc_bars = try parseCrypto(self.gpa, ltc_raw, now_ms);
        defer self.gpa.free(ltc_bars);
        const sol_bars = try parseCrypto(self.gpa, sol_raw, now_ms);
        defer self.gpa.free(sol_bars);

        try self.alignAndStore(dgb_bars, btc_bars, ltc_bars, sol_bars);
    }

    fn fetchBinance(self: *LiveFeed, client: *std.http.Client, now_ms: i64) !void {
        self.clear();
        const base = "https://data-api.binance.vision/api/v3/klines?interval=1h&limit=120&symbol=";
        const dgb_raw = try get(self.gpa, client, base ++ "DGBUSDT");
        defer self.gpa.free(dgb_raw);
        const btc_raw = try get(self.gpa, client, base ++ "BTCUSDT");
        defer self.gpa.free(btc_raw);
        const ltc_raw = try get(self.gpa, client, base ++ "LTCUSDT");
        defer self.gpa.free(ltc_raw);
        const sol_raw = try get(self.gpa, client, base ++ "SOLUSDT");
        defer self.gpa.free(sol_raw);

        const dgb_bars = try parseBinance(self.gpa, dgb_raw, now_ms);
        defer self.gpa.free(dgb_bars);
        const btc_bars = try parseBinance(self.gpa, btc_raw, now_ms);
        defer self.gpa.free(btc_bars);
        const ltc_bars = try parseBinance(self.gpa, ltc_raw, now_ms);
        defer self.gpa.free(ltc_bars);
        const sol_bars = try parseBinance(self.gpa, sol_raw, now_ms);
        defer self.gpa.free(sol_bars);

        try self.alignAndStore(dgb_bars, btc_bars, ltc_bars, sol_bars);
    }

    fn alignAndStore(self: *LiveFeed, dgb_b: []const dgb.Bar, btc_b: []const dgb.Bar, ltc_b: []const dgb.Bar, sol_b: []const dgb.Bar) !void {
        // align on common timestamps (oldest first, already sorted)
        var n: usize = 0;
        var tmp: [120]dgb.Bar = undefined;
        var spots: [120][3]f64 = undefined;
        var i: usize = 0;
        var j: usize = 0;
        var k: usize = 0;
        var m: usize = 0;
        while (i < dgb_b.len and j < btc_b.len and k < ltc_b.len and m < sol_b.len) {
            const t = dgb_b[i].t;
            if (btc_b[j].t < t) { j += 1; continue; }
            if (ltc_b[k].t < t) { k += 1; continue; }
            if (sol_b[m].t < t) { m += 1; continue; }
            if (btc_b[j].t == t and ltc_b[k].t == t and sol_b[m].t == t) {
                if (n < tmp.len) {
                    tmp[n] = dgb_b[i];
                    spots[n] = .{ btc_b[j].c, ltc_b[k].c, sol_b[m].c };
                    n += 1;
                }
                i += 1; j += 1; k += 1; m += 1;
            } else {
                i += 1;
            }
        }
        if (n == 0) return error.NoData;
        // keep last window
        const start = if (n > self.window) n - self.window else 0;
        const hourly = try self.gpa.alloc(dgb.Bar, n - start);
        @memcpy(hourly, tmp[start..n]);
        const sc = try self.gpa.alloc([3]f64, n - start);
        @memcpy(sc, spots[start..n]);
        self.hourly = hourly;
        self.spot_close = sc;
        self.spot = spots[n - 1];

        // derive daily closes (last hourly close of each UTC day)
        self.daily_dgb = try dailyFrom(self.gpa, hourly, null);
        var maj_h: [3][]dgb.Bar = undefined;
        // rebuild maj bars just for daily (same timestamps)
        var btc_h = try self.gpa.alloc(dgb.Bar, hourly.len);
        var ltc_h = try self.gpa.alloc(dgb.Bar, hourly.len);
        var sol_h = try self.gpa.alloc(dgb.Bar, hourly.len);
        for (hourly, 0..) |b, idx| {
            const s = spots[start + idx];
            btc_h[idx] = .{ .t = b.t, .o = s[0], .h = s[0], .l = s[0], .c = s[0] };
            ltc_h[idx] = .{ .t = b.t, .o = s[1], .h = s[1], .l = s[1], .c = s[1] };
            sol_h[idx] = .{ .t = b.t, .o = s[2], .h = s[2], .l = s[2], .c = s[2] };
        }
        maj_h = .{ btc_h, ltc_h, sol_h };
        defer self.gpa.free(btc_h);
        defer self.gpa.free(ltc_h);
        defer self.gpa.free(sol_h);
        for (0..3) |c| self.daily_maj[c] = try dailyFrom(self.gpa, maj_h[c], null);
    }
};

fn dailyFrom(gpa: std.mem.Allocator, bars: []const dgb.Bar, _: ?void) ![]dgb.engine.DailyClose {
    if (bars.len == 0) return &.{};
    var list: std.ArrayList(dgb.engine.DailyClose) = .empty;
    errdefer list.deinit(gpa);
    var cur_day: i64 = bars[0].t - @mod(bars[0].t, day_ms);
    var last_c = bars[0].c;
    for (bars) |b| {
        const day = b.t - @mod(b.t, day_ms);
        if (day != cur_day) {
            try list.append(gpa, .{ .t = cur_day, .c = last_c });
            cur_day = day;
        }
        last_c = b.c;
    }
    try list.append(gpa, .{ .t = cur_day, .c = last_c });
    return list.toOwnedSlice(gpa);
}

fn get(gpa: std.mem.Allocator, client: *std.http.Client, url: []const u8) ![]u8 {
    var aw: std.Io.Writer.Allocating = .init(gpa);
    errdefer aw.deinit();
    const res = try client.fetch(.{
        .location = .{ .url = url },
        .response_writer = &aw.writer,
    });
    if (res.status != .ok) return error.HttpError;
    return aw.toOwnedSlice();
}

fn parseBinance(gpa: std.mem.Allocator, raw: []const u8, now_ms: i64) ![]dgb.Bar {
    const parsed = try std.json.parseFromSlice(std.json.Value, gpa, raw, .{});
    defer parsed.deinit();
    const arr = parsed.value.array;
    var list: std.ArrayList(dgb.Bar) = .empty;
    errdefer list.deinit(gpa);
    for (arr.items) |item| {
        const a = item.array;
        if (a.items.len < 5) continue;
        const t = try numI(a.items[0]);
        if (t + hour_ms > now_ms) continue; // not yet closed
        try list.append(gpa, .{
            .t = t,
            .o = try numF(a.items[1]),
            .h = try numF(a.items[2]),
            .l = try numF(a.items[3]),
            .c = try numF(a.items[4]),
        });
    }
    return list.toOwnedSlice(gpa);
}

fn parseCrypto(gpa: std.mem.Allocator, raw: []const u8, now_ms: i64) ![]dgb.Bar {
    const parsed = try std.json.parseFromSlice(std.json.Value, gpa, raw, .{});
    defer parsed.deinit();
    const data = parsed.value.object.get("result").?.object.get("data").?.array;
    var list: std.ArrayList(dgb.Bar) = .empty;
    errdefer list.deinit(gpa);
    for (data.items) |item| {
        const o = item.object;
        const t = try numI(o.get("t").?);
        if (t + hour_ms > now_ms) continue;
        try list.append(gpa, .{
            .t = t,
            .o = try numF(o.get("o").?),
            .h = try numF(o.get("h").?),
            .l = try numF(o.get("l").?),
            .c = try numF(o.get("c").?),
        });
    }
    // Order is not trusted (Crypto.com has returned both newest-first and oldest-first); always sort by time.
    sortBars(list.items);
    return list.toOwnedSlice(gpa);
}

/// Oldest first. Stable enough for duplicate timestamps (both copies kept).
fn sortBars(bars: []dgb.Bar) void {
    const less = struct {
        fn lt(_: void, a: dgb.Bar, b: dgb.Bar) bool {
            return a.t < b.t;
        }
    }.lt;
    std.mem.sort(dgb.Bar, bars, {}, less);
}

/// Keep hourly bars and their aligned major-coin closes in the same (oldest-first) order.
fn sortHourlyWithSpots(hourly: []dgb.Bar, spots: [][3]f64) void {
    var i: usize = 1;
    while (i < hourly.len) : (i += 1) {
        const hb = hourly[i];
        const sb = spots[i];
        var j = i;
        while (j > 0 and hourly[j - 1].t > hb.t) {
            hourly[j] = hourly[j - 1];
            spots[j] = spots[j - 1];
            j -= 1;
        }
        hourly[j] = hb;
        spots[j] = sb;
    }
}

fn numF(v: std.json.Value) !f64 {
    return switch (v) {
        .float => |f| f,
        .integer => |i| @floatFromInt(i),
        .number_string => |s| std.fmt.parseFloat(f64, s),
        .string => |s| std.fmt.parseFloat(f64, s),
        else => error.BadNumber,
    };
}
fn numI(v: std.json.Value) !i64 {
    return switch (v) {
        .integer => |i| i,
        .float => |f| @intFromFloat(f),
        .number_string => |s| std.fmt.parseInt(i64, s, 10),
        .string => |s| std.fmt.parseInt(i64, s, 10),
        else => error.BadNumber,
    };
}


fn trimDaily(gpa: std.mem.Allocator, xs: []const dgb.engine.DailyClose, now_ms: i64) ![]dgb.engine.DailyClose {
    var k: usize = xs.len;
    while (k > 0 and xs[k - 1].t + day_ms > now_ms) k -= 1;
    const out = try gpa.alloc(dgb.engine.DailyClose, k);
    if (k > 0) @memcpy(out, xs[0..k]);
    return out;
}

const RawCache = struct {
    source: []const u8 = "cache",
    saved_at: i64 = 0,
    hourly: []const [8]f64,
    daily: struct { DGB: []const [2]f64, BTC: []const [2]f64, LTC: []const [2]f64, SOL: []const [2]f64 },
    spot: [3]f64 = .{ 0, 0, 0 },
};

const ParsedCache = struct {
    hourly: []dgb.Bar,
    spot_close: [][3]f64,
    daily_dgb: []dgb.engine.DailyClose,
    daily_maj: [3][]dgb.engine.DailyClose,
    spot: [3]f64,
    fn deinit(self: *ParsedCache, gpa: std.mem.Allocator) void {
        gpa.free(self.hourly);
        gpa.free(self.spot_close);
        gpa.free(self.daily_dgb);
        for (self.daily_maj) |d| gpa.free(d);
    }
};

fn toDaily(gpa: std.mem.Allocator, raw: []const [2]f64) ![]dgb.engine.DailyClose {
    const out = try gpa.alloc(dgb.engine.DailyClose, raw.len);
    for (raw, 0..) |r, i| out[i] = .{ .t = @intFromFloat(r[0]), .c = r[1] };
    return out;
}

fn parseCache(gpa: std.mem.Allocator, bytes: []const u8) !ParsedCache {
    const parsed = try std.json.parseFromSlice(RawCache, gpa, bytes, .{ .ignore_unknown_fields = true });
    defer parsed.deinit();
    const r = parsed.value;
    if (r.hourly.len == 0) return error.NoData;
    const hourly = try gpa.alloc(dgb.Bar, r.hourly.len);
    errdefer gpa.free(hourly);
    const spot = try gpa.alloc([3]f64, r.hourly.len);
    errdefer gpa.free(spot);
    for (r.hourly, 0..) |x, i| {
        hourly[i] = .{ .t = @intFromFloat(x[0]), .o = x[1], .h = x[2], .l = x[3], .c = x[4] };
        spot[i] = .{ x[5], x[6], x[7] };
    }
    // Either cache writer may have left bars newest-first; normalize so the last bar is the latest close.
    sortHourlyWithSpots(hourly, spot);
    const last = if (r.spot[0] != 0 or r.spot[1] != 0 or r.spot[2] != 0) r.spot else spot[spot.len - 1];
    return .{
        .hourly = hourly,
        .spot_close = spot,
        .daily_dgb = try toDaily(gpa, r.daily.DGB),
        .daily_maj = .{ try toDaily(gpa, r.daily.BTC), try toDaily(gpa, r.daily.LTC), try toDaily(gpa, r.daily.SOL) },
        .spot = last,
    };
}

fn stringifyCache(
    gpa: std.mem.Allocator,
    source: []const u8,
    saved_at: i64,
    hourly: []const dgb.Bar,
    spots: []const [3]f64,
    daily_dgb: []const dgb.engine.DailyClose,
    daily_maj: [3][]const dgb.engine.DailyClose,
    last_spot: [3]f64,
) ![]u8 {
    const rows = try gpa.alloc([8]f64, hourly.len);
    defer gpa.free(rows);
    for (hourly, 0..) |b, i| {
        const s = spots[i];
        rows[i] = .{ @floatFromInt(b.t), b.o, b.h, b.l, b.c, s[0], s[1], s[2] };
    }
    const d_dgb = try gpa.alloc([2]f64, daily_dgb.len);
    defer gpa.free(d_dgb);
    for (daily_dgb, 0..) |d, i| d_dgb[i] = .{ @floatFromInt(d.t), d.c };
    var d_maj: [3][][2]f64 = undefined;
    var mi: usize = 0;
    while (mi < 3) : (mi += 1) {
        const src = daily_maj[mi];
        const out = try gpa.alloc([2]f64, src.len);
        for (src, 0..) |d, i| out[i] = .{ @floatFromInt(d.t), d.c };
        d_maj[mi] = out;
    }
    defer {
        for (d_maj) |d| gpa.free(d);
    }
    const payload = .{
        .source = source,
        .saved_at = saved_at,
        .hourly = rows,
        .daily = .{ .DGB = d_dgb, .BTC = d_maj[0], .LTC = d_maj[1], .SOL = d_maj[2] },
        .spot = last_spot,
    };
    return std.json.Stringify.valueAlloc(gpa, payload, .{});
}

fn writeFileAuto(io: std.Io, path: []const u8, data: []const u8) !void {
    if (std.fs.path.isAbsolute(path)) {
        const dir_path = std.fs.path.dirname(path) orelse return error.BadPath;
        const name = std.fs.path.basename(path);
        var dir = try std.Io.Dir.openDirAbsolute(io, dir_path, .{});
        defer dir.close(io);
        try dir.writeFile(io, .{ .sub_path = name, .data = data });
    } else {
        if (std.fs.path.dirname(path)) |d| {
            if (d.len > 0) std.Io.Dir.cwd().createDirPath(io, d) catch {};
        }
        try std.Io.Dir.cwd().writeFile(io, .{ .sub_path = path, .data = data });
    }
}

fn readFileAuto(io: std.Io, gpa: std.mem.Allocator, path: []const u8) ![]u8 {
    if (std.fs.path.isAbsolute(path)) {
        const dir_path = std.fs.path.dirname(path) orelse return error.BadPath;
        const name = std.fs.path.basename(path);
        var dir = try std.Io.Dir.openDirAbsolute(io, dir_path, .{});
        defer dir.close(io);
        return dir.readFileAlloc(io, name, gpa, .limited(32 << 20));
    }
    return std.Io.Dir.cwd().readFileAlloc(io, path, gpa, .limited(32 << 20));
}

test "cache json roundtrip" {
    const gpa = std.testing.allocator;
    const raw =
        \\{"source":"cryptocom","saved_at":1,"hourly":[[1000,1,2,0.5,1.5,10,3,4],[4600000,1.5,2,1,1.8,11,3.1,4.1]],"daily":{"DGB":[[0,1.5]],"BTC":[[0,10]],"LTC":[[0,3]],"SOL":[[0,4]]},"spot":[11,3.1,4.1]}
    ;
    var set = try parseCache(gpa, raw);
    defer set.deinit(gpa);
    try std.testing.expectEqual(@as(usize, 2), set.hourly.len);
    try std.testing.expectEqual(@as(f64, 1.5), set.hourly[0].c);
    try std.testing.expectEqual(@as(f64, 10), set.spot_close[0][0]);
    const bytes = try stringifyCache(gpa, "cryptocom", 1, set.hourly, set.spot_close, set.daily_dgb, set.daily_maj, set.spot);
    defer gpa.free(bytes);
    var set2 = try parseCache(gpa, bytes);
    defer set2.deinit(gpa);
    try std.testing.expectEqual(set.hourly[1].c, set2.hourly[1].c);
    try std.testing.expectEqual(set.spot_close[1][2], set2.spot_close[1][2]);
    try std.testing.expectEqual(set.daily_dgb[0].c, set2.daily_dgb[0].c);
}

fn expectTimes(bars: []const dgb.Bar, want: []const i64) !void {
    try std.testing.expectEqual(want.len, bars.len);
    for (bars, want) |b, t| try std.testing.expectEqual(t, b.t);
}

test "parseCrypto sorts oldest-first, newest-first, and mixed or duplicate timestamps" {
    const gpa = std.testing.allocator;
    const now: i64 = 20_000_000;
    const open_t: i64 = now; // t + hour_ms > now, must be dropped

    // oldest-first input
    const oldest = "{\"result\":{\"data\":[{\"t\":1000,\"o\":\"1\",\"h\":\"1\",\"l\":\"1\",\"c\":\"1.0\"},{\"t\":4600000,\"o\":\"2\",\"h\":\"2\",\"l\":\"2\",\"c\":\"2.0\"}]}}";
    const a = try parseCrypto(gpa, oldest, now);
    defer gpa.free(a);
    try expectTimes(a, &.{ 1000, 4600000 });
    try std.testing.expectEqual(@as(f64, 1.0), a[0].c);
    try std.testing.expectEqual(@as(f64, 2.0), a[1].c);

    // newest-first input (the historical Crypto.com order)
    const newest = "{\"result\":{\"data\":[{\"t\":4600000,\"o\":\"2\",\"h\":\"2\",\"l\":\"2\",\"c\":\"2.0\"},{\"t\":1000,\"o\":\"1\",\"h\":\"1\",\"l\":\"1\",\"c\":\"1.0\"}]}}";
    const b = try parseCrypto(gpa, newest, now);
    defer gpa.free(b);
    try expectTimes(b, &.{ 1000, 4600000 });
    try std.testing.expectEqual(@as(f64, 1.0), b[0].c);

    // mixed order, a duplicate timestamp, and an unclosed bar
    var mixed_buf: [512]u8 = undefined;
    const mixed = try std.fmt.bufPrint(&mixed_buf,
        "{{\"result\":{{\"data\":[{{\"t\":4600000,\"o\":\"3\",\"h\":\"3\",\"l\":\"3\",\"c\":\"3.0\"}},{{\"t\":1000,\"o\":\"1\",\"h\":\"1\",\"l\":\"1\",\"c\":\"1.0\"}},{{\"t\":1000,\"o\":\"1.1\",\"h\":\"1.1\",\"l\":\"1.1\",\"c\":\"1.1\"}},{{\"t\":2800000,\"o\":\"2\",\"h\":\"2\",\"l\":\"2\",\"c\":\"2.0\"}},{{\"t\":{d},\"o\":\"9\",\"h\":\"9\",\"l\":\"9\",\"c\":\"9.0\"}}]}}}}",
        .{open_t},
    );
    const c = try parseCrypto(gpa, mixed, now);
    defer gpa.free(c);
    try std.testing.expectEqual(@as(usize, 4), c.len);
    try std.testing.expectEqual(@as(i64, 1000), c[0].t);
    try std.testing.expectEqual(@as(i64, 1000), c[1].t);
    try std.testing.expectEqual(@as(i64, 2800000), c[2].t);
    try std.testing.expectEqual(@as(i64, 4600000), c[3].t);
    // both copies of t=1000 kept
    const closes = [_]f64{ c[0].c, c[1].c };
    try std.testing.expect((closes[0] == 1.0 and closes[1] == 1.1) or (closes[0] == 1.1 and closes[1] == 1.0));
    for (c) |bar| try std.testing.expect(bar.t != open_t);
}

test "parseCache reorders a newest-first file and keeps spots aligned with bars" {
    const gpa = std.testing.allocator;
    // newest bar first: t=4600000 close 1.8 btc=11; older bar t=1000 close 1.5 btc=10
    const raw = "{\"source\":\"cryptocom\",\"saved_at\":1,\"hourly\":[[4600000,1.5,2,1,1.8,11,3.1,4.1],[1000,1,2,0.5,1.5,10,3,4]],\"daily\":{\"DGB\":[[0,1.5]],\"BTC\":[[0,10]],\"LTC\":[[0,3]],\"SOL\":[[0,4]]},\"spot\":[11,3.1,4.1]}";
    var set = try parseCache(gpa, raw);
    defer set.deinit(gpa);
    try std.testing.expectEqual(@as(i64, 1000), set.hourly[0].t);
    try std.testing.expectEqual(@as(i64, 4600000), set.hourly[1].t);
    try std.testing.expectEqual(@as(f64, 1.5), set.hourly[0].c);
    try std.testing.expectEqual(@as(f64, 1.8), set.hourly[1].c);
    try std.testing.expectEqual(@as(f64, 10), set.spot_close[0][0]);
    try std.testing.expectEqual(@as(f64, 11), set.spot_close[1][0]);
    // last bar is the latest close
    try std.testing.expectEqual(@as(f64, 1.8), set.hourly[set.hourly.len - 1].c);
}
