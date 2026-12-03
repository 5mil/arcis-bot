const std = @import("std");
pub fn build(b: *std.Build) void {
    const target = b.standardTargetOptions(.{});
    const optimize = b.standardOptimizeOption(.{});
    const funding = b.option([]const u8, "funding", "Funding DGB address (live mode only)") orelse "";
    const options = b.addOptions();
    options.addOption([]const u8, "funding", funding);
    const dgb_mod = b.createModule(.{
        .root_source_file = b.path("src/arcis-dgb/src/root.zig"),
        .target = target,
        .optimize = optimize,
    });
    const desk_mod = b.createModule(.{
        .root_source_file = b.path("src/dgb_desk.zig"),
        .target = target,
        .optimize = optimize,
        .imports = &.{ .{ .name = "arcis_dgb", .module = dgb_mod } },
    });
    const live_mod = b.createModule(.{
        .root_source_file = b.path("src/live_feed.zig"),
        .target = target,
        .optimize = optimize,
        .imports = &.{ .{ .name = "arcis_dgb", .module = dgb_mod } },
    });
    const gate_mod = b.createModule(.{
        .root_source_file = b.path("src/live_gate.zig"),
        .target = target,
        .optimize = optimize,
    });
    const exec_mod = b.createModule(.{
        .root_source_file = b.path("src/live_executor.zig"),
        .target = target,
        .optimize = optimize,
        .imports = &.{
            .{ .name = "arcis_dgb", .module = dgb_mod },
            .{ .name = "live_gate", .module = gate_mod },
        },
    });
    
    const wallets_mod = b.createModule(.{
        .root_source_file = b.path("src/wallets.zig"),
        .target = target,
        .optimize = optimize,
    });
    wallets_mod.addOptions("build_options", options);
    // goj30 (t361u): framework modules shared by arcis-botd and the paper tick (pure Zig, std only, paper only).
    const calc_mod = b.createModule(.{ .root_source_file = b.path("src/calc.zig"), .target = target, .optimize = optimize });
    const dlog_mod = b.createModule(.{ .root_source_file = b.path("src/decision_log.zig"), .target = target, .optimize = optimize });
    const evid_mod = b.createModule(.{ .root_source_file = b.path("src/evidence.zig"), .target = target, .optimize = optimize, .imports = &.{.{ .name = "decision_log", .module = dlog_mod }} });
    const risk_mod = b.createModule(.{ .root_source_file = b.path("src/risk_review.zig"), .target = target, .optimize = optimize, .imports = &.{.{ .name = "calc", .module = calc_mod }} });
    desk_mod.addImport("risk_review", risk_mod);
    const goj30_mods = [_]*std.Build.Module{ calc_mod, dlog_mod, evid_mod, risk_mod, desk_mod };

    const routine_mod = b.createModule(.{
        .root_source_file = b.path("src/dgb_routine.zig"),
        .target = target,
        .optimize = optimize,
        .imports = &.{
            .{ .name = "arcis_dgb", .module = dgb_mod },
            .{ .name = "dgb_desk", .module = desk_mod },
            .{ .name = "live_feed", .module = live_mod },
            .{ .name = "decision_log", .module = dlog_mod },
            .{ .name = "risk_review", .module = risk_mod },
            .{ .name = "evidence", .module = evid_mod },
        },
    });

    inline for (.{
        .{ "desk_smoke", "src/desk_smoke.zig", "smoke", "ReplayFeed desk smoke" },
        .{ "live_smoke", "src/live_smoke.zig", "live-smoke", "Live feed + desk tick" },
        .{ "gate_smoke", "src/gate_smoke.zig", "gate-smoke", "Confirm live gate closed" },
        .{ "wallet_smoke", "src/wallet_smoke.zig", "wallet-smoke", "5/95 reward split" },
    }) |spec| {
        const exe = b.addExecutable(.{
            .name = spec[0],
            .root_module = b.createModule(.{
                .root_source_file = b.path(spec[1]),
                .target = target,
                .optimize = optimize,
                .imports = &.{
                    .{ .name = "arcis_dgb", .module = dgb_mod },
                    .{ .name = "dgb_desk", .module = desk_mod },
                    .{ .name = "live_feed", .module = live_mod },
                    .{ .name = "live_gate", .module = gate_mod },
                    .{ .name = "live_executor", .module = exec_mod },
                    .{ .name = "wallets", .module = wallets_mod },
                },
            }),
        });
        b.installArtifact(exe);
        const run = b.addRunArtifact(exe);
        run.step.dependOn(b.getInstallStep());
        b.step(spec[2], spec[3]).dependOn(&run.step);
    }

    const routine = b.addExecutable(.{ .name = "dgb-routine", .root_module = routine_mod });
    b.installArtifact(routine);
    const run_routine = b.addRunArtifact(routine);
    run_routine.step.dependOn(b.getInstallStep());
    // Zig 0.18-dev has addPassthruArgs; Zig 0.16 (VPS toolchain) uses b.args.
    if (comptime @hasDecl(std.Build.Step.Run, "addPassthruArgs")) {
        run_routine.addPassthruArgs();
    } else if (b.args) |a| run_routine.addArgs(a);
    b.step("routine", "One paper tick + observation").dependOn(&run_routine.step);


    // ITEM-5: Arcis Bot daemon (loopback, engine /v1 only, hearth /var/lib/arcis).
    const botd_mod = b.createModule(.{
        .root_source_file = b.path("src/arcis_botd.zig"),
        .target = target,
        .optimize = optimize,
        .imports = &.{
            .{ .name = "calc", .module = calc_mod },
            .{ .name = "decision_log", .module = dlog_mod },
            .{ .name = "risk_review", .module = risk_mod },
            .{ .name = "evidence", .module = evid_mod },
        },
    });
    const botd = b.addExecutable(.{ .name = "arcis-botd", .root_module = botd_mod });
    b.installArtifact(botd);
    const run_botd = b.addRunArtifact(botd);
    run_botd.step.dependOn(b.getInstallStep());
    b.step("botd", "Run the Arcis Bot daemon").dependOn(&run_botd.step);

    const test_step = b.step("test", "Unit tests: arcis-botd + arcis-dgb core");
    const botd_tests = b.addTest(.{ .root_module = botd_mod });
    test_step.dependOn(&b.addRunArtifact(botd_tests).step);
    const dgb_tests = b.addTest(.{ .root_module = dgb_mod });
    test_step.dependOn(&b.addRunArtifact(dgb_tests).step);
    const live_tests = b.addTest(.{ .root_module = live_mod });
    test_step.dependOn(&b.addRunArtifact(live_tests).step);
    for (goj30_mods) |m| test_step.dependOn(&b.addRunArtifact(b.addTest(.{ .root_module = m })).step);
    const routine_tests = b.addTest(.{ .root_module = routine_mod });
    test_step.dependOn(&b.addRunArtifact(routine_tests).step);

    const gen = b.addSystemCommand(&.{ "python3", "tools/gen_dgb_wallet.py" });
    b.step("gen-wallet", "Generate a DigiByte funding keypair").dependOn(&gen.step);
}
