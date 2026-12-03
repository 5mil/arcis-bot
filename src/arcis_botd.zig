//! arcis-botd: Arcis Bot daemon (ROADMAP ITEM-5, C4 + U5 + U6).
//!
//! Local-first, loopback-only. All AI goes to the Arcis engine's
//! OpenAI-compatible surface (default http://127.0.0.1:8080/v1). No cloud AI,
//! no API keys, no wallets, no orders. The paper DGB desk runs separately
//! (arcis-dgb.timer); this daemon only *reads* its latest observation.
//!
//! Hearth (default /var/lib/arcis, override ARCIS_HEARTH):
//!   memory.json          [{id,t,text}]                  long-term facts
//!   routines.json        [{id,name,prompt,every_s,write,enabled}]
//!   routine_state.json   [{id,last}]                    last run (ms)
//!   inbox/<t>-<id>.json  routine results / confirm requests
//!   confirm/<token>.json pending write actions (5-minute, one-time)
//!   sessions/<sid>.json  chat history
//!   dgb/zig-out/hearth/  paper desk hearth (written by dgb-routine)
//!
//! Routes (127.0.0.1 only):
//!   GET  /health                 GET  /desk
//!   POST /chat {session,message} GET  /inbox
//!   GET  /memory  POST /memory {text}  DELETE /memory/<id>
//!   GET  /routines POST /routines {id,name,prompt,every_s,write}
//!   POST /routines/<id>/run      POST /confirm/<token>
//!   GET  /sessions/<sid>         POST /chat {...,memory:false} skips hearth facts
//!
//! A routine prompt may contain `{desk}`; it is replaced with the latest paper
//! desk observation (read-only) before the prompt goes to the engine.
const std = @import("std");
const Io = std.Io;
const Allocator = std.mem.Allocator;

pub const Fact = struct { id: []const u8, t: i64, text: []const u8 };
pub const Routine = struct {
    id: []const u8,
    name: []const u8 = "",
    prompt: []const u8,
    every_s: i64 = 86400,
    write: bool = false,
    enabled: bool = true,
};
pub const RState = struct { id: []const u8, last: i64 };
pub const Msg = struct { role: []const u8, content: []const u8 };
pub const Pending = struct { token: []const u8, routine: []const u8, t: i64, expires: i64, text: []const u8 };

pub const confirm_ttl_ms: i64 = 5 * 60 * 1000;
const max_file: usize = 16 << 20;

pub const Config = struct {
    hearth: []const u8 = "/var/lib/arcis",
    engine: []const u8 = "http://127.0.0.1:8080",
    /// Optional second /v1 base (e.g. the VPS engine through an SSH tunnel). Used only when the primary fails.
    engine_fallback: []const u8 = "",
    model: []const u8 = "qwen3-4b-instruct",
    port: u16 = 8130,
    tick_s: i64 = 30,
};

pub const Bot = struct {
    gpa: Allocator,
    io: Io,
    cfg: Config,
    dir: Io.Dir,
    mu: Io.Mutex = .init,

    fn nowMs(self: *Bot) i64 {
        return Io.Clock.real.now(self.io).toMilliseconds();
    }

    pub fn readFile(self: *Bot, a: Allocator, path: []const u8) !?[]u8 {
        return self.dir.readFileAlloc(self.io, path, a, .limited(max_file)) catch |e| switch (e) {
            error.FileNotFound => null,
            else => e,
        };
    }

    /// Write via temp file + rename so a crash never leaves a torn hearth file.
    pub fn writeFile(self: *Bot, a: Allocator, path: []const u8, data: []const u8) !void {
        const tmp = try std.fmt.allocPrint(a, "{s}.tmp", .{path});
        try self.dir.writeFile(self.io, .{ .sub_path = tmp, .data = data });
        try self.dir.rename(tmp, self.dir, path, self.io);
    }

    pub fn loadSlice(self: *Bot, comptime T: type, a: Allocator, path: []const u8) ![]T {
        const raw = (try self.readFile(a, path)) orelse return &.{};
        if (std.mem.trim(u8, raw, " \r\n\t").len == 0) return &.{};
        return std.json.parseFromSliceLeaky([]T, a, raw, .{ .ignore_unknown_fields = true, .allocate = .alloc_always });
    }

    /// loadSlice, but a missing/corrupt file reads as empty (logged).
    pub fn loadOr(self: *Bot, comptime T: type, a: Allocator, path: []const u8) []T {
        return self.loadSlice(T, a, path) catch |e| {
            std.log.warn("hearth read {s}: {s}", .{ path, @errorName(e) });
            return &.{};
        };
    }

    pub fn saveJson(self: *Bot, a: Allocator, path: []const u8, v: anytype) !void {
        const s = try std.json.Stringify.valueAlloc(a, v, .{ .whitespace = .indent_1 });
        try self.writeFile(a, path, s);
    }

    fn newId(self: *Bot, a: Allocator, prefix: []const u8) ![]const u8 {
        var b: [6]u8 = undefined;
        self.io.random(&b);
        return std.fmt.allocPrint(a, "{s}{d}-{x}", .{ prefix, self.nowMs(), b });
    }

    // ---------------- memory ----------------
    pub fn memAdd(self: *Bot, a: Allocator, text: []const u8) !Fact {
        var facts: std.ArrayList(Fact) = .empty;
        try facts.appendSlice(a, try self.loadSlice(Fact, a, "memory.json"));
        const f: Fact = .{ .id = try self.newId(a, "m"), .t = self.nowMs(), .text = text };
        try facts.append(a, f);
        try self.saveJson(a, "memory.json", facts.items);
        return f;
    }

    pub fn memDelete(self: *Bot, a: Allocator, id: []const u8) !bool {
        const facts = try self.loadSlice(Fact, a, "memory.json");
        var keep: std.ArrayList(Fact) = .empty;
        var hit = false;
        for (facts) |f| {
            if (std.mem.eql(u8, f.id, id)) hit = true else try keep.append(a, f);
        }
        if (hit) try self.saveJson(a, "memory.json", keep.items);
        return hit;
    }

    /// Pick facts relevant to `query`: word overlap first, then most recent.
    pub fn memRelevant(a: Allocator, facts: []const Fact, query: []const u8, max: usize) ![]const Fact {
        const Scored = struct { f: Fact, s: usize, i: usize };
        var list: std.ArrayList(Scored) = .empty;
        for (facts, 0..) |f, i| {
            var s: usize = 0;
            var it = std.mem.tokenizeAny(u8, query, " \t\r\n.,;:!?\"'()");
            while (it.next()) |w| {
                if (w.len < 3) continue;
                if (std.ascii.indexOfIgnoreCase(f.text, w) != null) s += 1;
            }
            try list.append(a, .{ .f = f, .s = s, .i = i });
        }
        std.mem.sort(Scored, list.items, {}, struct {
            fn lt(_: void, x: Scored, y: Scored) bool {
                if (x.s != y.s) return x.s > y.s;
                return x.i > y.i;
            }
        }.lt);
        const n = @min(max, list.items.len);
        const out = try a.alloc(Fact, n);
        for (list.items[0..n], 0..) |sc, i| out[i] = sc.f;
        return out;
    }

    // ---------------- engine (/v1 only) ----------------
    /// Local-first: the primary engine, then ARCIS_ENGINE_FALLBACK if set (both loopback /v1 bases).
    pub fn engineChat(self: *Bot, a: Allocator, msgs: []const Msg) ![]const u8 {
        return self.engineChatAt(a, self.cfg.engine, msgs) catch |e| {
            if (self.cfg.engine_fallback.len == 0) return e;
            std.log.warn("primary engine failed ({s}); trying fallback", .{@errorName(e)});
            return self.engineChatAt(a, self.cfg.engine_fallback, msgs);
        };
    }

    fn engineChatAt(self: *Bot, a: Allocator, base: []const u8, msgs: []const Msg) ![]const u8 {
        const body = try std.json.Stringify.valueAlloc(a, .{
            .model = self.cfg.model,
            .messages = msgs,
            .stream = false,
            .max_tokens = 512,
        }, .{});
        const url = try std.fmt.allocPrint(a, "{s}/v1/chat/completions", .{base});
        var client: std.http.Client = .{ .allocator = a, .io = self.io };
        defer client.deinit();
        var aw: Io.Writer.Allocating = .init(a);
        const res = try client.fetch(.{
            .location = .{ .url = url },
            .method = .POST,
            .payload = body,
            .headers = .{ .content_type = .{ .override = "application/json" } },
            .response_writer = &aw.writer,
        });
        if (res.status != .ok) return error.EngineHttp;
        const parsed = try std.json.parseFromSliceLeaky(std.json.Value, a, aw.written(), .{});
        const choices = (parsed.object.get("choices") orelse return error.EngineShape).array;
        if (choices.items.len == 0) return error.EngineShape;
        const msg = choices.items[0].object.get("message") orelse return error.EngineShape;
        const content = msg.object.get("content") orelse return error.EngineShape;
        return switch (content) {
            .string => |s| s,
            else => error.EngineShape,
        };
    }

    pub fn engineUp(self: *Bot, a: Allocator) bool {
        if (self.engineUpAt(a, self.cfg.engine)) return true;
        return self.cfg.engine_fallback.len > 0 and self.engineUpAt(a, self.cfg.engine_fallback);
    }

    fn engineUpAt(self: *Bot, a: Allocator, base: []const u8) bool {
        const url = std.fmt.allocPrint(a, "{s}/health", .{base}) catch return false;
        var client: std.http.Client = .{ .allocator = a, .io = self.io };
        defer client.deinit();
        var aw: Io.Writer.Allocating = .init(a);
        const res = client.fetch(.{ .location = .{ .url = url }, .response_writer = &aw.writer }) catch return false;
        return res.status == .ok;
    }

    // ---------------- chat ----------------
    pub const ChatOut = struct { reply: []const u8, memory: []const []const u8, session: []const u8 };

    pub fn chat(self: *Bot, a: Allocator, session_in: []const u8, message: []const u8) !ChatOut {
        return self.chatOpts(a, session_in, message, true);
    }

    /// use_memory=false: no hearth facts are injected or cited (used for coven members, whose chats must
    /// never see the owner's memory).
    pub fn chatOpts(self: *Bot, a: Allocator, session_in: []const u8, message: []const u8, use_memory: bool) !ChatOut {
        const session = try sanitize(a, if (session_in.len == 0) "default" else session_in);
        const spath = try std.fmt.allocPrint(a, "sessions/{s}.json", .{session});
        self.mu.lockUncancelable(self.io);
        const facts = self.loadOr(Fact, a, "memory.json");
        const hist = self.loadOr(Msg, a, spath);
        self.mu.unlock(self.io);

        const rel = if (use_memory) try memRelevant(a, facts, message, 12) else &[_]Fact{};
        var sys: Io.Writer.Allocating = .init(a);
        try sys.writer.writeAll("You are Arcis, a local-first assistant running on the user's own hardware. Be concise and accurate.");
        var ids: std.ArrayList([]const u8) = .empty;
        if (rel.len > 0) {
            try sys.writer.writeAll("\nKnown facts about the user (cite [id] when you use one):\n");
            for (rel) |f| {
                try sys.writer.print("- [{s}] {s}\n", .{ f.id, f.text });
                try ids.append(a, f.id);
            }
        }
        var msgs: std.ArrayList(Msg) = .empty;
        try msgs.append(a, .{ .role = "system", .content = sys.written() });
        const keep = 16;
        const start = if (hist.len > keep) hist.len - keep else 0;
        try msgs.appendSlice(a, hist[start..]);
        try msgs.append(a, .{ .role = "user", .content = message });

        const reply = try self.engineChat(a, msgs.items);

        self.mu.lockUncancelable(self.io);
        defer self.mu.unlock(self.io);
        const hist2 = self.loadOr(Msg, a, spath);
        var nh: std.ArrayList(Msg) = .empty;
        try nh.appendSlice(a, hist2);
        try nh.append(a, .{ .role = "user", .content = message });
        try nh.append(a, .{ .role = "assistant", .content = reply });
        try self.saveJson(a, spath, nh.items);
        return .{ .reply = reply, .memory = ids.items, .session = session };
    }

    // ---------------- routines ----------------
    pub fn runRoutine(self: *Bot, a: Allocator, r: Routine) !void {
        const now = self.nowMs();
        var prompt: []const u8 = r.prompt;
        if (std.mem.indexOf(u8, prompt, "{desk}") != null) {
            const obs = (self.readFile(a, "dgb/zig-out/hearth/observations/latest.log") catch null) orelse "no paper tick yet";
            prompt = try std.mem.replaceOwned(u8, a, prompt, "{desk}", obs);
        }
        const msgs = [_]Msg{
            .{ .role = "system", .content = "You are Arcis running a scheduled local routine. Reply with the result only." },
            .{ .role = "user", .content = prompt },
        };
        const reply = self.engineChat(a, &msgs) catch |e| {
            try self.inboxPut(a, r.id, "error", @errorName(e), null, 0);
            return;
        };
        if (r.write) {
            // Write actions never run unattended: park them behind a one-time, 5-minute confirm.
            const token = try self.newId(a, "c");
            const p: Pending = .{ .token = token, .routine = r.id, .t = now, .expires = now + confirm_ttl_ms, .text = reply };
            self.mu.lockUncancelable(self.io);
            defer self.mu.unlock(self.io);
            try self.saveJson(a, try std.fmt.allocPrint(a, "confirm/{s}.json", .{token}), p);
            try self.inboxPutLocked(a, r.id, "confirm", reply, token, now + confirm_ttl_ms);
        } else {
            try self.inboxPut(a, r.id, "result", reply, null, 0);
        }
    }

    fn inboxPut(self: *Bot, a: Allocator, rid: []const u8, kind: []const u8, text: []const u8, token: ?[]const u8, expires: i64) !void {
        self.mu.lockUncancelable(self.io);
        defer self.mu.unlock(self.io);
        try self.inboxPutLocked(a, rid, kind, text, token, expires);
    }

    fn inboxPutLocked(self: *Bot, a: Allocator, rid: []const u8, kind: []const u8, text: []const u8, token: ?[]const u8, expires: i64) !void {
        const t = self.nowMs();
        const name = try std.fmt.allocPrint(a, "inbox/{d}-{s}.json", .{ t, try sanitize(a, rid) });
        try self.saveJson(a, name, .{ .t = t, .routine = rid, .kind = kind, .text = text, .token = token, .expires = expires });
    }

    /// Execute a parked write action (append routine result to memory) if the token is valid and fresh.
    pub fn confirm(self: *Bot, a: Allocator, token_in: []const u8) ![]const u8 {
        const token = try sanitize(a, token_in);
        const path = try std.fmt.allocPrint(a, "confirm/{s}.json", .{token});
        self.mu.lockUncancelable(self.io);
        defer self.mu.unlock(self.io);
        const raw = (try self.readFile(a, path)) orelse return "unknown_or_used";
        self.dir.deleteFile(self.io, path) catch {}; // one-time
        const p = try std.json.parseFromSliceLeaky(Pending, a, raw, .{ .ignore_unknown_fields = true });
        if (self.nowMs() > p.expires) return "expired";
        _ = try self.memAdd(a, p.text);
        return "applied";
    }

    pub fn tick(self: *Bot, a: Allocator) !void {
        self.mu.lockUncancelable(self.io);
        const rs = self.loadOr(Routine, a, "routines.json");
        const st = self.loadOr(RState, a, "routine_state.json");
        self.mu.unlock(self.io);
        const now = self.nowMs();
        for (rs) |r| {
            if (!r.enabled) continue;
            var last: i64 = 0;
            for (st) |s| if (std.mem.eql(u8, s.id, r.id)) {
                last = s.last;
            };
            if (now - last < r.every_s * 1000) continue;
            try self.markRun(a, r.id, now);
            self.runRoutine(a, r) catch |e| std.log.err("routine {s}: {s}", .{ r.id, @errorName(e) });
        }
    }

    fn markRun(self: *Bot, a: Allocator, id: []const u8, now: i64) !void {
        self.mu.lockUncancelable(self.io);
        defer self.mu.unlock(self.io);
        const st = self.loadOr(RState, a, "routine_state.json");
        var out: std.ArrayList(RState) = .empty;
        var found = false;
        for (st) |s| {
            if (std.mem.eql(u8, s.id, id)) {
                found = true;
                try out.append(a, .{ .id = s.id, .last = now });
            } else try out.append(a, s);
        }
        if (!found) try out.append(a, .{ .id = id, .last = now });
        try self.saveJson(a, "routine_state.json", out.items);
    }
};

/// Keep ids/paths to [A-Za-z0-9_-] so no request can escape the hearth.
pub fn sanitize(a: Allocator, s: []const u8) ![]const u8 {
    if (s.len == 0 or s.len > 96) return error.BadId;
    for (s) |c| {
        if (!(std.ascii.isAlphanumeric(c) or c == '-' or c == '_')) return error.BadId;
    }
    return a.dupe(u8, s);
}

// ---------------- HTTP ----------------
fn respondJson(req: *std.http.Server.Request, a: Allocator, status: std.http.Status, v: anytype) !void {
    const s = try std.json.Stringify.valueAlloc(a, v, .{});
    try req.respond(s, .{ .status = status, .keep_alive = false, .extra_headers = &.{.{ .name = "content-type", .value = "application/json" }} });
}

fn handle(bot: *Bot, a: Allocator, req: *std.http.Server.Request) !void {
    const method = req.head.method;
    const target = try a.dupe(u8, req.head.target);
    var body: []const u8 = "";
    // Only read a body when one is declared; a bare POST (no length, not chunked) has none.
    const has_body = req.head.content_length != null or req.head.transfer_encoding == .chunked;
    if (method == .POST and has_body) {
        var buf: [4096]u8 = undefined;
        const r = req.readerExpectNone(&buf);
        body = try r.allocRemaining(a, .limited(1 << 20));
    }
    const path = if (std.mem.indexOfScalar(u8, target, '?')) |q| target[0..q] else target;

    if (method == .GET and std.mem.eql(u8, path, "/health")) {
        bot.mu.lockUncancelable(bot.io);
        const nf = (bot.loadOr(Fact, a, "memory.json")).len;
        const nr = (bot.loadOr(Routine, a, "routines.json")).len;
        bot.mu.unlock(bot.io);
        return respondJson(req, a, .ok, .{ .status = "ok", .service = "arcis-botd", .engine = bot.engineUp(a), .model = bot.cfg.model, .memory = nf, .routines = nr, .paper_only = true });
    }
    if (std.mem.eql(u8, path, "/chat") and method == .POST) {
        const In = struct { session: []const u8 = "default", message: []const u8, memory: bool = true };
        const in = std.json.parseFromSliceLeaky(In, a, body, .{ .ignore_unknown_fields = true }) catch
            return respondJson(req, a, .bad_request, .{ .@"error" = "bad_json" });
        const out = bot.chatOpts(a, in.session, in.message, in.memory) catch |e|
            return respondJson(req, a, .bad_gateway, .{ .@"error" = @errorName(e) });
        return respondJson(req, a, .ok, out);
    }
    if (std.mem.eql(u8, path, "/memory")) {
        if (method == .GET) {
            bot.mu.lockUncancelable(bot.io);
            defer bot.mu.unlock(bot.io);
            return respondJson(req, a, .ok, .{ .facts = bot.loadOr(Fact, a, "memory.json") });
        }
        if (method == .POST) {
            const In = struct { text: []const u8 };
            const in = std.json.parseFromSliceLeaky(In, a, body, .{ .ignore_unknown_fields = true }) catch
                return respondJson(req, a, .bad_request, .{ .@"error" = "bad_json" });
            bot.mu.lockUncancelable(bot.io);
            defer bot.mu.unlock(bot.io);
            return respondJson(req, a, .ok, try bot.memAdd(a, in.text));
        }
    }
    if (std.mem.startsWith(u8, path, "/memory/") and method == .DELETE) {
        const id = sanitize(a, path["/memory/".len..]) catch return respondJson(req, a, .bad_request, .{ .@"error" = "bad_id" });
        bot.mu.lockUncancelable(bot.io);
        defer bot.mu.unlock(bot.io);
        const hit = try bot.memDelete(a, id);
        return respondJson(req, a, if (hit) .ok else .not_found, .{ .deleted = hit });
    }
    if (std.mem.eql(u8, path, "/routines")) {
        if (method == .GET) {
            bot.mu.lockUncancelable(bot.io);
            defer bot.mu.unlock(bot.io);
            return respondJson(req, a, .ok, .{
                .routines = bot.loadOr(Routine, a, "routines.json"),
                .state = bot.loadOr(RState, a, "routine_state.json"),
            });
        }
        if (method == .POST) {
            const r = std.json.parseFromSliceLeaky(Routine, a, body, .{ .ignore_unknown_fields = true }) catch
                return respondJson(req, a, .bad_request, .{ .@"error" = "bad_json" });
            _ = sanitize(a, r.id) catch return respondJson(req, a, .bad_request, .{ .@"error" = "bad_id" });
            if (r.every_s < 60) return respondJson(req, a, .bad_request, .{ .@"error" = "every_s_min_60" });
            bot.mu.lockUncancelable(bot.io);
            defer bot.mu.unlock(bot.io);
            var list: std.ArrayList(Routine) = .empty;
            for (bot.loadOr(Routine, a, "routines.json")) |x| {
                if (!std.mem.eql(u8, x.id, r.id)) try list.append(a, x);
            }
            try list.append(a, r);
            try bot.saveJson(a, "routines.json", list.items);
            return respondJson(req, a, .ok, r);
        }
    }
    if (std.mem.startsWith(u8, path, "/routines/") and std.mem.endsWith(u8, path, "/run") and method == .POST) {
        const id = path["/routines/".len .. path.len - "/run".len];
        bot.mu.lockUncancelable(bot.io);
        const rs = bot.loadOr(Routine, a, "routines.json");
        bot.mu.unlock(bot.io);
        for (rs) |r| if (std.mem.eql(u8, r.id, id)) {
            try bot.runRoutine(a, r);
            return respondJson(req, a, .ok, .{ .ran = r.id });
        };
        return respondJson(req, a, .not_found, .{ .@"error" = "no_such_routine" });
    }
    if (std.mem.startsWith(u8, path, "/confirm/") and method == .POST) {
        const res = bot.confirm(a, path["/confirm/".len..]) catch return respondJson(req, a, .bad_request, .{ .@"error" = "bad_token" });
        return respondJson(req, a, if (std.mem.eql(u8, res, "applied")) .ok else .gone, .{ .result = res });
    }
    if (method == .GET and std.mem.eql(u8, path, "/inbox")) {
        var items: std.ArrayList(std.json.Value) = .empty;
        bot.mu.lockUncancelable(bot.io);
        defer bot.mu.unlock(bot.io);
        var d = bot.dir.openDir(bot.io, "inbox", .{ .iterate = true }) catch return respondJson(req, a, .ok, .{ .items = items.items });
        defer d.close(bot.io);
        var names: std.ArrayList([]const u8) = .empty;
        var it = d.iterate();
        while (try it.next(bot.io)) |e| {
            if (e.kind == .file and std.mem.endsWith(u8, e.name, ".json")) try names.append(a, try a.dupe(u8, e.name));
        }
        std.mem.sort([]const u8, names.items, {}, struct {
            fn lt(_: void, x: []const u8, y: []const u8) bool {
                return std.mem.order(u8, x, y) == .gt;
            }
        }.lt);
        for (names.items[0..@min(50, names.items.len)]) |n| {
            const raw = d.readFileAlloc(bot.io, n, a, .limited(max_file)) catch continue;
            const v = std.json.parseFromSliceLeaky(std.json.Value, a, raw, .{}) catch continue;
            try items.append(a, v);
        }
        return respondJson(req, a, .ok, .{ .items = items.items });
    }
    if (method == .GET and std.mem.startsWith(u8, path, "/sessions/")) {
        const sid = sanitize(a, path["/sessions/".len..]) catch return respondJson(req, a, .bad_request, .{ .@"error" = "bad_id" });
        const sp = try std.fmt.allocPrint(a, "sessions/{s}.json", .{sid});
        bot.mu.lockUncancelable(bot.io);
        defer bot.mu.unlock(bot.io);
        const hist = bot.loadOr(Msg, a, sp);
        const start = if (hist.len > 200) hist.len - 200 else 0;
        return respondJson(req, a, .ok, .{ .session = sid, .messages = hist[start..] });
    }
    if (method == .GET and std.mem.eql(u8, path, "/desk")) {
        const raw = (bot.readFile(a, "dgb/zig-out/hearth/observations/latest.log") catch null) orelse "no paper tick yet\n";
        return req.respond(raw, .{ .keep_alive = false, .extra_headers = &.{.{ .name = "content-type", .value = "text/plain" }} });
    }
    return respondJson(req, a, .not_found, .{ .@"error" = "not_found" });
}

fn serveConn(bot: *Bot, stream: Io.net.Stream) void {
    defer {
        var copy = stream;
        copy.close(bot.io);
    }
    var send_buf: [8192]u8 = undefined;
    var recv_buf: [16384]u8 = undefined;
    var cr = stream.reader(bot.io, &recv_buf);
    var cw = stream.writer(bot.io, &send_buf);
    var server: std.http.Server = .init(&cr.interface, &cw.interface);
    while (true) {
        var req = server.receiveHead() catch return;
        var arena: std.heap.ArenaAllocator = .init(bot.gpa);
        defer arena.deinit();
        handle(bot, arena.allocator(), &req) catch |e| {
            std.log.err("request failed: {s}", .{@errorName(e)});
            return;
        };
        // One request per connection (responses set keep_alive=false): simple, no body-state edge cases.
        return;
    }
}

fn scheduler(bot: *Bot) void {
    while (true) {
        var arena: std.heap.ArenaAllocator = .init(bot.gpa);
        bot.tick(arena.allocator()) catch |e| std.log.err("tick: {s}", .{@errorName(e)});
        arena.deinit();
        bot.io.sleep(.fromSeconds(bot.cfg.tick_s), .real) catch return;
    }
}

pub fn main(init: std.process.Init) !void {
    const io = init.io;
    const env = init.environ_map;
    var cfg: Config = .{};
    if (env.get("ARCIS_HEARTH")) |v| cfg.hearth = v;
    if (env.get("ARCIS_ENGINE")) |v| cfg.engine = v;
    if (env.get("ARCIS_ENGINE_FALLBACK")) |v| cfg.engine_fallback = v;
    if (env.get("ARCIS_MODEL")) |v| cfg.model = v;
    if (env.get("ARCIS_BOT_PORT")) |v| cfg.port = try std.fmt.parseInt(u16, v, 10);
    if (env.get("ARCIS_TICK_S")) |v| cfg.tick_s = try std.fmt.parseInt(i64, v, 10);

    var dir = try Io.Dir.openDirAbsolute(io, cfg.hearth, .{});
    defer dir.close(io);
    inline for (.{ "inbox", "confirm", "sessions", "dgb" }) |p| try dir.createDirPath(io, p);

    var bot: Bot = .{ .gpa = init.gpa, .io = io, .cfg = cfg, .dir = dir };

    // Loopback only, always.
    const addr = try Io.net.IpAddress.parseIp4("127.0.0.1", cfg.port);
    var server = try addr.listen(io, .{ .reuse_address = true });
    defer server.deinit(io);
    std.log.info("arcis-botd listening on 127.0.0.1:{d} hearth={s} engine={s} fallback={s} model={s}", .{ cfg.port, cfg.hearth, cfg.engine, if (cfg.engine_fallback.len > 0) cfg.engine_fallback else "-", cfg.model });

    // ARCIS_ROUTINES=off: serve chat/memory/inbox but never run routines (e.g. a PC copy of a VPS hearth).
    const routines_on = if (env.get("ARCIS_ROUTINES")) |v| !std.mem.eql(u8, v, "off") else true;
    if (routines_on) {
        const th = try std.Thread.spawn(.{}, scheduler, .{&bot});
        th.detach();
    } else std.log.info("routines disabled (ARCIS_ROUTINES=off)", .{});

    var group: Io.Group = .init;
    defer group.cancel(io);
    while (true) {
        const stream = server.accept(io) catch |e| switch (e) {
            error.Canceled => return,
            else => {
                std.log.err("accept: {s}", .{@errorName(e)});
                continue;
            },
        };
        group.concurrent(io, serveConn, .{ &bot, stream }) catch {
            serveConn(&bot, stream);
        };
    }
}

test "sanitize blocks traversal" {
    const a = std.testing.allocator;
    try std.testing.expectError(error.BadId, sanitize(a, "../etc"));
    try std.testing.expectError(error.BadId, sanitize(a, ""));
    const ok = try sanitize(a, "daily-status_1");
    defer a.free(ok);
    try std.testing.expectEqualStrings("daily-status_1", ok);
}

test "memRelevant ranks overlap then recency" {
    var arena: std.heap.ArenaAllocator = .init(std.testing.allocator);
    defer arena.deinit();
    const facts = [_]Fact{
        .{ .id = "m1", .t = 1, .text = "User likes green tea" },
        .{ .id = "m2", .t = 2, .text = "User lives in New York" },
        .{ .id = "m3", .t = 3, .text = "User's cat is named Doge" },
    };
    const r = try Bot.memRelevant(arena.allocator(), &facts, "what is my cat called?", 2);
    try std.testing.expectEqual(@as(usize, 2), r.len);
    try std.testing.expectEqualStrings("m3", r[0].id);
    try std.testing.expectEqualStrings("m2", r[1].id);
}

test "confirm ttl is five minutes" {
    try std.testing.expectEqual(@as(i64, 300_000), confirm_ttl_ms);
}
