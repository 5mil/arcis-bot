//! plan_gate: plan-then-approve for multi-step, state-changing bot tasks (goj30 / t361u; idea borrowed from
//! TradingAgents' plan mode, written fresh for Arcis on top of the hearth's existing confirm mechanism).
//!
//! A plan is a short, numbered list of steps that change hearth state (remember a fact, forget one, enable or
//! disable a routine). Nothing runs when the plan is made: arcis-botd parks it as a one-time, 5-minute confirm
//! (confirm/<token>.json, the same mechanism write routines use) and shows the numbered plan in the inbox.
//! Approve (POST /confirm/<token>) runs exactly those steps, in order, once. Deny (DELETE /confirm/<token>),
//! expiry or an unknown token runs nothing. Plans come only from the owner's own request (POST /plan or a
//! "/plan ..." chat turn), never from model output or external data. Read-only tasks need no plan.
const std = @import("std");
const Allocator = std.mem.Allocator;

pub const Step = struct {
    /// memory.add | memory.delete | routine.enable | routine.disable
    op: []const u8,
    text: []const u8 = "",
    id: []const u8 = "",
};

pub const ops = [_][]const u8{ "memory.add", "memory.delete", "routine.enable", "routine.disable" };
pub const max_steps: usize = 10;
pub const max_text: usize = 2000;

pub fn knownOp(op: []const u8) bool {
    for (ops) |o| if (std.mem.eql(u8, o, op)) return true;
    return false;
}

fn validId(s: []const u8) bool {
    if (s.len == 0 or s.len > 96) return false;
    for (s) |c| if (!(std.ascii.isAlphanumeric(c) or c == '-' or c == '_')) return false;
    return true;
}

pub fn validate(steps: []const Step) !void {
    if (steps.len == 0) return error.EmptyPlan;
    if (steps.len > max_steps) return error.TooManySteps;
    for (steps) |s| {
        if (!knownOp(s.op)) return error.UnknownStep;
        if (std.mem.eql(u8, s.op, "memory.add")) {
            if (std.mem.trim(u8, s.text, " \t\r\n").len == 0 or s.text.len > max_text) return error.BadText;
        } else if (!validId(s.id)) return error.BadId;
    }
}

/// Numbered plan text shown on the confirm card.
pub fn describe(a: Allocator, steps: []const Step) ![]const u8 {
    var w: std.Io.Writer.Allocating = .init(a);
    try w.writer.print("Plan ({d} step{s}). Approve to run exactly these steps once; deny or let it expire (5 minutes) to run nothing.", .{ steps.len, if (steps.len == 1) "" else "s" });
    for (steps, 1..) |s, i| {
        if (std.mem.eql(u8, s.op, "memory.add")) {
            try w.writer.print("\n{d}. Remember: \"{s}\"", .{ i, s.text[0..@min(s.text.len, 300)] });
        } else if (std.mem.eql(u8, s.op, "memory.delete")) {
            try w.writer.print("\n{d}. Forget memory {s}", .{ i, s.id });
        } else if (std.mem.eql(u8, s.op, "routine.enable")) {
            try w.writer.print("\n{d}. Enable routine {s}", .{ i, s.id });
        } else {
            try w.writer.print("\n{d}. Disable routine {s}", .{ i, s.id });
        }
    }
    return w.written();
}

/// "/plan remember X; forget m123; enable routine r1; disable routine r2" -> steps (null when not a /plan turn).
pub fn parseCommand(a: Allocator, message: []const u8) !?[]const Step {
    const m = std.mem.trim(u8, message, " \t\r\n");
    if (!(m.len > 6 and std.ascii.eqlIgnoreCase(m[0..6], "/plan "))) return null;
    var out: std.ArrayList(Step) = .empty;
    var it = std.mem.splitScalar(u8, m[6..], ';');
    while (it.next()) |part0| {
        const part = std.mem.trim(u8, part0, " \t\r\n");
        if (part.len == 0) continue;
        if (startsI(part, "remember ")) {
            try out.append(a, .{ .op = "memory.add", .text = std.mem.trim(u8, part["remember ".len..], " \"") });
        } else if (startsI(part, "forget ")) {
            try out.append(a, .{ .op = "memory.delete", .id = std.mem.trim(u8, part["forget ".len..], " ") });
        } else if (startsI(part, "enable routine ")) {
            try out.append(a, .{ .op = "routine.enable", .id = std.mem.trim(u8, part["enable routine ".len..], " ") });
        } else if (startsI(part, "disable routine ")) {
            try out.append(a, .{ .op = "routine.disable", .id = std.mem.trim(u8, part["disable routine ".len..], " ") });
        } else return error.UnknownStep;
    }
    try validate(out.items);
    return out.items;
}

fn startsI(s: []const u8, p: []const u8) bool {
    return s.len >= p.len and std.ascii.eqlIgnoreCase(s[0..p.len], p);
}

pub const usage = "Usage: /plan remember <fact>; forget <memory id>; enable routine <id>; disable routine <id> (up to 10 steps, separated by ';'). Nothing runs until you approve the plan.";

// ---------------------------------------------------------------- tests
const t = std.testing;

test "validate: known ops, ids, sizes" {
    try validate(&.{ .{ .op = "memory.add", .text = "x" }, .{ .op = "routine.disable", .id = "desk-digest" } });
    try t.expectError(error.EmptyPlan, validate(&.{}));
    try t.expectError(error.UnknownStep, validate(&.{.{ .op = "shell.run", .text = "rm -rf /" }}));
    try t.expectError(error.BadId, validate(&.{.{ .op = "memory.delete", .id = "../memory" }}));
    try t.expectError(error.BadText, validate(&.{.{ .op = "memory.add", .text = "   " }}));
    var many: [11]Step = undefined;
    for (&many) |*s| s.* = .{ .op = "memory.add", .text = "x" };
    try t.expectError(error.TooManySteps, validate(&many));
}

test "parse /plan and describe it" {
    var arena: std.heap.ArenaAllocator = .init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    try t.expect((try parseCommand(a, "please plan my week")) == null);
    const steps = (try parseCommand(a, "/plan remember \"DGB desk reviewed weekly\"; forget m123-ab; disable routine desk-digest")).?;
    try t.expectEqual(@as(usize, 3), steps.len);
    try t.expectEqualStrings("memory.add", steps[0].op);
    try t.expectEqualStrings("DGB desk reviewed weekly", steps[0].text);
    try t.expectEqualStrings("m123-ab", steps[1].id);
    const d = try describe(a, steps);
    try t.expect(std.mem.startsWith(u8, d, "Plan (3 steps). Approve to run exactly these steps once"));
    try t.expect(std.mem.indexOf(u8, d, "\n3. Disable routine desk-digest") != null);
    try t.expectError(error.UnknownStep, parseCommand(a, "/plan remember x; transfer 5 DGB"));
}
