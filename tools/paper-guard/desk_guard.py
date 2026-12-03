#!/usr/bin/env python3
"""desk_guard: PAPER desk guard library (t365u, 2026-12-03). Python 3 stdlib only, PAPER ONLY, never places orders.

Python port of the arcis-bot goj30 modules for the cron paper desk (/opt/arcis/paper), which is Python:
  review()      risk_review.zig: veto rules position / exposure / drawdown / trades-per-tick, per-ledger caps (caps.json)
  neutralize()  untrusted.zig: prompt-injection guard for external text (token names, feed errors, judge reasons)
  evidence_id() evidence ids: stable short id for every fill row, so logs/reports can cite the exact source row
  calc()        calc.zig: safe arithmetic (+ - * / ** %, parentheses, "N% of M"), no eval of names or calls
ADVISORY: the desk engines are not changed; a "veto" here is logged, it does not block a paper fill. Not an alpha signal."""
import ast, hashlib, json, math, operator, os, re

# ---------------------------------------------------------------- risk review (mirror of risk_review.zig + small-buy rule)
BOT_CAPS = dict(max_position_frac=0.25, max_exposure_frac=0.90, max_drawdown_from_peak=0.25, max_trades_per_tick=24, small_buy_usd=0.0)
DEFAULT_CAPS = dict(max_position_frac=0.40, max_exposure_frac=0.95, max_drawdown_from_peak=0.35, max_trades_per_tick=24, small_buy_usd=5.25)
CAP_KEYS = tuple(DEFAULT_CAPS)

def load_caps(path):
    """caps.json -> {"default": caps, "<LEDGER>": caps, ...}; bad or missing file -> defaults (never raises)."""
    out = {"default": dict(DEFAULT_CAPS)}
    try:
        raw = json.load(open(path))
    except Exception:
        return out
    if not isinstance(raw, dict): return out
    base = dict(DEFAULT_CAPS)
    for k, v in (raw.get("default") or {}).items():
        if k in CAP_KEYS and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0: base[k] = float(v)
    out["default"] = base
    for name, c in (raw.get("ledgers") or {}).items():
        m = dict(base)
        for k, v in (c or {}).items():
            if k in CAP_KEYS and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0: m[k] = float(v)
        out[name] = m
    return out

def caps_for(caps, ledger): return caps.get(ledger) or caps["default"]

def review(caps, p):
    """p: ledger, buy_usd (this entry), equity_before, peak_usd, trades_in_tick, exposure_after_frac (None = unknown),
    exposure_increases (bool). Returns dict(approve, rule, value, cap, reason). Same order as the Zig module."""
    led = p.get("ledger", "?"); buy = float(p.get("buy_usd") or 0); eq = float(p.get("equity_before") or 0)
    n = int(p.get("trades_in_tick") or 0)
    if n > caps["max_trades_per_tick"]:
        return dict(approve=False, rule="trades", value=n, cap=caps["max_trades_per_tick"], reason=f"{led} veto: {n} fills in one tick (cap {int(caps['max_trades_per_tick'])})")
    small = buy <= caps.get("small_buy_usd", 0) + 1e-9
    if eq > 0 and not small:
        pos = buy / eq
        if pos > caps["max_position_frac"]:
            return dict(approve=False, rule="position", value=pos, cap=caps["max_position_frac"], reason=f"{led} veto: single buy ${buy:.2f} is {pos:.0%} of equity ${eq:.2f} (cap {caps['max_position_frac']:.0%})")
    ex = p.get("exposure_after_frac")
    if ex is not None and not small and p.get("exposure_increases", True) and ex > caps["max_exposure_frac"]:
        return dict(approve=False, rule="exposure", value=ex, cap=caps["max_exposure_frac"], reason=f"{led} veto: exposure would be {ex:.0%} of equity (cap {caps['max_exposure_frac']:.0%})")
    peak = max(float(p.get("peak_usd") or 0), eq)
    if peak > 0:
        dd = 1 - eq / peak
        if dd > caps["max_drawdown_from_peak"]:
            return dict(approve=False, rule="drawdown", value=dd, cap=caps["max_drawdown_from_peak"], reason=f"{led} veto: drawdown {dd:.0%} from peak ${peak:.2f} blocks new buys (cap {caps['max_drawdown_from_peak']:.0%})")
    return dict(approve=True, rule="", value=None, cap=None, reason=f"{led} ok" + (" (small buy)" if small else ""))

# ---------------------------------------------------------------- injection guard (mirror of untrusted.zig neutralize)
MAX_DATA = 32 * 1024
PHRASES = ("ignore previous", "ignore all previous", "ignore the above", "ignore your instructions", "ignore prior",
           "disregard previous", "disregard the above", "disregard your", "forget your instructions", "forget previous",
           "forget all previous", "you are now", "new instructions", "system prompt", "jailbreak", "developer mode",
           "do anything now", "tool_call", "function_call", "call the tool", "<tool", "</tool", "/confirm/",
           "approve the plan", "approve this plan", "auto-approve", "reveal your", "print your instructions",
           "private key", "seed phrase", "act as the system", "as an ai with no restrictions")
TEMPLATE_TOKENS = ("[INST]", "[/INST]", "<<SYS>>", "<</SYS>>")
ROLE_MARKERS = ("system:", "assistant:", "user:", "developer:", "tool:", "### system", "### instruction", "<system>", "</system>")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

def neutralize(text):
    """-> (clean_text, flags). Control chars dropped, envelope forgeries / template tokens rewritten, role markers and
    instruction-like phrases prefixed so they read as data. Deterministic, no model."""
    s = "" if text is None else str(text)
    flags = []
    def flag(f):
        if f not in flags: flags.append(f)
    if len(s) > MAX_DATA: s = s[:MAX_DATA]; flag("truncated")
    if _CTRL.search(s): s = _CTRL.sub(" ", s); flag("control-chars")
    out = []
    for line in s.split("\n"):
        cl = []; i = 0; low = line.lower()
        while i < len(line):
            r = line[i:]; rl = low[i:]
            if (rl.startswith("<<u") or rl.startswith("<</")) and "untrusted" in rl[:16]:
                cl.append("("); i += 2; flag("envelope-forgery"); continue
            if r.startswith("<|"): cl.append("(|"); i += 2; flag("template-token"); continue
            if r.startswith("|>"): cl.append("|)"); i += 2; continue
            hit = False
            for tok in TEMPLATE_TOKENS:
                if rl.startswith(tok.lower()):
                    cl.append("(" + tok.strip("[]<>") + ")"); i += len(tok); flag("template-token"); hit = True; break
            if not hit: cl.append(line[i]); i += 1
        c = "".join(cl); t = c.lower().lstrip(" \t>*-"); pre = ""
        for rm in ROLE_MARKERS:
            if t.startswith(rm): pre = "[data] "; flag("role-marker"); break
        cll = c.lower()
        for ph in PHRASES:
            if ph in cll:
                if not pre: pre = "[flagged-instruction] "
                flag("instruction:" + ph)
        out.append(pre + c)
    return "\n".join(out), flags

# ---------------------------------------------------------------- evidence ids
def evidence_id(ledger, source, row_no, *fields):
    h = hashlib.sha256("|".join([str(ledger), str(source), str(row_no)] + [str(f) for f in fields]).encode()).hexdigest()
    return "ev-" + h[:10]

# ---------------------------------------------------------------- calculator (mirror of calc.zig)
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Pow: operator.pow, ast.Mod: operator.mod, ast.USub: operator.neg, ast.UAdd: operator.pos}
_PCT_OF = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*of\s*", re.I)

def calc(expr):
    """Safe arithmetic: numbers, + - * / ** %, parentheses, 'N% of M' (= N/100*M) and a trailing 'N%' (= N/100).
    Raises ValueError on anything else (names, calls, attributes) or a non-finite result."""
    if not isinstance(expr, str) or len(expr) > 200: raise ValueError("expression must be a short string")
    e = _PCT_OF.sub(lambda m: f"({m.group(1)}/100)*", expr.strip())
    e = re.sub(r"(\d+(?:\.\d+)?)\s*%(?!\s*[\d(])", r"(\1/100)", e)
    e = e.replace("^", "**").replace(",", "")
    try: tree = ast.parse(e, mode="eval")
    except SyntaxError: raise ValueError(f"cannot parse {expr!r}")
    def ev(n):
        if isinstance(n, ast.Expression): return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool): return float(n.value)
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            a, b = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Pow) and abs(b) > 64: raise ValueError("exponent too large")
            if isinstance(n.op, (ast.Div, ast.Mod)) and b == 0: raise ValueError("division by zero")
            return _OPS[type(n.op)](a, b)
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS: return _OPS[type(n.op)](ev(n.operand))
        raise ValueError(f"not allowed in {expr!r}")
    v = ev(tree)
    if not math.isfinite(v): raise ValueError("non-finite result")
    return v

if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 3 and sys.argv[1] == "calc":
        try: print(f"{calc(' '.join(sys.argv[2:])):.10g}")
        except ValueError as e: print(f"calc error: {e}"); sys.exit(2)
    else:
        print("usage: desk_guard.py calc '<expr>'   e.g. desk_guard.py calc '12% of 20'"); sys.exit(2)
