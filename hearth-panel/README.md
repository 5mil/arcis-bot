Read-only Hearth engine panel for the coven console (STAGED, not deployed).
bot_hearth_engine.py: coven-bot route GET bot/admin/hearth-engine/panel (admin only). hearth-engine.js/css: panel. patch_coven.py: additive wiring (app.js nav + RENDER, index.html tags, 2 lines in coven-bot.py before main()). install-panel.sh backs up first, writes rollback-panel.sh, and requires `--i-approve-coven-bot-restart` because coven-bot must restart (coven is never restarted).
Data source: arcis-chatq GET /hearth/panel (5mil/hearth, deploy/install-step6.sh). Mode stays shadow.
