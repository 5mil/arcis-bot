#!/usr/bin/env python3
"""bot_kb + arcis-kb scoping test against the live arcis-kb (throwaway test_ users only; cleans up)."""
import base64, hashlib, json, sys, time
sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else "/opt/coven/bin")
import bot_kb as K

class H:
    def __init__(self, role, body=None): self.role = role; self._b = body or {}
    def body(self): return self._b
def call(fn, role, user, body=None, q=None):
    try: return fn(H(role, body), user, q or {})
    except PermissionError as e: return 403, {"error": str(e)}
    except ValueError as e: return 400, {"error": str(e)}

def mkpdf(pages):
    objs = []; kids = []
    font = "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    for i, t in enumerate(pages):
        s = f"BT /F1 12 Tf 72 720 Td ({t}) Tj ET".encode()
        objs.append(f"<< /Length {len(s)} >>\nstream\n".encode() + s + b"\nendstream")
        objs.append(None); kids.append(len(objs))
    n_font = len(objs) + 1; n_pages = n_font + 1; n_cat = n_pages + 1
    for k in kids: objs[k - 1] = f"<< /Type /Page /Parent {n_pages} 0 R /MediaBox [0 0 612 792] /Contents {k - 1} 0 R /Resources << /Font << /F1 {n_font} 0 R >> >> >>".encode()
    objs.append(font.encode()); objs.append(f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>".encode())
    objs.append(f"<< /Type /Catalog /Pages {n_pages} 0 R >>".encode())
    out = b"%PDF-1.4\n"; offs = []
    for i, o in enumerate(objs, 1): offs.append(len(out)); out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    x = len(out); out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode() + b"".join(f"{o:010d} 00000 n \n".encode() for o in offs)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root {n_cat} 0 R >>\nstartxref\n{x}\n%%EOF\n".encode()
    return out

ok = 0; fail = []
def check(name, cond, extra=""):
    global ok
    if cond: ok += 1; print("PASS", name)
    else: fail.append(name); print("FAIL", name, extra)

A, M, M2 = "test_kbadmin", "test_kbmember", "test_kbother"
# member: upload a 2-page PDF in parts
pdf = mkpdf(["The test greenhouse uses drip irrigation every Tuesday.", "The test greenhouse door code policy: ask the manager, never write it down."])
c, b = call(K.r_up_begin, "member", M, {"name": "greenhouse.pdf", "size": len(pdf), "sha256": hashlib.sha256(pdf).hexdigest()})
check("member upload begin", c == 200, b)
for i in range(b.get("parts", 0)):
    c2, _ = call(K.r_up_part, "member", M, {"id": b["id"], "idx": i, "data": base64.b64encode(pdf[i * K.PART:(i + 1) * K.PART]).decode()})
c, d = call(K.r_up_finish, "member", M, {"id": b["id"]})
check("member pdf added to member scope", c == 200 and d.get("scope") == "member:" + M, d); mdoc = d.get("id")
c, d = call(K.r_note_add, "admin", A, {"name": "Admin private", "text": "The admin-only test vault rotation happens on the first Monday.", "scope": "admin"})
check("admin private note", c == 200 and d.get("scope") == "admin", d); adoc = d.get("id")
c, d = call(K.r_note_add, "admin", A, {"name": "Shared FAQ", "text": "Test members can borrow the shared projector from the front desk.", "scope": "shared"})
check("admin shared note", c == 200 and d.get("scope") == "shared", d); sdoc = d.get("id")
c, d = call(K.r_note_add, "member", M, {"name": "x", "text": "member tries admin scope", "scope": "admin"})
check("member scope forced to own", c == 200 and d.get("scope") == "member:" + M, d); m2doc = d.get("id")
time.sleep(2)
c, d = call(K.r_docs, "member", M); names = {x["name"] for x in d.get("docs", [])}
check("member sees own + shared, not admin", "greenhouse.pdf" in names and "Shared FAQ" in names and "Admin private" not in names, names)
c, d = call(K.r_docs, "member", M2); names = {x["name"] for x in d.get("docs", [])}
check("other member does not see member docs", "greenhouse.pdf" not in names and "Shared FAQ" in names, names)
c, d = call(K.r_search, "member", M, {"query": "vault rotation Monday"})
check("member search never returns admin/kb", c == 200 and all(r["scope"] in ("shared", "member:" + M) for r in d.get("results", [])), d)
c, d = call(K.r_search, "member", M, {"query": "how often is the greenhouse watered"})
top = (d.get("results") or [{}])[0]
check("member search finds pdf page 1", top.get("name") == "greenhouse.pdf" and top.get("page") == 1, top)
c, d = call(K.r_status, "member", M); check("member admin status -> 403", c == 403)
c, d = call(K.r_review, "member", M); check("member review -> 403", c == 403)
c, d = call(K.r_doc_delete, "member", M, {"id": adoc, "confirm": True}); check("member cannot delete admin doc", c == 404, d)
c, d = call(K.r_doc_delete, "member", M, {"id": mdoc}); check("delete needs confirm", c == 400)
t0 = time.time(); c, d = call(K.r_ask, "member", M, {"query": "When is the greenhouse irrigated?"})
check("member ask cites a source", c == 200 and d.get("sources") and (d.get("cited") or "[S" in (d.get("answer") or "")), json.dumps(d)[:400])
print("ask:", round(time.time() - t0, 1), "s |", (d.get("answer") or d.get("error") or "")[:200].replace("\n", " "), "| method", d.get("method"))
for doc, role, u in ((mdoc, "member", M), (m2doc, "member", M), (adoc, "admin", A), (sdoc, "admin", A)):
    c, _ = call(K.r_doc_delete, role, u, {"id": doc, "confirm": True})
check("cleanup", call(K.r_docs, "member", M)[1].get("docs") is not None and not any(x["name"] in ("greenhouse.pdf",) for x in call(K.r_docs, "member", M)[1]["docs"]))
print(f"{ok} passed, {len(fail)} failed: {fail}")
sys.exit(1 if fail else 0)
