#!/usr/bin/env python3
"""Viking Creations - LightBurn Library Studio

Your material settings live in Library Studio's own database (SQLite, a single
file next to this script). The browser app edits that database, and Library
Studio writes the LightBurn material library (.clb) from it.

Run:   pip install flask
       python library_studio.py
Open:  http://127.0.0.1:5057   (only reachable from this computer)

  * First time: use Import to bring in an existing .clb (once), or just start
    adding materials.
  * Set an export file (the .clb LightBurn loads) and turn on auto-export:
    every change you make is written to that file within a second.
  * Download .clb gives you a copy at any time.
  * The database keeps an undo history, and before an export overwrites the
    .clb a copy of the old file goes in "<library>_backups" (last 30 kept).
  * If the .clb was changed outside Library Studio (e.g. saved from LightBurn)
    the app tells you, keeps a backup, and offers to import those changes.

Options:  --db path/to/library.db   (default: library_studio.db beside this script)
          --port 5057
"""
import argparse
import sys
import hashlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

from flask import Flask, g, jsonify, render_template_string, request, send_file

ap = argparse.ArgumentParser(description="LightBurn Library Studio")
def default_db_path():
    # The Mac app can't write inside its own bundle, so it keeps the database in
    # ~/Library/Application Support/Library Studio. Running the .py keeps it beside the script.
    if getattr(sys, "frozen", False):
        if sys.platform == "darwin":
            base = Path.home() / "Library/Application Support/Library Studio"
        else:
            base = Path(os.environ.get("APPDATA", Path.home())) / "Library Studio"
        base.mkdir(parents=True, exist_ok=True)
        return str(base / "library_studio.db")
    return str(Path(__file__).with_name("library_studio.db"))


ap.add_argument("--db", default=default_db_path())
ap.add_argument("--port", type=int, default=5057)
ARGS, _ = ap.parse_known_args()
DB_PATH = os.path.abspath(ARGS.db)
BACKUPS_TO_KEEP = 30
HISTORY_TO_KEEP = 100

app = Flask(__name__)
app.json.sort_keys = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS materials (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, sort INTEGER NOT NULL DEFAULT 0,
    extra_attrs TEXT NOT NULL DEFAULT '{}', notes TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY,
    material_id INTEGER NOT NULL REFERENCES materials(id) ON DELETE CASCADE,
    description TEXT NOT NULL DEFAULT '',
    thickness REAL,                       -- NULL = no thickness (LightBurn -1)
    no_thick_title TEXT,
    sort INTEGER NOT NULL DEFAULT 0,
    extra_attrs TEXT NOT NULL DEFAULT '{}',
    notes TEXT NOT NULL DEFAULT '',       -- yours only, never exported
    updated_at TEXT);
CREATE TABLE IF NOT EXISTS cut_settings (
    id INTEGER PRIMARY KEY,
    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    type TEXT NOT NULL DEFAULT 'Cut', sort INTEGER NOT NULL DEFAULT 0,
    extra_attrs TEXT NOT NULL DEFAULT '{}',
    params TEXT NOT NULL DEFAULT '[]');   -- ordered [[name, value], ...]; other XML kept as {"node": ...}
CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY, at TEXT, label TEXT, snapshot TEXT);
"""


# ---------------- database ----------------
def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d:
        d.close()


def init_db():
    with sqlite3.connect(DB_PATH) as c:
        c.executescript(SCHEMA)


def get_setting(key, default=""):
    r = db().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def set_setting(key, value):
    db().execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, "" if value is None else str(value)))


def now():
    return datetime.now().isoformat(timespec="seconds")


# ---------------- library <-> python dicts ----------------
def load_library():
    """Whole library as nested dicts (what the browser shows)."""
    c = db()
    mats = []
    for m in c.execute("SELECT * FROM materials ORDER BY sort, id"):
        ents = []
        for e in c.execute("SELECT * FROM entries WHERE material_id=? ORDER BY sort, id", (m["id"],)):
            cuts = [{"id": s["id"], "type": s["type"], "extra_attrs": json.loads(s["extra_attrs"]),
                     "params": json.loads(s["params"])}
                    for s in c.execute("SELECT * FROM cut_settings WHERE entry_id=? ORDER BY sort, id", (e["id"],))]
            ents.append({"id": e["id"], "description": e["description"], "thickness": e["thickness"],
                         "no_thick_title": e["no_thick_title"], "notes": e["notes"],
                         "extra_attrs": json.loads(e["extra_attrs"]), "updated_at": e["updated_at"], "cuts": cuts})
        mats.append({"id": m["id"], "name": m["name"], "notes": m["notes"],
                     "extra_attrs": json.loads(m["extra_attrs"]), "entries": ents})
    return mats


def replace_library(mats):
    """Replace every material with `mats` (same shape as load_library, ids ignored)."""
    c = db()
    c.execute("DELETE FROM materials")
    for i, m in enumerate(mats):
        insert_material(m, i)


def insert_material(m, sort):
    c = db()
    mid = c.execute("INSERT INTO materials(name,sort,extra_attrs,notes) VALUES(?,?,?,?)",
                    (m["name"], sort, json.dumps(m.get("extra_attrs", {})), m.get("notes", ""))).lastrowid
    for j, e in enumerate(m.get("entries", [])):
        insert_entry(mid, e, j)
    return mid


def insert_entry(mid, e, sort):
    c = db()
    eid = c.execute(
        "INSERT INTO entries(material_id,description,thickness,no_thick_title,sort,extra_attrs,notes,updated_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (mid, e.get("description", ""), e.get("thickness"), e.get("no_thick_title"), sort,
         json.dumps(e.get("extra_attrs", {})), e.get("notes", ""), e.get("updated_at") or now())).lastrowid
    for k, s in enumerate(e.get("cuts", [])):
        c.execute("INSERT INTO cut_settings(entry_id,type,sort,extra_attrs,params) VALUES(?,?,?,?,?)",
                  (eid, s.get("type", "Cut"), k, json.dumps(s.get("extra_attrs", {})), json.dumps(s.get("params", []))))
    return eid


# ---------------- .clb (LightBurn XML) ----------------
def fmt_thick(t):
    return "-1.0000" if t is None else f"{float(t):.4f}"


def link_path(mname, e):
    return f"{mname}/{fmt_thick(e['thickness'])}/{e['description']}"


def export_xml():
    root = ET.Element("LightBurnLibrary", json.loads(get_setting("root_attrs", "{}")) or
                      {"DisplayName": get_setting("display_name", "Viking Creations")})
    for m in load_library():
        me = ET.SubElement(root, "Material", {"name": m["name"], **m["extra_attrs"]})
        for e in m["entries"]:
            attrs = {"Thickness": fmt_thick(e["thickness"])}
            if e["thickness"] is None and e["no_thick_title"]:
                attrs["NoThickTitle"] = e["no_thick_title"]
            attrs["Desc"] = e["description"]
            attrs.update(e["extra_attrs"])
            ee = ET.SubElement(me, "Entry", attrs)
            for s in e["cuts"]:
                se = ET.SubElement(ee, "CutSetting", {"type": s["type"], **s["extra_attrs"]})
                for p in s["params"]:
                    if isinstance(p, dict):          # non-standard XML kept verbatim
                        se.append(dict_to_el(p["node"]))
                    else:
                        k, v = p
                        if k == "LinkPath":
                            v = link_path(m["name"], e)
                        ET.SubElement(se, k, {"Value": str(v)})
    ET.indent(root, space="    ")
    body = ET.tostring(root, encoding="unicode").replace('" />', '"/>')
    return ('<?xml version="1.0" encoding="UTF-8"?>\n' + body + "\n").encode("utf-8")


def el_to_dict(el):
    return {"tag": el.tag, "attrs": dict(el.attrib), "text": (el.text or "").strip() or None,
            "children": [el_to_dict(c) for c in el]}


def dict_to_el(d):
    el = ET.Element(d["tag"], d.get("attrs", {}))
    if d.get("text"):
        el.text = d["text"]
    for c in d.get("children", []):
        el.append(dict_to_el(c))
    return el


def parse_clb(data):
    """.clb bytes -> (root attrs, materials list in load_library shape)."""
    root = ET.fromstring(data)
    if root.tag != "LightBurnLibrary":
        raise ValueError(f"Root element is <{root.tag}>, not <LightBurnLibrary>. Is this a LightBurn .clb file?")
    mats = []
    for m in root.findall("Material"):
        ma = dict(m.attrib)
        name = ma.pop("name", None) or ma.pop("Name", "") or "Unnamed"
        ents = []
        for e in m.findall("Entry"):
            ea = dict(e.attrib)
            t = ea.pop("Thickness", "-1")
            try:
                t = float(t)
            except ValueError:
                t = -1
            cuts = []
            for s in e.findall("CutSetting"):
                sa = dict(s.attrib)
                typ = sa.pop("type", "Cut")
                params = []
                for p in s:
                    if set(p.attrib) == {"Value"} and len(p) == 0 and not (p.text or "").strip():
                        params.append([p.tag, p.attrib["Value"]])
                    else:
                        params.append({"node": el_to_dict(p)})
                cuts.append({"type": typ, "extra_attrs": sa, "params": params})
            ents.append({"description": ea.pop("Desc", ""), "thickness": None if t < 0 else t,
                         "no_thick_title": ea.pop("NoThickTitle", None), "extra_attrs": ea, "cuts": cuts})
        mats.append({"name": name, "extra_attrs": ma, "entries": ents})
    return dict(root.attrib), mats


def thick_key(t):
    return None if t is None else round(float(t), 4)


def merge_library(incoming):
    """Add incoming materials/settings; a setting with the same material, thickness and
    description replaces its cut settings. Notes and everything else stay."""
    c = db()
    added = updated = 0
    for m in incoming:
        row = c.execute("SELECT id FROM materials WHERE lower(name)=lower(?)", (m["name"],)).fetchone()
        if not row:
            n = c.execute("SELECT COALESCE(MAX(sort),0)+1 FROM materials").fetchone()[0]
            insert_material(m, n)
            added += len(m["entries"])
            continue
        mid = row["id"]
        existing = {(thick_key(e["thickness"]), e["description"].lower()): e["id"]
                    for e in c.execute("SELECT * FROM entries WHERE material_id=?", (mid,))}
        for e in m["entries"]:
            eid = existing.get((thick_key(e["thickness"]), e["description"].lower()))
            if eid:
                c.execute("DELETE FROM cut_settings WHERE entry_id=?", (eid,))
                for k, s in enumerate(e["cuts"]):
                    c.execute("INSERT INTO cut_settings(entry_id,type,sort,extra_attrs,params) VALUES(?,?,?,?,?)",
                              (eid, s["type"], k, json.dumps(s["extra_attrs"]), json.dumps(s["params"])))
                c.execute("UPDATE entries SET updated_at=? WHERE id=?", (now(), eid))
                updated += 1
            else:
                n = c.execute("SELECT COALESCE(MAX(sort),0)+1 FROM entries WHERE material_id=?", (mid,)).fetchone()[0]
                insert_entry(mid, e, n)
                added += 1
    return added, updated


# ---------------- export file handling ----------------
def digest(b):
    return hashlib.sha1(b).hexdigest()


def snapshot_file(path):
    p = Path(path)
    if not p.exists():
        return None
    bdir = p.parent / f"{p.stem}_backups"
    bdir.mkdir(exist_ok=True)
    dest = bdir / f"{p.stem}_{datetime.now():%Y%m%d-%H%M%S}{p.suffix}"
    shutil.copy2(p, dest)
    for f in sorted(bdir.glob(f"{p.stem}_*{p.suffix}"))[:-BACKUPS_TO_KEEP]:
        f.unlink(missing_ok=True)
    return str(dest)


def atomic_write(path, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def file_status():
    path = get_setting("export_path")
    st = {"path": path, "auto": get_setting("auto_export", "1") == "1",
          "last_export": get_setting("last_export_at"), "external_change": False, "exists": False}
    if path and os.path.isfile(path):
        st["exists"] = True
        last = get_setting("last_export_hash")
        st["external_change"] = bool(last) and digest(Path(path).read_bytes()) != last
    return st


_last_snapshot = {}


def write_export(force_backup=False):
    path = get_setting("export_path")
    if not path:
        return None
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    data = export_xml()
    st = file_status()
    if st["exists"]:
        cur = Path(path).read_bytes()
        if digest(cur) == digest(data):
            set_setting("last_export_hash", digest(data))
            return None
        # back up: always if someone else changed it, otherwise at most every 5 minutes
        if st["external_change"] or force_backup or time.time() - _last_snapshot.get(path, 0) > 300:
            snapshot_file(path)
            _last_snapshot[path] = time.time()
    atomic_write(path, data)
    set_setting("last_export_hash", digest(data))
    set_setting("last_export_at", now())
    return path


# ---------------- history (undo) ----------------
def record(label):
    c = db()
    c.execute("INSERT INTO history(at,label,snapshot) VALUES(?,?,?)", (now(), label, json.dumps(load_library())))
    c.execute("DELETE FROM history WHERE id NOT IN (SELECT id FROM history ORDER BY id DESC LIMIT ?)",
              (HISTORY_TO_KEEP,))


def done(msg=None):
    """Commit, auto-export if on, and return the fresh state."""
    c = db()
    exported = None
    export_error = None
    if get_setting("auto_export", "1") == "1" and get_setting("export_path"):
        if file_status()["external_change"]:
            export_error = "external_change"
        else:
            try:
                exported = write_export()
            except OSError as e:
                export_error = str(e)
    c.commit()
    return jsonify({**state(), "message": msg, "exported": bool(exported), "export_error": export_error})


def state():
    c = db()
    return {"library": load_library(), "file": file_status(), "db": DB_PATH,
            "undo": [dict(r) for r in c.execute("SELECT id, at, label FROM history ORDER BY id DESC LIMIT 1")]}


def body():
    return request.get_json(silent=True) or {}


# ---------------- API ----------------
@app.get("/api/state")
def api_state():
    return jsonify(state())


@app.post("/api/materials")
def add_material():
    b = body()
    record(f"Add material {b.get('name')}")
    n = db().execute("SELECT COALESCE(MAX(sort),0)+1 FROM materials").fetchone()[0]
    insert_material({"name": b.get("name") or "New material"}, n)
    return done()


@app.patch("/api/materials/<int:mid>")
def edit_material(mid):
    b = body()
    record("Edit material")
    for k in ("name", "notes"):
        if k in b:
            db().execute(f"UPDATE materials SET {k}=? WHERE id=?", (b[k], mid))
    return done()


@app.delete("/api/materials/<int:mid>")
def delete_material(mid):
    record("Delete material")
    db().execute("DELETE FROM materials WHERE id=?", (mid,))
    return done()


@app.post("/api/materials/<int:mid>/duplicate")
def dup_material(mid):
    record("Duplicate material")
    m = next(x for x in load_library() if x["id"] == mid)
    m["name"] += " copy"
    db().execute("UPDATE materials SET sort=sort+1 WHERE sort > (SELECT sort FROM materials WHERE id=?)", (mid,))
    sort = db().execute("SELECT sort FROM materials WHERE id=?", (mid,)).fetchone()[0] + 1
    insert_material(m, sort)
    return done()


TEMPLATES = {
    "Cut": [["index", "0"], ["name", "C00"], ["minPower", "25"], ["maxPower", "30"], ["speed", "20"], ["numPasses", "1"]],
    "Scan": [["index", "0"], ["name", "C00"], ["minPower", "15"], ["maxPower", "20"], ["speed", "300"],
             ["numPasses", "1"], ["interval", "0.1"], ["bidir", "1"]],
    "Offset": [["index", "0"], ["name", "C00"], ["minPower", "15"], ["maxPower", "20"], ["speed", "300"],
               ["numPasses", "1"], ["interval", "0.1"]],
    "Image": [["index", "0"], ["name", "C00"], ["minPower", "8"], ["maxPower", "15"], ["speed", "300"],
              ["numPasses", "1"], ["interval", "0.0847"], ["dpi", "300"], ["ditherMode", "jarvis"]],
}


TYPE_ALIASES = {"line": "Cut", "cut": "Cut", "fill": "Scan", "scan": "Scan", "offset": "Offset",
                "offset fill": "Offset", "image": "Image"}


def normalize_type(typ):
    return TYPE_ALIASES.get(str(typ or "").strip().lower(), typ or "Cut")


def template_for(typ):
    typ = normalize_type(typ)
    # Prefer a real setting of this type from the library so LightBurn gets every value it expects.
    for m in load_library():
        for e in m["entries"]:
            for s in e["cuts"]:
                if s["type"] == typ:
                    return {"type": typ, "extra_attrs": s["extra_attrs"], "params": s["params"]}
    return {"type": typ, "extra_attrs": {}, "params": TEMPLATES.get(typ, TEMPLATES["Cut"])}


@app.post("/api/entries")
def add_entry():
    b = body()
    record("Add setting")
    mid = int(b["material_id"])
    n = db().execute("SELECT COALESCE(MAX(sort),0)+1 FROM entries WHERE material_id=?", (mid,)).fetchone()[0]
    t = b.get("thickness")
    eid = insert_entry(mid, {"description": b.get("description") or "New setting",
                             "thickness": None if t in (None, "") else float(t),
                             "cuts": [template_for(b.get("type") or "Cut")]}, n)
    return jsonify({**done().get_json(), "new_entry": eid})


@app.patch("/api/entries/<int:eid>")
def edit_entry(eid):
    b = body()
    record("Edit setting")
    c = db()
    if "thickness" in b:
        t = b["thickness"]
        c.execute("UPDATE entries SET thickness=? WHERE id=?", (None if t in (None, "") else float(t), eid))
    for k in ("description", "no_thick_title", "notes", "material_id"):
        if k in b:
            c.execute(f"UPDATE entries SET {k}=? WHERE id=?", (b[k], eid))
    if "cuts" in b:
        for s in b["cuts"]:
            c.execute("UPDATE cut_settings SET type=?, params=? WHERE id=? AND entry_id=?",
                      (s["type"], json.dumps(s["params"]), s["id"], eid))
    c.execute("UPDATE entries SET updated_at=? WHERE id=?", (now(), eid))
    return done()


@app.delete("/api/entries/<int:eid>")
def delete_entry(eid):
    record("Delete setting")
    db().execute("DELETE FROM entries WHERE id=?", (eid,))
    return done()


@app.post("/api/entries/<int:eid>/duplicate")
def dup_entry(eid):
    record("Duplicate setting")
    for m in load_library():
        for e in m["entries"]:
            if e["id"] == eid:
                e["description"] += " copy"
                e["updated_at"] = None
                n = db().execute("SELECT COALESCE(MAX(sort),0)+1 FROM entries WHERE material_id=?",
                                 (m["id"],)).fetchone()[0]
                new = insert_entry(m["id"], e, n)
                return jsonify({**done().get_json(), "new_entry": new})
    return jsonify(error="Not found"), 404


@app.post("/api/undo")
def undo():
    c = db()
    r = c.execute("SELECT * FROM history ORDER BY id DESC LIMIT 1").fetchone()
    if not r:
        return jsonify(error="Nothing to undo"), 400
    replace_library(json.loads(r["snapshot"]))
    c.execute("DELETE FROM history WHERE id=?", (r["id"],))
    return done(f"Undid: {r['label']}")


@app.post("/api/import")
def api_import():
    mode = request.form.get("mode") or body().get("mode") or "merge"
    f = request.files.get("file")
    try:
        if f:
            data = f.read()
        else:
            p = os.path.expanduser((request.form.get("path") or body().get("path") or get_setting("export_path")).strip().strip('"'))
            data = Path(p).read_bytes()
        root_attrs, mats = parse_clb(data)
    except (OSError, ET.ParseError, ValueError) as e:
        return jsonify(error=f"Couldn't import: {e}"), 400
    record("Import .clb")
    if mode == "replace":
        replace_library(mats)
        msg = f"Imported {sum(len(m['entries']) for m in mats)} settings (replaced the database)."
    else:
        a, u = merge_library(mats)
        msg = f"Imported: {a} new settings, {u} updated."
    if root_attrs and not get_setting("root_attrs"):
        set_setting("root_attrs", json.dumps(root_attrs))
    # Importing from the export file itself means the database now matches it.
    if not f and get_setting("export_path"):
        set_setting("last_export_hash", "")
    return done(msg)


@app.post("/api/export-settings")
def export_settings():
    b = body()
    if "path" in b:
        p = os.path.abspath(os.path.expanduser(b["path"].strip().strip('"'))) if b["path"].strip() else ""
        if p and not p.lower().endswith(".clb"):
            p += ".clb"
        if p != get_setting("export_path"):
            set_setting("export_path", p)
            set_setting("last_export_hash", "")
    if "auto" in b:
        set_setting("auto_export", "1" if b["auto"] else "0")
    return done()


@app.post("/api/export-now")
def export_now():
    if not get_setting("export_path"):
        return jsonify(error="Set an export file first."), 400
    try:
        write_export(force_backup=True)
    except OSError as e:
        return jsonify(error=f"Couldn't write the file: {e}"), 500
    db().commit()
    return jsonify({**state(), "message": "Exported to " + get_setting("export_path")})


@app.get("/api/download")
def download():
    return send_file(io.BytesIO(export_xml()), mimetype="application/xml", as_attachment=True,
                     download_name=f"{get_setting('display_name', 'Viking Creations')}.clb")


@app.get("/api/backup-db")
def backup_db():
    buf = io.BytesIO()
    src = db()
    dst = sqlite3.connect(":memory:")
    src.backup(dst)
    for line in dst.iterdump():
        buf.write((line + "\n").encode())
    return send_file(io.BytesIO(buf.getvalue()), mimetype="application/sql", as_attachment=True,
                     download_name=f"library_studio_{datetime.now():%Y%m%d}.sql")


@app.get("/")
def index():
    return render_template_string(PAGE)


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>Library Studio · Viking Creations</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#121418;--panel:#1b1f26;--card:#20252e;--line:#2e3542;--fg:#e8ebf0;--mut:#8d96a6;
  --acc:#ff7a1a;--ok:#3ecf8e;--bad:#ff5d5d;--warn:#ffc14d;
  --cut:#ff5d5d;--scan:#4aa8ff;--offset:#b67cff;--image:#3ecf8e;--other:#8d96a6}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,"Segoe UI",Roboto,sans-serif;height:100vh;display:flex;flex-direction:column}
input,select,button,textarea{font:inherit;color:var(--fg);background:#10131a;border:1px solid var(--line);border-radius:7px;padding:6px 9px}
textarea{width:100%;min-height:70px;resize:vertical}
input:focus,select:focus,textarea:focus{outline:1px solid var(--acc);border-color:var(--acc)}
button{cursor:pointer}button:hover{border-color:var(--acc)}
button.pri{background:var(--acc);border-color:var(--acc);color:#141414;font-weight:600}
button.ghost{background:none}
button.danger:hover{border-color:var(--bad);color:var(--bad)}
header{display:flex;align-items:center;gap:10px;padding:10px 16px;background:var(--panel);border-bottom:1px solid var(--line);flex-wrap:wrap}
header h1{font-size:16px;margin:0;white-space:nowrap}header h1 b{color:var(--acc)}
.sp{flex:1}
#sync{display:flex;align-items:center;gap:6px;color:var(--mut);font-size:13px;white-space:nowrap;cursor:pointer}
#sync .dot{width:9px;height:9px;border-radius:50%;background:var(--mut)}
#sync.ok .dot{background:var(--ok)}#sync.warn .dot{background:var(--warn)}#sync.err .dot{background:var(--bad)}
#banner{display:none;background:#2e2714;border-bottom:1px solid var(--warn);padding:8px 16px;gap:10px;align-items:center;flex-wrap:wrap}
#banner.on{display:flex}
.wrap{flex:1;display:flex;min-height:0}
aside{width:260px;border-right:1px solid var(--line);background:var(--panel);display:flex;flex-direction:column;min-height:0}
aside .top{padding:10px;display:flex;gap:6px}aside .top input{flex:1;min-width:0}
#mats{overflow:auto;flex:1;padding:4px 6px 12px}
.mat{display:flex;justify-content:space-between;align-items:center;padding:7px 10px;border-radius:7px;cursor:pointer}
.mat:hover{background:#252b35}.mat.sel{background:#2b2218;color:var(--acc)}
.mat small{color:var(--mut)}
main{flex:1;overflow:auto;padding:18px 22px 60px}
.mhead{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:6px}
.mhead input.title{font-size:20px;font-weight:700;background:none;border-color:transparent;padding:4px 6px;min-width:260px}
.mhead input.title:hover{border-color:var(--line)}
.chips{display:flex;gap:6px;margin:8px 0 14px;flex-wrap:wrap}
.chip{padding:3px 10px;border-radius:20px;border:1px solid var(--line);cursor:pointer;font-size:12px;color:var(--mut);user-select:none}
.chip.on{color:var(--fg);border-color:var(--acc)}
h3.thick{font-size:13px;color:var(--mut);font-weight:600;margin:18px 0 8px;text-transform:uppercase;letter-spacing:.04em}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;cursor:pointer;border-left:4px solid var(--other)}
.card:hover{border-color:var(--acc)}
.card .t{display:flex;justify-content:space-between;gap:8px;align-items:start}
.card .name{font-weight:600}
.badge{font-size:11px;padding:1px 8px;border-radius:10px;background:#2a303b;white-space:nowrap}
.stat{display:flex;justify-content:space-between;font-size:12px;color:var(--mut);margin-top:8px}
.stat b{color:var(--fg);font-weight:600}
.bar{height:7px;background:#11151b;border-radius:4px;margin-top:4px;position:relative;overflow:hidden}
.bar i{position:absolute;top:0;bottom:0;border-radius:4px}
.meta{display:flex;gap:12px;flex-wrap:wrap;margin-top:9px;font-size:12px;color:var(--mut)}
.meta b{color:var(--fg)}
.note{margin-top:8px;font-size:12px;color:var(--mut);font-style:italic;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.empty{color:var(--mut);padding:50px;text-align:center;border:1px dashed var(--line);border-radius:12px;margin-top:20px;line-height:2}
.panel{position:fixed;top:0;right:0;bottom:0;width:min(520px,100%);background:var(--panel);border-left:1px solid var(--line);transform:translateX(100%);transition:transform .18s;z-index:20;display:flex;flex-direction:column}
.panel.open{transform:none}
.panel .dh{padding:14px 16px;border-bottom:1px solid var(--line);display:flex;gap:8px;align-items:center}
.panel .dh h2{font-size:16px;margin:0;flex:1}
.panel .db{overflow:auto;padding:14px 16px 40px;flex:1}
.fgrid{display:grid;grid-template-columns:1fr 1fr;gap:10px 12px}
label{display:flex;flex-direction:column;font-size:11px;color:var(--mut);gap:3px}
label.full,.fgrid .full{grid-column:1/-1}
label.inline{flex-direction:row;align-items:center;gap:8px;font-size:13px;color:var(--fg)}
.fgrid input,.fgrid select{width:100%}
.sec{font-size:12px;text-transform:uppercase;letter-spacing:.05em;color:var(--mut);margin:18px 0 8px;display:flex;align-items:center;gap:8px}
.sec:after{content:"";flex:1;border-top:1px solid var(--line)}
details.adv summary{cursor:pointer;color:var(--mut);font-size:12px;margin:16px 0 8px}
.dfoot{padding:12px 16px;border-top:1px solid var(--line);display:flex;gap:8px;flex-wrap:wrap}
#scrim{position:fixed;inset:0;background:#0007;z-index:15;display:none}#scrim.on{display:block}
#toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:#2b2218;border:1px solid var(--acc);padding:9px 16px;border-radius:9px;display:none;z-index:30;max-width:80vw}
.hint{color:var(--mut);font-size:12px}
.subs{display:flex;gap:6px;margin:6px 0 2px;flex-wrap:wrap}
.subs button.on{border-color:var(--acc);color:var(--acc)}
.box{border:1px solid var(--line);border-radius:10px;padding:12px;margin-bottom:12px}
.box h4{margin:0 0 8px;font-size:14px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:8px}
.switch{display:inline-flex;flex-direction:row;align-self:flex-start;align-items:center;gap:10px;cursor:pointer;user-select:none;font-size:13px;color:var(--fg);padding:4px 0}
.switch input{display:none}
.switch .track{width:40px;height:22px;border-radius:11px;background:#3a414e;position:relative;transition:background .15s;flex:none}
.switch .track:after{content:"";position:absolute;top:3px;left:3px;width:16px;height:16px;border-radius:50%;background:#fff;transition:left .15s}
.switch input:checked+.track{background:var(--ok)}
.switch input:checked+.track:after{left:21px}
.switch .st{color:var(--mut);font-size:12px;min-width:22px}
.switch input:checked~.st{color:var(--ok)}
.modes{display:grid;grid-template-columns:repeat(4,1fr);gap:6px}
.modes button{padding:9px 4px;border-left:4px solid var(--c);font-weight:600}
.modes button.on{background:#2b2218;border-color:var(--c);color:var(--fg);box-shadow:inset 0 0 0 1px var(--c)}
#newMat{display:none;padding:0 10px 10px;gap:6px}#newMat.on{display:flex}#newMat input{flex:1;min-width:0}
</style></head><body>
<header>
  <h1><b>Viking</b> Library Studio</h1>
  <span class="sp"></span>
  <button id="undoBtn" class="ghost" title="Undo (Ctrl/⌘+Z)">↶ Undo</button>
  <button id="dlBtn" class="ghost" title="Download a .clb built from the database">Download .clb</button>
  <button id="fileBtn">LightBurn file…</button>
  <span id="sync" title="LightBurn file settings"><span class="dot"></span><span id="syncTxt">…</span></span>
</header>
<div id="banner"><span id="bannerTxt"></span><span class="sp"></span>
  <button id="bImport">Import those changes</button><button id="bOverwrite" class="danger">Overwrite with database</button></div>
<div class="wrap">
  <aside>
    <div class="top"><input id="q" placeholder="Search materials & settings"><button id="addMat" title="Add material">+</button></div>
    <div id="newMat"><input id="newMatName" placeholder="New material name"><button class="pri" id="newMatOk">Add</button></div>
    <div id="mats"></div>
  </aside>
  <main id="main"></main>
</div>
<div id="scrim"></div>
<div id="drawer" class="panel"><div class="dh"><h2 id="dTitle"></h2><button class="ghost" data-close>✕</button></div>
  <div class="db" id="dBody"></div><div class="dfoot" id="dFoot"></div></div>
<div id="filePanel" class="panel"><div class="dh"><h2>LightBurn file</h2><button class="ghost" data-close>✕</button></div>
  <div class="db" id="fBody"></div></div>
<div id="addPanel" class="panel"><div class="dh"><h2>New setting</h2><button class="ghost" data-close>✕</button></div>
  <div class="db" id="aBody"></div><div class="dfoot" id="aFoot"></div></div>
<div id="toast"></div>
<script>
let S=null, selMat=null, typeFilter=new Set(), openEntry=null, openSub=0;
const $=s=>document.querySelector(s);
function el(tag,props={},...kids){const e=document.createElement(tag);
  for(const[k,v]of Object.entries(props||{})){if(k==="class")e.className=v;else if(k==="style")e.style.cssText=v;
    else if(k.startsWith("on"))e.addEventListener(k.slice(2),v);else e[k]=v}
  kids.flat().forEach(k=>k!=null&&e.append(k));return e}
function toast(t,ms=4000){const x=$("#toast");x.textContent=t;x.style.display="block";clearTimeout(x._t);x._t=setTimeout(()=>x.style.display="none",ms)}
async function call(method,url,body,isForm){
  const r=await fetch(url,{method,headers:isForm?{}:{"Content-Type":"application/json"},body:isForm?body:body?JSON.stringify(body):undefined});
  const j=await r.json();if(!r.ok){toast(j.error||r.statusText,6000);throw new Error(j.error)}
  apply(j);if(j.message)toast(j.message);
  if(j.export_error&&j.export_error!=="external_change")toast("Saved to database, but the LightBurn file couldn't be written: "+j.export_error,8000);
  return j}
function apply(j){S=j;
  if(selMat==null||!S.library.find(m=>m.id===selMat))selMat=S.library[0]?.id??null;
  render();if(openEntry)drawDrawer();if($("#filePanel").classList.contains("open"))drawFile()}

// ---- helpers ----
const TYPES={Cut:["Line","--cut"],Scan:["Fill","--scan"],Offset:["Offset Fill","--offset"],Image:["Image","--image"]};
const typeLabel=t=>(TYPES[t]||[t||"Other"])[0];
const typeColor=t=>`var(${(TYPES[t]||[0,"--other"])[1]})`;
const P=(cs,k)=>{const p=cs&&cs.params.find(x=>Array.isArray(x)&&x[0]===k);return p?p[1]:undefined};
function setP(cs,k,v){const i=cs.params.findIndex(x=>Array.isArray(x)&&x[0]===k);
  if(v===""||v==null){if(i>=0)cs.params.splice(i,1)}else if(i>=0)cs.params[i][1]=String(v);else cs.params.push([k,String(v)])}
const num=v=>v===undefined||v===""?null:+v;
const fmt=(v,d=1)=>v==null||isNaN(v)?"–":String(+(+v).toFixed(d));
const thickLabel=e=>e.thickness==null?(e.no_thick_title||"No thickness"):`${+(+e.thickness).toFixed(3)} mm`;
const mat=()=>S.library.find(m=>m.id===selMat);
const findEntry=id=>{for(const m of S.library)for(const e of m.entries)if(e.id===id)return[m,e];return[]};
const FIELDS=[
 ["Power & speed",[["maxPower","Max power","%"],["minPower","Min power","%"],["speed","Speed","mm/s"],["numPasses","Passes",""]]],
 ["Fill / image",[["interval","Line interval","mm"],["dpi","DPI",""],["angle","Scan angle","°"],["crossHatch","Cross-hatch",""],["bidir","Bi-directional",""],["overscan","Overscan","mm"],["overscanPercent","Overscan","%"],["ditherMode","Dither mode",""]]],
 ["Cut extras",[["tabsEnabled","Tabs",""],["tabSize","Tab size","mm"],["kerf","Kerf offset","mm"],["perforate","Perforate",""]]],
 ["Air & Z",[["airAssist","Air assist",""],["zOffset","Z offset","mm"],["zPerPass","Z step / pass","mm"],["frequency","Frequency","Hz"]]]];
// On/off values LightBurn stores as 0/1 (or True/False). Shown as toggle switches.
const BOOLS=new Set(["crossHatch","bidir","tabsEnabled","perforate","airAssist","enableLaser1","enableLaser2","doOutput","hide",
  "floodFill","useBorder","negative","flipX","flipY","overcut","rampOuter","rampEnabled","enableZStep","enablePowerScale",
  "autoRotate","tabsUseCount","useMultiPass","enableMulti","dotMode","halftoneEnabled","constPower","scanOpt","rampInner","skipEvery"]);
const isTrue=v=>/^(1|true|yes|on)$/i.test(String(v??"").trim());
const looksBool=(k,v)=>BOOLS.has(k)||(/^(enable|use|is|do|has)[A-Z]|Enabled$/.test(k)&&/^(0|1|true|false)$/i.test(String(v??"")));
function toggle(on,onchange,text){const i=el("input",{type:"checkbox",checked:on,onchange:ev=>{st.textContent=ev.target.checked?"On":"Off";onchange(ev.target.checked)}});
  const st=el("span",{class:"st",textContent:on?"On":"Off"});return el("label",{class:"switch"},i,el("span",{class:"track"}),text?el("span",{},text):null,st)}
function boolOut(old,on){return /^(true|false)$/i.test(String(old??""))?(on?(old[0]==="T"?"True":"true"):(old[0]==="T"?"False":"false")):(on?"1":"0")}
function field(cs,k,label,unit,save){
  const v=P(cs,k);
  if(looksBool(k,v))return el("label",{},label,toggle(isTrue(v),on=>{setP(cs,k,boolOut(v,on));save()}));
  return el("label",{},label+(unit?` (${unit})`:""),inp(v,val=>{setP(cs,k,val);save()}))}
function modePicker(cur,onpick){return el("div",{class:"modes"},Object.keys(TYPES).map(t=>el("button",{type:"button",class:t===cur?"on":"",style:`--c:${typeColor(t)}`,textContent:typeLabel(t),
  onclick:ev=>{ev.currentTarget.parentNode.querySelectorAll("button").forEach(b=>b.classList.remove("on"));ev.currentTarget.classList.add("on");onpick(t)}})))}
const KNOWN=new Set(FIELDS.flatMap(([,f])=>f.map(x=>x[0])).concat(["index","name","LinkPath","priority"]));

// ---- status ----
function renderSync(){
  const f=S.file;let t,c;
  if(!f.path){t="No LightBurn file set";c="warn"}
  else if(f.external_change){t="LightBurn file changed outside the app";c="warn"}
  else if(!f.auto){t="Auto-export off";c="warn"}
  else{t="LightBurn file up to date"+(f.last_export?" · "+new Date(f.last_export).toLocaleTimeString([],{hour:"numeric",minute:"2-digit"}):"");c="ok"}
  $("#syncTxt").textContent=t;$("#sync").className=c;
  $("#banner").classList.toggle("on",!!f.external_change);
  $("#bannerTxt").textContent=f.external_change?`${f.path.split(/[\\/]/).pop()} was changed outside Library Studio (maybe saved from LightBurn), so auto-export is paused to protect it.`:"";
  $("#undoBtn").disabled=!S.undo.length;$("#undoBtn").title=S.undo.length?"Undo: "+S.undo[0].label:"Nothing to undo"}

// ---- render ----
function render(){renderSync();renderMats();renderMain()}
const hit=(o,q)=>!q||JSON.stringify(o).toLowerCase().includes(q);
function renderMats(){const box=$("#mats");box.innerHTML="";const q=$("#q").value.trim().toLowerCase();
  S.library.forEach(m=>{if(!hit(m,q))return;
    box.append(el("div",{class:"mat"+(m.id===selMat?" sel":""),onclick:()=>{selMat=m.id;render()}},
      el("span",{textContent:m.name||"(unnamed)"}),el("small",{textContent:m.entries.length})))});
  if(!S.library.length)box.append(el("div",{class:"hint",style:"padding:10px",textContent:"No materials yet."}))}
function card(m,e){
  const cs=e.cuts[0];const t=cs?.type;
  const mx=num(P(cs,"maxPower")),mn=num(P(cs,"minPower")),sp=num(P(cs,"speed")),ps=num(P(cs,"numPasses"));
  return el("div",{class:"card",style:`border-left-color:${typeColor(t)}`,onclick:()=>openDrawer(e.id)},
    el("div",{class:"t"},el("span",{class:"name",textContent:e.description||"(no description)"}),
      el("span",{class:"badge",style:`color:${typeColor(t)}`,textContent:typeLabel(t)+(e.cuts.length>1?` +${e.cuts.length-1}`:"")})),
    el("div",{class:"stat"},el("span",{},"Power"),el("b",{textContent:mn!=null&&mn!==mx?`${fmt(mn)}–${fmt(mx)}%`:`${fmt(mx)}%`})),
    el("div",{class:"bar"},el("i",{style:`width:${Math.min(100,mx||0)}%;background:${typeColor(t)};opacity:.35`}),
      mn!=null?el("i",{style:`width:${Math.min(100,mn)}%;background:${typeColor(t)}`}):null),
    el("div",{class:"stat"},el("span",{},"Speed"),el("span",{},el("b",{textContent:fmt(sp)})," mm/s")),
    el("div",{class:"bar"},el("i",{style:`width:${Math.min(100,Math.sqrt((sp||0)/500)*100)}%;background:#c9d1dc;opacity:.55`})),
    el("div",{class:"meta"},
      ps&&ps!==1?el("span",{},"Passes ",el("b",{textContent:fmt(ps,0)})):null,
      P(cs,"interval")!==undefined&&t!=="Cut"?el("span",{},"Interval ",el("b",{textContent:fmt(P(cs,"interval"),4)+" mm"})):null,
      P(cs,"dpi")!==undefined&&t==="Image"?el("span",{},"DPI ",el("b",{textContent:P(cs,"dpi")})):null),
    e.notes?el("div",{class:"note",textContent:"📝 "+e.notes}):null)}
function renderMain(){const main=$("#main");main.innerHTML="";
  if(!S.library.length){main.append(el("div",{class:"empty"},"Your library is empty.",el("br"),
    el("button",{class:"pri",textContent:"Add a material",onclick:addMaterial})," or ",
    el("button",{textContent:"Import an existing .clb",onclick:openFile})));return}
  const m=mat();if(!m)return;
  main.append(el("div",{class:"mhead"},
    el("input",{class:"title",value:m.name,title:"Rename material",onchange:ev=>call("PATCH",`/api/materials/${m.id}`,{name:ev.target.value})}),
    el("span",{class:"sp"}),
    el("button",{class:"pri",textContent:"+ Setting",onclick:()=>addEntry(m)}),
    el("button",{textContent:"Duplicate material",onclick:()=>call("POST",`/api/materials/${m.id}/duplicate`)}),
    el("button",{class:"danger",textContent:"Delete material",onclick:()=>{if(confirm(`Delete "${m.name}" and its ${m.entries.length} settings? (Undo can bring it back.)`))call("DELETE",`/api/materials/${m.id}`)}})));
  const types=[...new Set(m.entries.map(e=>e.cuts[0]?.type))];
  if(types.length>1)main.append(el("div",{class:"chips"},types.map(t=>el("span",{class:"chip"+(typeFilter.has(t)?" on":""),
    textContent:typeLabel(t),style:`border-left:3px solid ${typeColor(t)}`,onclick:()=>{typeFilter.has(t)?typeFilter.delete(t):typeFilter.add(t);renderMain()}}))));
  const q=$("#q").value.trim().toLowerCase();
  const shown=m.entries.filter(e=>(!typeFilter.size||typeFilter.has(e.cuts[0]?.type))&&(m.name.toLowerCase().includes(q)||hit(e,q)));
  if(!shown.length){main.append(el("div",{class:"empty",textContent:m.entries.length?"No settings match the filter.":"No settings for this material yet. Click + Setting."}));return}
  const groups=new Map();shown.forEach(e=>{const k=e.thickness==null?-1:+e.thickness;if(!groups.has(k))groups.set(k,[]);groups.get(k).push(e)});
  [...groups.keys()].sort((a,b)=>a-b).forEach(k=>{main.append(el("h3",{class:"thick",textContent:thickLabel(groups.get(k)[0])}),
    el("div",{class:"grid"},groups.get(k).map(e=>card(m,e))))})}

// ---- setting drawer ----
function showPanel(id){document.querySelectorAll(".panel").forEach(p=>p.classList.toggle("open",p.id===id));$("#scrim").classList.toggle("on",!!id)}
function closePanels(){openEntry=null;showPanel(null)}
document.querySelectorAll("[data-close]").forEach(b=>b.onclick=closePanels);$("#scrim").onclick=closePanels;
function openDrawer(id,sub=0){openEntry=id;openSub=sub;showPanel("drawer");drawDrawer()}
function inp(val,on,type="text",ph=""){return el("input",{type,value:val??"",step:"any",placeholder:ph,onchange:ev=>on&&on(ev.target.value)})}
function drawDrawer(){
  const [m,e]=findEntry(openEntry);if(!e)return closePanels();
  const db=$("#dBody");db.innerHTML="";
  const patch=b=>call("PATCH",`/api/entries/${e.id}`,b);
  const saveCuts=()=>patch({cuts:e.cuts});
  $("#dTitle").textContent=`${m.name} · ${e.description||"Setting"}`;
  db.append(el("div",{class:"fgrid"},
    el("label",{class:"full"},"Description",inp(e.description,v=>patch({description:v}))),
    el("label",{},"Thickness (mm, blank = none)",inp(e.thickness==null?"":+(+e.thickness).toFixed(4),v=>patch({thickness:v}),"number")),
    e.thickness==null?el("label",{},"Title when no thickness",inp(e.no_thick_title,v=>patch({no_thick_title:v||null}))):el("span"),
    el("label",{class:"full"},"Material",(()=>el("select",{onchange:ev=>patch({material_id:+ev.target.value}).then(()=>{selMat=+ev.target.value;render()})},
      S.library.map(x=>el("option",{value:x.id,textContent:x.name,selected:x.id===m.id}))))())));
  if(e.cuts.length>1)db.append(el("div",{class:"subs"},e.cuts.map((c,i)=>el("button",{class:i===openSub?"on":"",textContent:`${i+1}. ${typeLabel(c.type)}`,onclick:()=>{openSub=i;drawDrawer()}}))));
  const cs=e.cuts[openSub]||e.cuts[0];
  if(cs){
    db.append(el("div",{class:"sec",textContent:"Mode"}),modePicker(cs.type,t=>{cs.type=t;saveCuts()}),
      el("div",{class:"fgrid",style:"margin-top:10px"},el("label",{},"Layer name",inp(P(cs,"name"),v=>{setP(cs,"name",v);saveCuts()}))));
    FIELDS.forEach(([title,fs])=>{
      const vis=fs.filter(([k])=>P(cs,k)!==undefined||title==="Power & speed"||(title==="Fill / image"&&cs.type!=="Cut"&&["interval","angle","bidir","crossHatch"].includes(k))||(title==="Fill / image"&&cs.type==="Image"&&["dpi","ditherMode"].includes(k)));
      if(!vis.length)return;
      db.append(el("div",{class:"sec",textContent:title}),el("div",{class:"fgrid"},vis.map(([k,l,u])=>field(cs,k,l,u,saveCuts))))});
    const others=cs.params.filter(p=>Array.isArray(p)&&!KNOWN.has(p[0]));
    const k=el("input",{placeholder:"Value name, e.g. airAssist"}),v=el("input",{placeholder:"Value",style:"width:110px"});
    db.append(el("details",{class:"adv"},el("summary",{textContent:`All other LightBurn values (${others.length})`}),
      el("div",{class:"fgrid"},others.map(p=>field(cs,p[0],p[0],"",saveCuts))),
      el("div",{class:"row"},k,v,el("button",{textContent:"Add",onclick:()=>{if(k.value.trim()){setP(cs,k.value.trim(),v.value);saveCuts()}}}))));
  }
  db.append(el("div",{class:"sec",textContent:"Notes (kept in the database, not exported)"}),
    el("textarea",{value:e.notes||"",placeholder:"Test results, wood batch, air assist, what to try next…",onchange:ev=>patch({notes:ev.target.value})}),
    e.updated_at?el("div",{class:"hint",style:"margin-top:6px",textContent:"Last changed "+new Date(e.updated_at).toLocaleString()}):null);
  const f=$("#dFoot");f.innerHTML="";
  f.append(el("button",{textContent:"Duplicate",onclick:async()=>{const j=await call("POST",`/api/entries/${e.id}/duplicate`);openDrawer(j.new_entry)}}),
    el("span",{class:"sp"}),
    el("button",{class:"danger",textContent:"Delete setting",onclick:()=>{if(confirm(`Delete "${e.description}"?`)){closePanels();call("DELETE",`/api/entries/${e.id}`)}}}),
    el("button",{class:"pri",textContent:"Done",onclick:closePanels}))}

// ---- add ----
function addMaterial(){$("#newMat").classList.add("on");$("#newMatName").focus()}
async function createMaterial(){const n=$("#newMatName").value.trim();if(!n)return $("#newMatName").focus();
  await call("POST","/api/materials",{name:n});$("#newMatName").value="";$("#newMat").classList.remove("on");selMat=S.library[S.library.length-1].id;render()}
$("#newMatOk").onclick=createMaterial;
$("#newMatName").addEventListener("keydown",ev=>{if(ev.key==="Enter")createMaterial();if(ev.key==="Escape")$("#newMat").classList.remove("on")});
let lastThick="3";
function addEntry(m){
  const f={material_id:m.id,description:"",type:"Cut",thickness:lastThick};
  showPanel("addPanel");const b=$("#aBody");b.innerHTML="";
  const desc=el("input",{placeholder:"e.g. Cut through, Dark engrave, Photo",oninput:ev=>f.description=ev.target.value,
    onkeydown:ev=>{if(ev.key==="Enter")create()}});
  const th=el("input",{type:"number",step:"any",value:f.thickness,oninput:ev=>f.thickness=ev.target.value});
  const thLabel=el("label",{},"Thickness (mm)",th);
  b.append(el("div",{class:"fgrid"},
    el("label",{class:"full"},"Material",el("select",{onchange:ev=>f.material_id=+ev.target.value},
      S.library.map(x=>el("option",{value:x.id,textContent:x.name,selected:x.id===m.id})))),
    el("label",{class:"full"},"Description",desc)),
    el("div",{class:"sec",textContent:"Mode"}),modePicker(f.type,t=>f.type=t),
    el("div",{class:"sec",textContent:"Thickness"}),
    el("div",{class:"fgrid"},thLabel,el("label",{},"Applies to any thickness",toggle(f.thickness==="",on=>{th.disabled=on;thLabel.style.opacity=on?.4:1;f.thickness=on?"":th.value}))),
    el("div",{class:"hint",style:"margin-top:14px",textContent:"Starting values are copied from an existing setting of the same mode, so you only change what's different."}));
  if(f.thickness===""){th.disabled=true;thLabel.style.opacity=.4}
  async function create(){
    if(!f.description.trim()){desc.focus();desc.style.borderColor="var(--bad)";return}
    lastThick=f.thickness;const j=await call("POST","/api/entries",{...f,thickness:String(f.thickness).trim()});
    selMat=f.material_id;render();openDrawer(j.new_entry)}
  const fo=$("#aFoot");fo.innerHTML="";
  fo.append(el("span",{class:"sp"}),el("button",{textContent:"Cancel",onclick:closePanels}),el("button",{class:"pri",textContent:"Create setting",onclick:create}));
  setTimeout(()=>desc.focus(),200)}
$("#addMat").onclick=addMaterial;

// ---- LightBurn file panel ----
function openFile(){showPanel("filePanel");drawFile()}
function drawFile(){const f=S.file,b=$("#fBody");b.innerHTML="";
  const pathIn=inp(f.path,null,"text","e.g. C:\\Users\\Steve\\Documents\\LightBurn\\Viking.clb");pathIn.style.width="100%";
  b.append(
    el("div",{class:"box"},el("h4",{textContent:"Export file"}),
      el("div",{class:"hint",textContent:"The .clb LightBurn loads. Library Studio writes it from the database."}),
      el("div",{class:"row"},pathIn,window.pywebview?.api?el("button",{textContent:"Choose…",onclick:async()=>{
        const p=await window.pywebview.api.choose_export_path(pathIn.value);if(p){pathIn.value=p;call("POST","/api/export-settings",{path:p})}}}):null),
      el("div",{class:"row"},el("button",{class:"pri",textContent:"Save path",onclick:()=>call("POST","/api/export-settings",{path:pathIn.value})}),
        el("button",{textContent:"Export now",disabled:!f.path,onclick:()=>call("POST","/api/export-now")})),
      el("label",{class:"inline",style:"margin-top:10px"},el("input",{type:"checkbox",checked:f.auto,onchange:ev=>call("POST","/api/export-settings",{auto:ev.target.checked})}),
        "Auto-export after every change"),
      f.path?el("div",{class:"hint",style:"margin-top:8px",textContent:(f.exists?"File exists. ":"File will be created on the next export. ")+(f.last_export?"Last export "+new Date(f.last_export).toLocaleString()+".":"")}):null,
      el("div",{class:"hint",style:"margin-top:8px",textContent:"Backups of the old file go in a _backups folder beside it before it's overwritten."})),
    el("div",{class:"box"},el("h4",{textContent:"Import a .clb into the database"}),
      el("div",{class:"hint",textContent:"Use this once to bring in your existing library, or to pull in a library someone shared. Merge adds new settings and updates ones with the same material, thickness and description; notes are kept."}),
      (()=>{const fi=el("input",{type:"file",accept:".clb,.xml"});const mode=el("select",{},el("option",{value:"merge",textContent:"Merge into database"}),el("option",{value:"replace",textContent:"Replace whole database"}));
        return el("div",{},el("div",{class:"row"},fi),el("div",{class:"row"},mode,el("button",{textContent:"Import file",onclick:()=>{
          if(!fi.files[0])return toast("Choose a .clb file first");
          if(mode.value==="replace"&&!confirm("Replace everything in the database with this file? (Undo can reverse it.)"))return;
          const fd=new FormData();fd.append("file",fi.files[0]);fd.append("mode",mode.value);call("POST","/api/import",fd,true)}}),
          f.exists?el("button",{textContent:"Import from export file",onclick:()=>{if(mode.value!=="replace"||confirm("Replace everything in the database with the export file?"))call("POST","/api/import",{mode:mode.value})}}):null))})()),
    el("div",{class:"box"},el("h4",{textContent:"Database"}),
      el("div",{class:"hint",textContent:S.db}),
      el("div",{class:"row"},el("a",{href:"/api/backup-db"},el("button",{textContent:"Download database backup (.sql)"})),
        window.pywebview?.api?el("button",{textContent:"Show in Finder",onclick:()=>window.pywebview.api.reveal(S.db)}):null)))}
window.addEventListener("pywebviewready",()=>{if($("#filePanel").classList.contains("open"))drawFile()});
$("#fileBtn").onclick=openFile;$("#sync").onclick=openFile;

// ---- wiring ----
$("#bImport").onclick=()=>call("POST","/api/import",{mode:"merge"});
$("#bOverwrite").onclick=()=>{if(confirm("Overwrite the LightBurn file with the database? A backup of the current file is kept."))call("POST","/api/export-now")};
$("#undoBtn").onclick=()=>call("POST","/api/undo");
$("#dlBtn").onclick=()=>location.href="/api/download";
$("#q").oninput=()=>{renderMats();renderMain()};
window.addEventListener("keydown",ev=>{
  if((ev.ctrlKey||ev.metaKey)&&ev.key.toLowerCase()==="z"&&!ev.shiftKey&&!["INPUT","SELECT","TEXTAREA"].includes(document.activeElement.tagName)){ev.preventDefault();if(S.undo.length)call("POST","/api/undo")}
  if(ev.key==="Escape")closePanels()});
fetch("/api/state").then(r=>r.json()).then(j=>{apply(j);if(!j.file.path&&!j.library.length)openFile()});
setInterval(async()=>{if(!S?.file.path)return;const j=await (await fetch("/api/state")).json();
  if(j.file.external_change!==S.file.external_change||j.file.exists!==S.file.exists){S.file=j.file;renderSync()}},5000);
</script></body></html>
"""

init_db()

if __name__ == "__main__":
    print(f"Library Studio running at http://127.0.0.1:{ARGS.port}  (Ctrl+C to stop)")
    print(f"Database: {DB_PATH}")
    app.run(host="127.0.0.1", port=ARGS.port, debug=False)
