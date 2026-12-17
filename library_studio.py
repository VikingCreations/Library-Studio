#!/usr/bin/env python3
"""Viking Creations - LightBurn Library Studio

A visual, browser-based view of a LightBurn material library (.clb) that keeps
the .clb file itself up to date. Every change you make in the browser is
written straight back to the file LightBurn reads.

Run:   pip install flask
       python library_studio.py ["path/to/YourLibrary.clb"]
Open:  http://127.0.0.1:5057   (only reachable from this computer)

How the file is kept in sync
  * Edits auto-save to the .clb about half a second after you stop typing.
  * Writes are atomic (temp file + rename), so LightBurn never sees half a file.
  * Before the first write of a session, and then at most every 5 minutes, a
    snapshot goes in a "<library>_backups" folder next to the file (last 30 kept).
  * The app watches the file. If LightBurn (or anything else) changes it, the
    page reloads the new version, and it never overwrites a newer file on disk.
  * The XML is round-tripped generically: tags and attributes this app does not
    know about are kept exactly as they were.
"""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

from flask import Flask, jsonify, render_template_string, request

app = Flask(__name__)
app.json.sort_keys = False
PORT = 5057
PREFS = Path.home() / ".lightburn_library_studio.json"
BACKUP_EVERY_SECONDS = 300
BACKUPS_TO_KEEP = 30
_last_backup = {}  # path -> time of last snapshot


# ---------- XML <-> JSON (lossless for tags, attributes, text) ----------
def el_to_dict(el):
    return {
        "tag": el.tag,
        "attrs": dict(el.attrib),
        "text": (el.text or "").strip() or None,
        "children": [el_to_dict(c) for c in el],
    }


def dict_to_el(d):
    el = ET.Element(d["tag"], {k: str(v) for k, v in d.get("attrs", {}).items()})
    if d.get("text"):
        el.text = d["text"]
    for c in d.get("children", []):
        el.append(dict_to_el(c))
    return el


def to_xml_bytes(tree):
    root = dict_to_el(tree)
    ET.indent(root, space="    ")
    # LightBurn writes self-closing tags as <tag Value="x"/> (no space before "/>").
    body = ET.tostring(root, encoding="unicode").replace('" />', '"/>')
    return ('<?xml version="1.0" encoding="UTF-8"?>\n' + body + "\n").encode("utf-8")


def digest(data):
    return hashlib.sha1(data).hexdigest()


def read_file(path):
    with open(path, "rb") as f:
        data = f.read()
    return data, digest(data)


# ---------- prefs / discovery ----------
def load_prefs():
    try:
        return json.loads(PREFS.read_text())
    except (OSError, ValueError):
        return {}


def save_prefs(**kw):
    p = load_prefs()
    p.update(kw)
    try:
        PREFS.write_text(json.dumps(p, indent=2))
    except OSError:
        pass


def find_libraries():
    home = Path.home()
    dirs = [home / "Documents/LightBurn", home / "Documents", home / "Desktop",
            home / "Downloads", home / "Library/Application Support/LightBurn",
            home / "AppData/Local/LightBurn", home / "AppData/Roaming/LightBurn",
            home / "OneDrive/Documents", home / ".config/LightBurn"]
    found = set()
    for d in dirs:
        if not d.is_dir():
            continue
        for root, sub, files in os.walk(d):
            if root[len(str(d)):].count(os.sep) >= 3:
                sub[:] = []
            sub[:] = [s for s in sub if not s.endswith("_backups")]
            found.update(str(Path(root) / f) for f in files if f.lower().endswith(".clb"))
    return sorted(found)


def clean_path(p):
    return os.path.abspath(os.path.expanduser((p or "").strip().strip('"').strip("'")))


# ---------- backups + atomic write ----------
def snapshot(path, force=False):
    now = time.time()
    if not os.path.exists(path):
        return None
    if not force and now - _last_backup.get(path, 0) < BACKUP_EVERY_SECONDS:
        return None
    p = Path(path)
    bdir = p.parent / f"{p.stem}_backups"
    bdir.mkdir(exist_ok=True)
    dest = bdir / f"{p.stem}_{datetime.now():%Y%m%d-%H%M%S}{p.suffix}"
    shutil.copy2(path, dest)
    _last_backup[path] = now
    old = sorted(bdir.glob(f"{p.stem}_*{p.suffix}"))
    for f in old[:-BACKUPS_TO_KEEP]:
        f.unlink(missing_ok=True)
    return str(dest)


def atomic_write(path, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if os.path.exists(path):
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


# ---------- API ----------
@app.get("/api/start")
def api_start():
    initial = sys.argv[1] if len(sys.argv) > 1 else load_prefs().get("last_path", "")
    return jsonify(initial=initial, found=find_libraries())


@app.post("/api/open")
def api_open():
    path = clean_path(request.json.get("path"))
    if not os.path.isfile(path):
        return jsonify(error=f"File not found: {path}"), 404
    try:
        data, h = read_file(path)
        tree = el_to_dict(ET.fromstring(data))
    except ET.ParseError as e:
        return jsonify(error=f"That file isn't valid XML: {e}"), 400
    if tree["tag"] != "LightBurnLibrary":
        return jsonify(error=f"Root element is <{tree['tag']}>, not <LightBurnLibrary>. "
                             "Is this a LightBurn .clb file?"), 400
    save_prefs(last_path=path)
    return jsonify(path=path, tree=tree, hash=h)


@app.post("/api/new")
def api_new():
    path = clean_path(request.json.get("path"))
    if not path.lower().endswith(".clb"):
        path += ".clb"
    if os.path.exists(path):
        return jsonify(error="A file with that name already exists. Open it instead."), 409
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tree = {"tag": "LightBurnLibrary", "attrs": {"DisplayName": Path(path).stem},
            "text": None, "children": []}
    data = to_xml_bytes(tree)
    atomic_write(path, data)
    save_prefs(last_path=path)
    return jsonify(path=path, tree=tree, hash=digest(data))


@app.post("/api/save")
def api_save():
    body = request.json
    path = clean_path(body.get("path"))
    if os.path.exists(path):
        disk, h = read_file(path)
        if body.get("base_hash") and h != body["base_hash"]:
            # File changed outside the app (e.g. LightBurn saved it). Never clobber it.
            return jsonify(error="changed_on_disk", tree=el_to_dict(ET.fromstring(disk)),
                           hash=h), 409
    data = to_xml_bytes(body["tree"])
    try:
        backup = snapshot(path, force=path not in _last_backup)
        atomic_write(path, data)
    except OSError as e:
        return jsonify(error=f"Couldn't write the file: {e}"), 500
    return jsonify(ok=True, hash=digest(data), backup=backup)


@app.get("/api/poll")
def api_poll():
    path = clean_path(request.args.get("path"))
    if not os.path.isfile(path):
        return jsonify(missing=True)
    data, h = read_file(path)
    if request.args.get("hash") == h:
        return jsonify(hash=h, changed=False)
    try:
        tree = el_to_dict(ET.fromstring(data))
    except ET.ParseError:
        return jsonify(hash=h, changed=False)  # mid-write; try again next poll
    return jsonify(hash=h, changed=True, tree=tree)


@app.post("/api/backup")
def api_backup():
    path = clean_path(request.json.get("path"))
    try:
        dest = snapshot(path, force=True)
    except OSError as e:
        return jsonify(error=str(e)), 500
    return jsonify(backup=dest)


@app.get("/")
def index():
    return render_template_string(PAGE)


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>Library Studio · Viking Creations</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#121418;--panel:#1b1f26;--card:#20252e;--line:#2e3542;--fg:#e8ebf0;--mut:#8d96a6;
  --acc:#ff7a1a;--ok:#3ecf8e;--bad:#ff5d5d;
  --cut:#ff5d5d;--scan:#4aa8ff;--offset:#b67cff;--image:#3ecf8e;--other:#8d96a6}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,"Segoe UI",Roboto,sans-serif;height:100vh;display:flex;flex-direction:column}
input,select,button,textarea{font:inherit;color:var(--fg);background:#10131a;border:1px solid var(--line);border-radius:7px;padding:6px 9px}
input:focus,select:focus{outline:1px solid var(--acc);border-color:var(--acc)}
button{cursor:pointer}button:hover{border-color:var(--acc)}
button.pri{background:var(--acc);border-color:var(--acc);color:#141414;font-weight:600}
button.ghost{background:none}
button.danger:hover{border-color:var(--bad);color:var(--bad)}
header{display:flex;align-items:center;gap:10px;padding:10px 16px;background:var(--panel);border-bottom:1px solid var(--line);flex-wrap:wrap}
header h1{font-size:16px;margin:0;white-space:nowrap}header h1 b{color:var(--acc)}
#path{flex:1;min-width:280px}
#sync{display:flex;align-items:center;gap:6px;color:var(--mut);font-size:13px;white-space:nowrap}
#sync .dot{width:9px;height:9px;border-radius:50%;background:var(--mut)}
#sync.ok .dot{background:var(--ok)}#sync.busy .dot{background:var(--acc)}#sync.err .dot{background:var(--bad)}#sync.err{color:var(--bad)}
.wrap{flex:1;display:flex;min-height:0}
aside{width:260px;border-right:1px solid var(--line);background:var(--panel);display:flex;flex-direction:column;min-height:0}
aside .top{padding:10px;display:flex;gap:6px}aside .top input{flex:1;min-width:0}
#mats{overflow:auto;flex:1;padding:4px 6px 12px}
.mat{display:flex;justify-content:space-between;align-items:center;padding:7px 10px;border-radius:7px;cursor:pointer;color:var(--fg)}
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
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;cursor:pointer;border-left:4px solid var(--other);position:relative}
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
.empty{color:var(--mut);padding:50px;text-align:center;border:1px dashed var(--line);border-radius:12px;margin-top:20px}
/* drawer */
#drawer{position:fixed;top:0;right:0;bottom:0;width:min(520px,100%);background:var(--panel);border-left:1px solid var(--line);transform:translateX(100%);transition:transform .18s;z-index:20;display:flex;flex-direction:column}
#drawer.open{transform:none}
#drawer .dh{padding:14px 16px;border-bottom:1px solid var(--line);display:flex;gap:8px;align-items:center}
#drawer .dh h2{font-size:16px;margin:0;flex:1}
#drawer .db{overflow:auto;padding:14px 16px 40px;flex:1}
.fgrid{display:grid;grid-template-columns:1fr 1fr;gap:10px 12px}
.fgrid label,.row label{display:flex;flex-direction:column;font-size:11px;color:var(--mut);gap:3px}
.fgrid label.full{grid-column:1/-1}
.fgrid input,.fgrid select{width:100%}
.sec{font-size:12px;text-transform:uppercase;letter-spacing:.05em;color:var(--mut);margin:18px 0 8px;display:flex;align-items:center;gap:8px}
.sec:after{content:"";flex:1;border-top:1px solid var(--line)}
details.adv summary{cursor:pointer;color:var(--mut);font-size:12px;margin:16px 0 8px}
.dfoot{padding:12px 16px;border-top:1px solid var(--line);display:flex;gap:8px;flex-wrap:wrap}
#scrim{position:fixed;inset:0;background:#0007;z-index:15;display:none}#scrim.on{display:block}
#toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:#2b2218;border:1px solid var(--acc);padding:9px 16px;border-radius:9px;display:none;z-index:30}
.hint{color:var(--mut);font-size:12px}
.subs{display:flex;gap:6px;margin:6px 0 2px;flex-wrap:wrap}
.subs button.on{border-color:var(--acc);color:var(--acc)}
</style></head><body>
<header>
  <h1><b>Viking</b> Library Studio</h1>
  <input id="path" list="found" placeholder="Path to your LightBurn .clb library">
  <datalist id="found"></datalist>
  <button id="openBtn">Open</button>
  <button id="newBtn" class="ghost" title="Create a new empty library at this path">New</button>
  <span id="sync"><span class="dot"></span><span id="syncTxt">No library open</span></span>
</header>
<div class="wrap">
  <aside>
    <div class="top"><input id="q" placeholder="Search materials & settings"><button id="addMat" title="Add material">+</button></div>
    <div id="mats"></div>
    <div class="hint" style="padding:8px 12px;border-top:1px solid var(--line)">Ctrl/⌘+Z undo · changes save to the file automatically</div>
  </aside>
  <main id="main"><div class="empty">Open your LightBurn <code>.clb</code> library to begin.<br><br>
    In LightBurn it's the file you pick under <i>Library → Load</i>.</div></main>
</div>
<div id="scrim"></div>
<div id="drawer"><div class="dh"><h2 id="dTitle"></h2><button class="ghost" id="dClose">✕</button></div>
  <div class="db" id="dBody"></div><div class="dfoot" id="dFoot"></div></div>
<div id="toast"></div>
<script>
// ---------------- state ----------------
let tree=null, path="", baseHash="", selMat=0, typeFilter=new Set(), undo=[], saveTimer=null, saving=false, pending=false, drawerEntry=null, drawerSub=0;
const $=s=>document.querySelector(s);
function el(tag,props={},...kids){const e=document.createElement(tag);
  for(const[k,v]of Object.entries(props||{})){if(k==="class")e.className=v;else if(k==="style")e.style.cssText=v;
    else if(k.startsWith("on"))e.addEventListener(k.slice(2),v);else if(k==="data")Object.assign(e.dataset,v);else e[k]=v}
  kids.flat().forEach(k=>k!=null&&e.append(k));return e}
const clone=o=>JSON.parse(JSON.stringify(o));
const api=async(u,body)=>{const r=await fetch(u,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
  const j=await r.json();if(!r.ok){const e=new Error(j.error||r.statusText);e.data=j;e.status=r.status;throw e}return j};
function toast(t,ms=3500){const x=$("#toast");x.textContent=t;x.style.display="block";clearTimeout(x._t);x._t=setTimeout(()=>x.style.display="none",ms)}
function sync(t,c){$("#syncTxt").textContent=t;$("#sync").className=c||""}

// ---------------- LightBurn model helpers ----------------
const kids=(n,tag)=>n.children.filter(c=>c.tag===tag);
const materials=()=>tree?kids(tree,"Material"):[];
const mName=m=>m.attrs.name??m.attrs.Name??"";
const setMName=(m,v)=>{if("Name"in m.attrs&&!("name"in m.attrs))m.attrs.Name=v;else m.attrs.name=v};
const thick=e=>{const t=parseFloat(e.attrs.Thickness??e.parent_thick??"-1");return isNaN(t)?-1:t};
const thickLabel=(e)=>thick(e)<0?(e.attrs.NoThickTitle||"No thickness"):`${+thick(e).toFixed(3)} mm`;
const cuts=e=>kids(e,"CutSetting");
const P=(cs,k)=>{const c=cs&&cs.children.find(x=>x.tag===k);return c?c.attrs.Value:undefined};
function setP(cs,k,v){let c=cs.children.find(x=>x.tag===k);
  if(v===""||v==null){if(c)cs.children.splice(cs.children.indexOf(c),1);return}
  if(!c){c={tag:k,attrs:{Value:""},text:null,children:[]};cs.children.push(c)}c.attrs.Value=String(v)}
const TYPES={Cut:["Line","--cut"],Scan:["Fill","--scan"],Offset:["Offset Fill","--offset"],Image:["Image","--image"]};
const typeLabel=t=>(TYPES[t]||[t||"Other"])[0];
const typeColor=t=>`var(${(TYPES[t]||[0,"--other"])[1]})`;
const num=v=>v===undefined||v===""?null:+v;
const fmt=(v,d=1)=>v==null||isNaN(v)?"–":(+v).toFixed(d).replace(/\.0+$/,"").replace(/(\.\d*?)0+$/,"$1");

// Friendly labels for the common CutSetting values. Anything else shows under "All values".
const FIELDS=[
 ["Power & speed",[["maxPower","Max power","%"],["minPower","Min power","%"],["speed","Speed","mm/s"],["numPasses","Passes",""]]],
 ["Fill / image",[["interval","Line interval","mm"],["dpi","DPI",""],["angle","Scan angle","°"],["crossHatch","Cross-hatch","0/1"],["bidir","Bi-directional","0/1"],["overscan","Overscan","mm"],["overscanPercent","Overscan","%"],["ditherMode","Dither mode",""]]],
 ["Cut extras",[["tabsEnabled","Tabs","0/1"],["tabSize","Tab size","mm"],["kerf","Kerf offset","mm"],["perforate","Perforate","0/1"]]],
 ["Air & Z",[["enableLaser1","Output enabled","0/1"],["zOffset","Z offset","mm"],["zPerPass","Z step / pass","mm"],["frequency","Frequency","Hz"]]],
];
const KNOWN=new Set(FIELDS.flatMap(([,f])=>f.map(x=>x[0])).concat(["index","name","LinkPath","priority"]));

function linkPath(m,e){const t=e.attrs.Thickness??"-1.0000";return `${mName(m)}/${t}/${e.attrs.Desc||""}`}
function fixLinks(m){kids(m,"Entry").forEach(e=>cuts(e).forEach(cs=>{if(P(cs,"LinkPath")!==undefined)setP(cs,"LinkPath",linkPath(m,e))}))}

// ---------------- persistence ----------------
function change(fn,{rerender=true}={}){undo.push(clone(tree));if(undo.length>80)undo.shift();fn();if(rerender)render();scheduleSave()}
function scheduleSave(){pending=true;sync("Saving…","busy");clearTimeout(saveTimer);saveTimer=setTimeout(doSave,500)}
async function doSave(){
  if(saving){saveTimer=setTimeout(doSave,300);return}
  saving=true;pending=false;
  try{const j=await api("/api/save",{path,tree,base_hash:baseHash});baseHash=j.hash;
    sync("Saved to file · "+new Date().toLocaleTimeString([], {hour:"numeric",minute:"2-digit",second:"2-digit"}),"ok");
    if(j.backup)console.log("backup",j.backup)}
  catch(e){
    if(e.status===409){adoptDisk(e.data.tree,e.data.hash,true)}
    else{sync("Not saved: "+e.message,"err");pending=true}}
  finally{saving=false}}
function adoptDisk(t,h,conflict){
  tree=t;baseHash=h;undo=[];
  if(selMat>=materials().length)selMat=0;
  render();if(drawerEntry)closeDrawer();
  sync("Reloaded from file","ok");
  toast(conflict?"The library was changed outside this app (LightBurn?), so your last edit wasn't written. Showing the file's current version."
                 :"Library changed on disk, reloaded the latest version.",6000)}
async function poll(){
  if(!path||saving||pending)return;
  try{const r=await fetch(`/api/poll?path=${encodeURIComponent(path)}&hash=${baseHash}`);const j=await r.json();
    if(j.missing){sync("File missing on disk","err");return}
    if(j.changed&&!saving&&!pending)adoptDisk(j.tree,j.hash,false)}catch(e){}}
setInterval(poll,2000);

async function openLib(newFile){
  const p=$("#path").value;if(!p.trim())return;
  try{const j=await api(newFile?"/api/new":"/api/open",{path:p});tree=j.tree;path=j.path;baseHash=j.hash;undo=[];selMat=0;
    $("#path").value=path;sync("In sync with "+path.split(/[\\/]/).pop(),"ok");render()}
  catch(e){sync(e.message,"err")}}

// ---------------- rendering ----------------
function render(){renderMats();renderMain()}
function matches(m,q){if(!q)return true;q=q.toLowerCase();
  return JSON.stringify(m).toLowerCase().includes(q)}
function renderMats(){
  const box=$("#mats");box.innerHTML="";if(!tree)return;
  const q=$("#q").value.trim();
  materials().forEach((m,i)=>{if(!matches(m,q))return;
    box.append(el("div",{class:"mat"+(i===selMat?" sel":""),onclick:()=>{selMat=i;render()}},
      el("span",{textContent:mName(m)||"(unnamed)"}),el("small",{textContent:kids(m,"Entry").length})))});
  if(!materials().length)box.append(el("div",{class:"hint",style:"padding:10px",textContent:"No materials yet. Click + to add one."}))}

function card(m,e){
  const cs=cuts(e)[0];const t=cs?cs.attrs.type:"";
  const mx=num(P(cs,"maxPower")),mn=num(P(cs,"minPower")),sp=num(P(cs,"speed")),ps=num(P(cs,"numPasses"));
  const c=el("div",{class:"card",style:`border-left-color:${typeColor(t)}`,onclick:()=>openDrawer(m,e)},
    el("div",{class:"t"},el("span",{class:"name",textContent:e.attrs.Desc||"(no description)"}),
      el("span",{class:"badge",style:`color:${typeColor(t)}`,textContent:typeLabel(t)+(cuts(e).length>1?` +${cuts(e).length-1}`:"")})),
    el("div",{class:"stat"},el("span",{},"Power"),el("span",{},el("b",{textContent:mn!=null&&mn!==mx?`${fmt(mn)}–${fmt(mx)}%`:`${fmt(mx)}%`}))),
    el("div",{class:"bar"},el("i",{style:`left:0;width:${Math.min(100,mx||0)}%;background:${typeColor(t)};opacity:.35`}),
      mn!=null?el("i",{style:`left:0;width:${Math.min(100,mn)}%;background:${typeColor(t)}`}):null),
    el("div",{class:"stat"},el("span",{},"Speed"),el("span",{},el("b",{textContent:fmt(sp)}),` mm/s`)),
    el("div",{class:"bar"},el("i",{style:`left:0;width:${Math.min(100,Math.sqrt((sp||0)/500)*100)}%;background:#c9d1dc;opacity:.55`})),
    el("div",{class:"meta"},
      ps&&ps!==1?el("span",{},"Passes ",el("b",{textContent:fmt(ps,0)})):null,
      P(cs,"interval")!==undefined&&t!=="Cut"?el("span",{},"Interval ",el("b",{textContent:fmt(P(cs,"interval"),3)+" mm"})):null,
      P(cs,"dpi")!==undefined&&t==="Image"?el("span",{},"DPI ",el("b",{textContent:P(cs,"dpi")})):null));
  return c}

function renderMain(){
  const main=$("#main");main.innerHTML="";
  if(!tree){main.append(el("div",{class:"empty",textContent:"Open a library to begin."}));return}
  const m=materials()[selMat];
  if(!m){main.append(el("div",{class:"empty"},"This library has no materials yet. ",el("button",{class:"pri",textContent:"Add a material",onclick:addMaterial})));return}
  main.append(el("div",{class:"mhead"},
    el("input",{class:"title",value:mName(m),title:"Rename material",onchange:ev=>change(()=>{setMName(m,ev.target.value);fixLinks(m)})}),
    el("span",{style:"flex:1"}),
    el("button",{class:"pri",textContent:"+ Setting",onclick:()=>addEntry(m)}),
    el("button",{textContent:"Duplicate material",onclick:()=>change(()=>{const c=clone(m);setMName(c,mName(m)+" copy");fixLinks(c);
      tree.children.splice(tree.children.indexOf(m)+1,0,c);selMat++})}),
    el("button",{class:"danger",textContent:"Delete material",onclick:()=>{if(confirm(`Delete "${mName(m)}" and all ${kids(m,"Entry").length} of its settings?\n(Ctrl+Z undoes it, and backups are kept.)`))
      change(()=>{tree.children.splice(tree.children.indexOf(m),1);selMat=Math.max(0,selMat-1)})}})));
  // type chips
  const ents=kids(m,"Entry");const types=[...new Set(ents.map(e=>(cuts(e)[0]||{attrs:{}}).attrs.type))];
  if(types.length>1)main.append(el("div",{class:"chips"},types.map(t=>el("span",{class:"chip"+(typeFilter.has(t)?" on":""),
    textContent:typeLabel(t),style:`border-left:3px solid ${typeColor(t)}`,onclick:()=>{typeFilter.has(t)?typeFilter.delete(t):typeFilter.add(t);renderMain()}}))));
  const q=$("#q").value.trim().toLowerCase();
  const shown=ents.filter(e=>(!typeFilter.size||typeFilter.has((cuts(e)[0]||{attrs:{}}).attrs.type))&&(!q||mName(m).toLowerCase().includes(q)||JSON.stringify(e).toLowerCase().includes(q)));
  if(!shown.length){main.append(el("div",{class:"empty",textContent:ents.length?"No settings match the filter.":"No settings for this material yet. Click + Setting."}));return}
  const groups=new Map();shown.forEach(e=>{const k=thick(e);if(!groups.has(k))groups.set(k,[]);groups.get(k).push(e)});
  [...groups.keys()].sort((a,b)=>a-b).forEach(k=>{
    main.append(el("h3",{class:"thick",textContent:thickLabel(groups.get(k)[0])}));
    main.append(el("div",{class:"grid"},groups.get(k).map(e=>card(m,e))))})}

// ---------------- drawer (edit one setting) ----------------
function inp(val,on,type="text"){return el("input",{type,value:val??"",step:"any",onchange:ev=>on(ev.target.value)})}
function openDrawer(m,e,sub=0){drawerEntry={m,e};drawerSub=sub;$("#drawer").classList.add("open");$("#scrim").classList.add("on");drawDrawer()}
function closeDrawer(){drawerEntry=null;$("#drawer").classList.remove("open");$("#scrim").classList.remove("on")}
$("#scrim").onclick=closeDrawer;$("#dClose").onclick=closeDrawer;
function drawDrawer(){
  const {m,e}=drawerEntry;const db=$("#dBody");db.innerHTML="";
  const upd=fn=>change(fn,{rerender:false});
  const refresh=()=>{renderMain();renderMats()};
  $("#dTitle").textContent=`${mName(m)} · ${e.attrs.Desc||"Setting"}`;
  const hasT=e.attrs.Thickness!==undefined&&parseFloat(e.attrs.Thickness)>=0;
  db.append(el("div",{class:"fgrid"},
    el("label",{class:"full"},"Description",inp(e.attrs.Desc,v=>{upd(()=>{e.attrs.Desc=v;fixLinks(m)});refresh();$("#dTitle").textContent=`${mName(m)} · ${v}`})),
    el("label",{},"Thickness (mm, blank = none)",inp(hasT?+parseFloat(e.attrs.Thickness).toFixed(4):"",v=>{upd(()=>{
      if(v===""){e.attrs.Thickness="-1.0000"}else{e.attrs.Thickness=(+v).toFixed(4);delete e.attrs.NoThickTitle}fixLinks(m)});refresh();drawDrawer()},"number")),
    !hasT?el("label",{},"Title when no thickness",inp(e.attrs.NoThickTitle,v=>{upd(()=>{v?e.attrs.NoThickTitle=v:delete e.attrs.NoThickTitle});refresh()})):el("span")));
  const list=cuts(e);
  if(list.length>1)db.append(el("div",{class:"subs"},list.map((c,i)=>el("button",{class:i===drawerSub?"on":"",textContent:`${i+1}. ${typeLabel(c.attrs.type)}`,onclick:()=>{drawerSub=i;drawDrawer()}}))));
  const cs=list[drawerSub];
  if(cs){
    db.append(el("div",{class:"sec",textContent:"Mode"}),el("div",{class:"fgrid"},
      el("label",{},"Type",(()=>{const s=el("select",{onchange:ev=>{upd(()=>cs.attrs.type=ev.target.value);refresh();drawDrawer()}},
        [...new Set(Object.keys(TYPES).concat(cs.attrs.type||[]))].map(t=>el("option",{value:t,textContent:typeLabel(t),selected:t===cs.attrs.type})));return s})()),
      el("label",{},"Layer name",inp(P(cs,"name"),v=>upd(()=>setP(cs,"name",v))))));
    FIELDS.forEach(([title,fs])=>{
      const vis=fs.filter(([k])=>P(cs,k)!==undefined||title==="Power & speed"||(title==="Fill / image"&&cs.attrs.type!=="Cut"&&["interval","angle","bidir","crossHatch"].includes(k))||(title==="Fill / image"&&cs.attrs.type==="Image"&&["dpi","ditherMode"].includes(k)));
      if(!vis.length)return;
      db.append(el("div",{class:"sec",textContent:title}),el("div",{class:"fgrid"},vis.map(([k,l,u])=>el("label",{},l+(u?` (${u})`:""),inp(P(cs,k),v=>{upd(()=>setP(cs,k,v));refresh()})))))});
    const others=cs.children.filter(c=>!KNOWN.has(c.tag)&&c.attrs&&"Value"in c.attrs);
    const adv=el("details",{class:"adv"},el("summary",{textContent:`All other values (${others.length})`}),
      el("div",{class:"fgrid"},others.map(c=>el("label",{},c.tag,inp(c.attrs.Value,v=>upd(()=>c.attrs.Value=v))))),
      el("div",{style:"display:flex;gap:6px;margin-top:10px"},(()=>{const k=el("input",{placeholder:"New value name, e.g. airAssist"}),v=el("input",{placeholder:"Value",style:"width:110px"});
        return [k,v,el("button",{textContent:"Add",onclick:()=>{if(!k.value.trim())return;upd(()=>setP(cs,k.value.trim(),v.value));drawDrawer()}})]})()),
      el("div",{class:"hint",style:"margin-top:8px",textContent:"These are stored exactly as LightBurn wrote them. Unknown values are always kept."}));
    db.append(adv);
  }
  const f=$("#dFoot");f.innerHTML="";
  f.append(
    el("button",{textContent:"Duplicate",onclick:()=>{let c;change(()=>{c=clone(e);c.attrs.Desc=(e.attrs.Desc||"")+" copy";m.children.splice(m.children.indexOf(e)+1,0,c);fixLinks(m)});openDrawer(m,c)}}),
    el("button",{textContent:"Move to…",onclick:()=>moveEntry(m,e)}),
    el("span",{style:"flex:1"}),
    el("button",{class:"danger",textContent:"Delete setting",onclick:()=>{if(confirm(`Delete "${e.attrs.Desc}"?`)){change(()=>m.children.splice(m.children.indexOf(e),1));closeDrawer()}}}),
    el("button",{class:"pri",textContent:"Done",onclick:closeDrawer}))}

function moveEntry(m,e){
  const names=materials().map((x,i)=>`${i+1}. ${mName(x)}`).join("\n");
  const a=prompt("Move to which material? Enter its number:\n"+names);const t=materials()[parseInt(a)-1];
  if(!t||t===m)return;change(()=>{m.children.splice(m.children.indexOf(e),1);t.children.push(e);fixLinks(t)});closeDrawer();toast(`Moved to ${mName(t)}`)}

// ---------------- add ----------------
function templateCut(type){
  // Prefer copying a real CutSetting of the same type from this library so LightBurn gets every value it expects.
  for(const m of materials())for(const e of kids(m,"Entry"))for(const c of cuts(e))if(c.attrs.type===type)return clone(c);
  const base={tag:"CutSetting",attrs:{type},text:null,children:[]};
  [["index","0"],["name","C00"],["minPower","10"],["maxPower","30"],["speed",type==="Cut"?"20":"300"],["numPasses","1"]].forEach(([k,v])=>setP(base,k,v));
  if(type!=="Cut"){setP(base,"interval","0.1");setP(base,"bidir","1")}
  if(type==="Image"){setP(base,"dpi","254");setP(base,"ditherMode","jarvis")}
  return base}
function addEntry(m){
  const desc=prompt("Name for this setting (e.g. \"Cut\", \"Dark engrave\"):","New setting");if(desc==null)return;
  const type=(prompt("Type: Cut (line), Scan (fill), Offset (offset fill) or Image","Cut")||"Cut").trim();
  const T=Object.keys(TYPES).find(t=>t.toLowerCase()===type.toLowerCase())||"Cut";
  const th=prompt("Material thickness in mm (leave blank for none):","3");if(th==null)return;
  const e={tag:"Entry",attrs:{Thickness:th.trim()===""?"-1.0000":(+th).toFixed(4),Desc:desc},text:null,children:[templateCut(T)]};
  change(()=>{m.children.push(e);fixLinks(m)});openDrawer(m,e)}
function addMaterial(){if(!tree)return;const n=prompt("Material name (e.g. \"Birch Plywood\"):");if(!n)return;
  change(()=>{tree.children.push({tag:"Material",attrs:{name:n},text:null,children:[]});selMat=materials().length-1})}
$("#addMat").onclick=addMaterial;

// ---------------- wiring ----------------
$("#openBtn").onclick=()=>openLib(false);
$("#newBtn").onclick=()=>{if(confirm("Create a new, empty library at:\n"+$("#path").value))openLib(true)};
$("#path").addEventListener("keydown",ev=>{if(ev.key==="Enter")openLib(false)});
$("#q").oninput=()=>{renderMats();renderMain()};
window.addEventListener("keydown",ev=>{
  if((ev.ctrlKey||ev.metaKey)&&ev.key.toLowerCase()==="z"&&!ev.shiftKey&&!["INPUT","SELECT","TEXTAREA"].includes(document.activeElement.tagName)){
    ev.preventDefault();if(!undo.length)return toast("Nothing to undo");tree=undo.pop();closeDrawer();render();scheduleSave();toast("Undone")}
  if(ev.key==="Escape")closeDrawer()});
window.addEventListener("beforeunload",ev=>{if(pending||saving){ev.preventDefault();ev.returnValue=""}});
fetch("/api/start").then(r=>r.json()).then(j=>{
  $("#found").append(...j.found.map(f=>el("option",{value:f})));
  if(j.initial){$("#path").value=j.initial;openLib(false)}else if(j.found.length===1){$("#path").value=j.found[0]}});
</script></body></html>
"""

if __name__ == "__main__":
    print(f"Library Studio running at http://127.0.0.1:{PORT}  (Ctrl+C to stop)")
    app.run(host="127.0.0.1", port=PORT, debug=False)
