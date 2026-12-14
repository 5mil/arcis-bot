"""bot_hearth_engine: READ-ONLY Hearth panel data for the coven console (hearth step 6b, 2026-12-14).

One route, admin only (same _admin() check as bot_hub; coven also blocks bot/admin* for members):
  GET bot/admin/hearth-engine/panel -> arcis-chatq GET /hearth/panel (127.0.0.1:8150): shadow-mode hits and misses,
  shadow-vs-model timing, learned/proposed commands, engine counters. No POST routes: approving a proposal stays an
  admin chat command (!hearth approve <id>), so this panel cannot change anything. Missed turns' text is never included.
Loaded by two lines at the end of coven-bot.py (integration/coven/patch_coven.py adds them). Loopback only.
"""
import json, urllib.error, urllib.request, os

CHATQ_URL = os.environ.get("COVEN_CHATQ_URL", "http://127.0.0.1:8150").rstrip("/")
if not (CHATQ_URL.startswith("http://127.0.0.1:") or CHATQ_URL.startswith("http://localhost:")): raise SystemExit("bot_hearth_engine: loopback URL only")

def _admin(h):
    if getattr(h, "role", "member") != "admin": raise PermissionError("admin only")

def r_panel(h, user, q):
    _admin(h)
    try:
        with urllib.request.urlopen(CHATQ_URL + "/hearth/panel", timeout=4) as r:
            return 200, json.loads(r.read(1 << 20))
    except urllib.error.HTTPError as e:
        return 502, {"error": "arcis-chatq answered HTTP %d (is the hearth step-6 hook installed?)" % e.code}
    except Exception as e:
        return 502, {"error": "arcis-chatq unreachable: " + e.__class__.__name__}

ROUTES = {("GET", "admin/hearth-engine/panel"): r_panel}

def install(g):
    if os.environ.get("COVEN_BOT_HEARTH_ENGINE", "1") == "0":
        print("bot_hearth_engine: disabled (COVEN_BOT_HEARTH_ENGINE=0)", flush=True); return False
    if "ROUTES" not in g:
        print("bot_hearth_engine: not installed, coven-bot has no ROUTES", flush=True); return False
    g["ROUTES"].update(ROUTES)
    print("bot_hearth_engine: installed (read-only, chatq %s)" % CHATQ_URL, flush=True)
    return True

