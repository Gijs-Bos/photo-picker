#!/usr/bin/env python3
"""Photo Picker: browse photo folders, select with the space bar, move to "uploads".

Runs only on this Mac, needs nothing installed. Photos are never deleted or
overwritten: they are renamed into <their folder>/uploads and can be put back.
"""
import hashlib, json, os, re, secrets, subprocess, sys, tempfile, threading, time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

UPLOADS = "uploads"
PORTS = range(47831, 47841)
HOME = os.path.expanduser("~")
DATA = os.environ.get("PHOTO_PICKER_DATA") or os.path.join(HOME, "Library/Application Support/PhotoPicker")
CACHE = os.environ.get("PHOTO_PICKER_CACHE") or os.path.join(HOME, "Library/Caches/PhotoPicker")
CACHE_LIMIT = 1_000_000_000
NATIVE = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
          ".gif": "image/gif", ".webp": "image/webp"}
PHOTO = set(NATIVE) | {".heic", ".heif", ".tif", ".tiff", ".bmp", ".avif", ".dng", ".cr2",
                       ".cr3", ".nef", ".arw", ".raf", ".orf", ".rw2"}
SKIP_DIR = re.compile(r"(\.(photoslibrary|photolibrary|aplibrary|app|lrdata|bundle|fcpbundle|backupdb|sparsebundle)"
                      r"|^node_modules|^\$RECYCLE\.BIN|^System Volume Information)$", re.I)
TOKEN = secrets.token_urlsafe(18)
LOCK = threading.RLock()


def load(name, default):
    path = os.path.join(DATA, name)
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except ValueError:  # keep a damaged file instead of overwriting it
        os.replace(path, path + ".damaged-%d" % time.time())
        return default


def save(name, value):
    os.makedirs(DATA, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=DATA)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(value, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, os.path.join(DATA, name))


STATE = {"root": None, "selected": [], "done": [], "prefs": {}, "last": None}
STATE.update(load("state.json", {}))
HISTORY = load("moves.json", [])
SELECTED = dict.fromkeys(STATE["selected"])


def save_state():
    STATE["selected"] = list(SELECTED)
    save("state.json", STATE)


def is_photo(name):
    return not name.startswith(".") and os.path.splitext(name)[1].lower() in PHOTO


def inside(path, root):
    return bool(root) and (path == root or path.startswith(root.rstrip("/") + "/"))


def clean(path):
    return isinstance(path, str) and os.path.isabs(path) and os.path.normpath(path) == path


def is_uploads(d):
    return os.path.basename(d).lower() == UPLOADS and d != STATE["root"]


def uploads_dir(d):
    """The uploads folder of d, reusing an existing one that is spelled Uploads or UPLOADS."""
    try:
        for name in sorted(os.listdir(d), reverse=True):
            if name.lower() == UPLOADS and os.path.isdir(os.path.join(d, name)):
                return os.path.join(d, name)
    except OSError:
        pass
    return os.path.join(d, UPLOADS)


def natural(s):
    return [(0, int(p), "") if p.isdigit() and p.isascii() else (1, 0, p) for p in re.split(r"([0-9]+)", s.lower())]


# ---------------------------------------------------------------- scanning
class Scan:
    def __init__(self):
        self.gen, self.running, self.counts, self.errors = 0, False, {}, 0

    def start(self, root):
        with LOCK:
            self.gen += 1
            self.running, self.counts, self.errors = True, {}, 0
            gen = self.gen
        threading.Thread(target=self._run, args=(root, gen), daemon=True).start()

    def _error(self, _):
        self.errors += 1

    def _run(self, root, gen):
        for d, subs, files in os.walk(root, onerror=self._error):
            if gen != self.gen:
                return
            subs[:] = [] if is_uploads(d) else sorted(
                (s for s in subs if not s.startswith(".") and not SKIP_DIR.search(s)), key=natural)
            n = sum(map(is_photo, files))
            if n:
                with LOCK:
                    self.counts[d] = n
        with LOCK:
            if gen == self.gen:
                self.running = False


SCAN = Scan()


def list_folder(d):
    out = []
    with os.scandir(d) as it:
        for e in it:
            if is_photo(e.name) and e.is_file(follow_symlinks=False):
                st = e.stat()
                out.append({"p": e.path, "m": int(st.st_mtime), "v": "%x-%x" % (int(st.st_mtime), st.st_size)})
    out.sort(key=lambda f: natural(os.path.basename(f["p"])))
    return out


def uploads_count(d):
    try:
        return sum(map(is_photo, os.listdir(uploads_dir(d))))
    except OSError:
        return 0


def recount_uploads(dirs):
    for d in dirs:
        n = uploads_count(os.path.dirname(d))
        if n and inside(d, STATE["root"]):
            SCAN.counts[d] = n
        else:
            SCAN.counts.pop(d, None)


# -------------------------------------------------------------- thumbnails
BUSY, BUSY_LOCK = {}, threading.Lock()
SLOTS = threading.Semaphore(max(4, (os.cpu_count() or 4) - 2))
WARM = ThreadPoolExecutor(4)
warm_gen = 0


def rendered(path, size):
    """Small JPEG version of a photo, made with macOS's own sips and cached."""
    st = os.stat(path)
    key = hashlib.sha1(("%s|%d|%d|%d" % (path, st.st_mtime_ns, st.st_size, size)).encode()).hexdigest()
    out = os.path.join(CACHE, key[:2], key + ".jpg")
    with BUSY_LOCK:
        lock = BUSY.setdefault(key, threading.Lock())
    try:
        with lock:
            if os.path.exists(out):
                return out
            os.makedirs(os.path.dirname(out), exist_ok=True)
            tmp = out[:-4] + ".tmp.jpg"
            with SLOTS:
                r = subprocess.run(["sips", "-Z", str(size), "-s", "format", "jpeg", "-s", "formatOptions",
                                    "70", path, "--out", tmp], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=60)
            if r.returncode or not os.path.exists(tmp):
                raise OSError("no preview")
            os.replace(tmp, out)
            return out
    finally:
        with BUSY_LOCK:
            BUSY.pop(key, None)


def warm(paths):
    global warm_gen
    warm_gen += 1
    gen = warm_gen

    def one(p):
        if gen == warm_gen:
            try:
                rendered(p, 480)
            except Exception:
                pass
    for p in paths:
        WARM.submit(one, p)


def prune_cache():
    files = []
    for d, _, names in os.walk(CACHE):
        for n in names:
            try:
                st = os.stat(os.path.join(d, n))
                files.append((st.st_mtime, st.st_size, os.path.join(d, n)))
            except OSError:
                pass
    total = sum(f[1] for f in files)
    for _, size, p in sorted(files):
        if total <= CACHE_LIMIT:
            break
        try:
            os.remove(p)
            total -= size
        except OSError:
            pass


# ------------------------------------------------------------ move and undo
def free_name(folder, name, taken):
    stem, ext = os.path.splitext(name)
    cand, i = name, 2
    while cand.lower() in taken or os.path.lexists(os.path.join(folder, cand)):
        cand, i = "%s %d%s" % (stem, i, ext), i + 1
    taken.add(cand.lower())
    return os.path.join(folder, cand)


def move(paths):
    with LOCK:
        plan, missing, failed, taken, targets = [], [], [], {}, {}
        for p in dict.fromkeys(paths):
            if p not in SELECTED:
                continue
            if not os.path.isfile(p):
                missing.append(p)
                if os.path.isdir(os.path.dirname(p)):  # really gone, not just an unplugged drive
                    SELECTED.pop(p)
                continue
            folder = targets.setdefault(os.path.dirname(p), None) or uploads_dir(os.path.dirname(p))
            targets[os.path.dirname(p)] = folder
            plan.append([p, free_name(folder, os.path.basename(p), taken.setdefault(folder, set()))])
        moved = []
        if plan:
            batch = {"time": int(time.time()), "items": plan}
            HISTORY.append(batch)
            save("moves.json", HISTORY)  # written first, so a crash halfway can still be undone
            for src, dst in plan:
                try:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    if os.path.lexists(dst):
                        raise OSError("name already taken")
                    os.rename(src, dst)
                    moved.append([src, dst])
                    SELECTED.pop(src, None)
                    d = os.path.dirname(src)
                    if d in SCAN.counts:
                        SCAN.counts[d] -= 1
                except OSError as e:
                    failed.append([src, e.strerror or str(e)])
            batch["items"] = moved
            if not moved:
                HISTORY.remove(batch)
            save("moves.json", HISTORY)
            recount_uploads({os.path.dirname(dst) for _, dst in moved})
        save_state()
        return {"moved": len(moved), "folders": len({os.path.dirname(d) for _, d in moved}),
                "missing": len(missing), "failed": failed}


def undo():
    with LOCK:
        if not HISTORY:
            return {"restored": 0, "failed": []}
        batch, left, failed, restored = HISTORY[-1], [], [], 0
        for src, dst in batch["items"]:
            if not os.path.lexists(dst):
                if not os.path.lexists(src):
                    failed.append([dst, "not found in uploads"])
                    left.append([src, dst])
                continue
            try:
                if os.path.lexists(src):
                    raise OSError("a file with that name is back in the folder")
                os.rename(dst, src)
                restored += 1
                SELECTED[src] = None
                d = os.path.dirname(src)
                if inside(d, STATE["root"]):
                    SCAN.counts[d] = SCAN.counts.get(d, 0) + 1
            except OSError as e:
                failed.append([dst, e.strerror or str(e)])
                left.append([src, dst])
        for d in {os.path.dirname(dst) for _, dst in batch["items"]}:
            try:
                os.rmdir(d)  # only succeeds when the folder is empty
            except OSError:
                pass
        recount_uploads({os.path.dirname(dst) for _, dst in batch["items"]})
        if left and restored:
            batch["items"] = left
        elif not left:
            HISTORY.pop()
        save("moves.json", HISTORY)
        save_state()
        return {"restored": restored, "failed": failed}


def choose_folder():
    start = "/Volumes" if os.path.isdir("/Volumes") else HOME
    script = ('tell application "System Events"\nactivate\nset f to choose folder with prompt '
              '"Which folder holds your pictures?" default location (POSIX file "%s")\nend tell\nPOSIX path of f' % start)
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if r.returncode and "-128" not in r.stderr:  # not a cancel: retry without System Events
        r = subprocess.run(["osascript", "-e", 'POSIX path of (choose folder with prompt '
                            '"Which folder holds your pictures?")'], capture_output=True, text=True)
    return os.path.normpath(r.stdout.rstrip("\n")) if r.returncode == 0 and r.stdout.strip() else None


def set_root(path):
    with LOCK:
        STATE["root"], STATE["last"] = path, None
        save_state()
    SCAN.start(path)


# ------------------------------------------------------------------ server
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, body, kind="application/json", code=200, cache="no-store"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def local(self):  # refuse other websites that try to reach this server
        return self.headers.get("Host") == "127.0.0.1:%d" % self.server.server_port

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if not self.local():
            return self.reply({"error": "forbidden"}, code=403)
        if u.path == "/ping":
            return self.reply({"app": "photo-picker"})
        if u.path == "/":
            return self.reply(PAGE.replace("__TOKEN__", TOKEN).encode(), "text/html; charset=utf-8")
        if not secrets.compare_digest(q.get("t", ""), TOKEN):
            return self.reply({"error": "forbidden"}, code=403)
        try:
            if u.path == "/api/tree":
                with LOCK:
                    return self.reply({"root": STATE["root"], "ok": bool(STATE["root"]) and os.path.isdir(STATE["root"]),
                                       "running": SCAN.running, "errors": SCAN.errors, "gen": SCAN.gen,
                                       "folders": sorted(SCAN.counts.items(), key=lambda kv: [natural(x) for x in kv[0].split("/")]),
                                       "selected": list(SELECTED), "done": STATE["done"], "prefs": STATE["prefs"],
                                       "last": STATE["last"], "undo": len(HISTORY[-1]["items"]) if HISTORY else 0})
            if u.path == "/api/folder":
                d = q.get("p", "")
                if not clean(d) or not inside(d, STATE["root"]):
                    return self.reply({"error": "outside the chosen folder"}, code=403)
                files = list_folder(d)
                warm([f["p"] for f in files])
                with LOCK:
                    STATE["last"] = d
                    if d in SCAN.counts or files:
                        SCAN.counts[d] = len(files)
                    save_state()
                return self.reply({"files": files, "uploads": uploads_count(d)})
            if u.path == "/img":
                p = q.get("p", "")
                if not clean(p) or not is_photo(os.path.basename(p)) or not (inside(p, STATE["root"]) or p in SELECTED):
                    return self.reply({"error": "forbidden"}, code=403)
                kind = NATIVE.get(os.path.splitext(p)[1].lower())
                if q.get("s") == "big" and kind:
                    src = p
                else:
                    src, kind = rendered(p, 2400 if q.get("s") == "big" else 480), "image/jpeg"
                with open(src, "rb") as f:
                    return self.reply(f.read(), kind, cache="private, max-age=86400")
        except (OSError, subprocess.SubprocessError) as e:
            return self.reply({"error": getattr(e, "strerror", None) or str(e)}, code=404)
        self.reply({"error": "not found"}, code=404)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if not self.local() or not secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN):
            return self.reply({"error": "forbidden"}, code=403)
        try:
            d = json.loads(body or b"{}")
            act = urlparse(self.path).path
            if act == "/api/select":
                with LOCK:
                    for p in d["paths"]:
                        if not d["on"]:
                            SELECTED.pop(p, None)
                        elif clean(p) and is_photo(os.path.basename(p)) and inside(p, STATE["root"]) \
                                and not is_uploads(os.path.dirname(p)):
                            SELECTED[p] = None
                    save_state()
                return self.reply({"ok": True})
            if act == "/api/done":
                with LOCK:
                    s = dict.fromkeys(STATE["done"])
                    s.pop(d["path"], None)
                    if d["on"]:
                        s[d["path"]] = None
                    STATE["done"] = list(s)
                    save_state()
                return self.reply({"ok": True})
            if act == "/api/prefs":
                with LOCK:
                    STATE["prefs"] = d
                    save_state()
                return self.reply({"ok": True})
            if act == "/api/move":
                return self.reply(move(d["paths"]))
            if act == "/api/undo":
                return self.reply(undo())
            if act == "/api/choose":
                p = choose_folder()
                if p:
                    set_root(p)
                return self.reply({"root": p})
            if act == "/api/rescan":
                if STATE["root"]:
                    SCAN.start(STATE["root"])
                return self.reply({"ok": True})
            if act == "/api/reveal":
                p = d["path"]
                if not clean(p) or not inside(p, STATE["root"]):
                    return self.reply({"error": "outside the chosen folder"}, code=403)
                if not os.path.isdir(p):
                    return self.reply({"error": "this folder is not available"}, code=404)
                subprocess.run(["open", "-a", "Finder", p])
                return self.reply({"ok": True})
        except (OSError, KeyError, TypeError, ValueError) as e:
            return self.reply({"error": str(e)}, code=400)
        self.reply({"error": "not found"}, code=404)


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Photo Picker</title>
<style>
:root{--bg:#1b1c1e;--side:#232527;--line:#36393c;--text:#eceae6;--dim:#a3a6a9;--pick:#ffc247;--focus:#6fb3ff;--cell:210px}
*{box-sizing:border-box}html,body{height:100%;margin:0}
body{background:var(--bg);color:var(--text);font:14px/1.4 -apple-system,system-ui,sans-serif;display:grid;grid-template:auto 1fr auto/290px 1fr;overflow:hidden}
button,select{white-space:nowrap;font:inherit;color:inherit;background:#34373a;border:1px solid #484c50;border-radius:7px;padding:6px 12px;cursor:pointer}
button:hover{background:#3f4347}button:disabled{opacity:.4;cursor:default}
button.main{background:var(--pick);border-color:var(--pick);color:#231a05;font-weight:600}
button:focus-visible,select:focus-visible,input:focus-visible{outline:2px solid var(--focus);outline-offset:2px}
#side{grid-row:1/4;background:var(--side);border-right:1px solid var(--line);display:flex;flex-direction:column;min-height:0}
#side header{padding:12px;border-bottom:1px solid var(--line);display:flex;gap:8px;align-items:center}
#root{flex:1;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#tree{overflow:auto;flex:1;padding:6px}
.row{display:flex;gap:6px;align-items:center;padding:4px 8px;border-radius:6px;cursor:pointer;white-space:nowrap}
.row:hover{background:#2e3134}.row.on{background:#40464c}.row .n{flex:1;overflow:hidden;text-overflow:ellipsis}
.row .c{color:var(--dim);font-size:12px;font-variant-numeric:tabular-nums}.row .s{background:var(--pick);color:#231a05;border-radius:9px;padding:0 7px;font-size:12px;font-weight:600}
.row.done .n{color:var(--dim)}.row.up .n{color:var(--pick)}.up .tick{display:none}.tw{width:14px;color:var(--dim);text-align:center;flex:none}
#prog{padding:10px 12px 0;border-top:1px solid var(--line);font-size:12px;color:var(--dim)}#ptext b{color:var(--text);font-size:15px}#pbar{height:6px;border-radius:3px;background:#3a3d40;margin-top:6px;overflow:hidden}#pbar i{display:block;height:100%;background:var(--pick)}
#scan{padding:8px 12px;color:var(--dim);font-size:12px}
#top,#bar{display:flex;gap:10px;align-items:center;padding:10px 14px;min-width:0}
#top{border-bottom:1px solid var(--line)}#bar{border-top:1px solid var(--line)}
#count{white-space:nowrap}#title{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.dim{color:var(--dim)}.sp{flex:1}
#wrap{overflow:auto;min-height:0;padding:12px;position:relative}
#grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(var(--cell),1fr));gap:8px;user-select:none;-webkit-user-select:none}
.cell{position:relative;height:var(--cell);background:#26282a;border-radius:6px;display:flex;align-items:center;justify-content:center;cursor:default;scroll-margin:14px;overflow:hidden}
.cell img{max-width:100%;max-height:100%;display:block}
.cell.hl{background:#33485e}.cell.cur{box-shadow:0 0 0 3px var(--focus)}
.cell.sel::after,.big.sel::after{content:"";position:absolute;inset:0;border:5px solid var(--pick);border-radius:6px;pointer-events:none}
.tick{position:absolute;top:8px;right:8px;width:28px;height:28px;padding:0;border-radius:50%;border:2px solid #fff;background:#0007;color:transparent;font-weight:700;line-height:1;z-index:1}
.sel>.tick{background:var(--pick);border-color:var(--pick);color:#231a05}
.bad::before{content:attr(data-n);padding:10px;color:var(--dim);font-size:12px;text-align:center;overflow-wrap:anywhere}.bad img{display:none}
#empty{max-width:460px;margin:14vh auto;text-align:center;color:var(--dim)}#empty b{color:var(--text);font-size:18px;display:block;margin-bottom:8px}#empty button{margin-top:14px}
#view{position:fixed;inset:0;background:#111213;display:none;flex-direction:column;z-index:5}#view.on{display:flex}
#set{flex:1;min-height:0;display:grid;gap:8px;padding:10px}
.big{position:relative;min-width:0;min-height:0;display:flex;align-items:center;justify-content:center;background:#1b1c1e center/contain no-repeat;border-radius:6px;overflow:hidden;cursor:pointer}
.big img{width:100%;height:100%;object-fit:contain}.big.cur{box-shadow:0 0 0 3px var(--focus)}
#vbar{display:flex;gap:14px;align-items:center;padding:10px 14px;border-top:1px solid var(--line)}
kbd{font:12px ui-monospace,monospace;background:#34373a;border-radius:4px;padding:1px 6px;color:var(--text)}
#keys{font-size:12px;color:var(--dim);white-space:nowrap;overflow:hidden}
dialog{background:var(--side);color:var(--text);border:1px solid #484c50;border-radius:12px;padding:20px;width:480px;max-width:90vw}dialog::backdrop{background:#000a}
dialog h2{margin:0 0 8px;font-size:18px}dialog ul{max-height:36vh;overflow:auto;padding-left:18px}dialog .btns{display:flex;gap:8px;justify-content:flex-end;margin-top:16px;flex-wrap:wrap}
#menu{position:fixed;z-index:8;background:#34373a;border:1px solid #55595d;border-radius:8px;padding:4px;box-shadow:0 6px 20px #0008}#menu button{display:block;width:100%;text-align:left;background:none;border:0;padding:6px 14px}#menu button:hover,#menu button:focus{background:#4b5157;outline:0}.row.ctx{box-shadow:inset 0 0 0 2px var(--focus)}
#toast{position:fixed;bottom:74px;left:50%;transform:translateX(-50%);background:#eceae6;color:#1b1c1e;padding:9px 16px;border-radius:8px;z-index:9;display:none;max-width:70vw}
</style></head><body>
<nav id="side"><header><span id="root"></span><button id="choose">Choose folder</button></header><div id="tree"></div><div id="prog" hidden><div id="ptext"></div><div id="pbar" role="progressbar" aria-label="Photos processed" aria-valuemin="0" aria-valuemax="100"><i></i></div></div><div id="scan"></div></nav>
<div id="top"><span id="title"></span><span id="info" class="dim"></span><button id="reveal" hidden></button><span class="sp"></span>
<label class="dim">Sort <select id="sort"><option value="name">Name</option><option value="date">File date</option></select></label>
<label class="dim">Size <input id="size" type="range" min="120" max="460" step="10"></label></div>
<div id="wrap"><div id="grid"></div><div id="empty" hidden></div></div>
<div id="bar"><span id="count"></span><button id="review">Show selected</button><span id="keys"><kbd>space</kbd> select <kbd>enter</kbd> preview <kbd>shift</kbd>+arrows highlight several <kbd>D</kbd> folder done, next</span><span class="sp"></span><button id="undo">Undo last move</button><button id="move" class="main">Move to uploads (M)</button></div>
<div id="view"><div id="set"></div><div id="vbar"><span id="vname"></span><span class="sp"></span><span class="dim"><kbd>space</kbd> select &nbsp;<kbd>&larr;</kbd> <kbd>&rarr;</kbd> continue &nbsp;<kbd>shift</kbd>+<kbd>&rarr;</kbd> next set &nbsp;<kbd>+</kbd> <kbd>-</kbd> pictures at once &nbsp;<kbd>enter</kbd> zoom &nbsp;<kbd>M</kbd> move &nbsp;<kbd>esc</kbd> back</span><button id="vclose">Back</button></div></div>
<dialog id="dlg"></dialog><div id="menu" role="menu" hidden><button role="menuitem">Open in Finder</button></div><div id="toast" role="status"></div>
<script>
const T="__TOKEN__",$=id=>document.getElementById(id),base=p=>p.slice(p.lastIndexOf("/")+1),dir=p=>p.slice(0,p.lastIndexOf("/"))||"/";
let S={root:null,folders:[],undo:0},sel=new Set,done=new Set,prefs={cell:210,sort:"name"},shut=new Set;
let folder=null,review=false,files=[],cur=0,anchor=0,hl=new Set,cells=[],view=null,zoomFrom=null,busy=false,loadNo=0;
const get=async u=>{const r=await fetch(u+(u.includes("?")?"&":"?")+"t="+T),j=await r.json();if(!r.ok)throw Error(j.error);return j};
const post=async(u,b)=>{const r=await fetch(u,{method:"POST",headers:{"X-Token":T},body:JSON.stringify(b||{})}),j=await r.json();if(!r.ok)throw Error(j.error);return j};
const src=(f,s)=>`/img?s=${s}&p=${encodeURIComponent(f.p)}&v=${f.v||0}&t=${T}`;
let tt;function toast(m){$("toast").textContent=m;$("toast").style.display="block";clearTimeout(tt);tt=setTimeout(()=>$("toast").style.display="none",4500)}
const fail=e=>toast(e instanceof TypeError?"Photo Picker is no longer running. Start it again, your selection is saved.":"That did not work: "+e.message);
const isUp=p=>base(p).toLowerCase()==="uploads"&&p!==S.root;
const plural=(n,w)=>n.toLocaleString("en")+" "+w+(n===1?"":"s");
function el(t,c,x){const e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e}

async function loadTree(first){
  const j=await get("/api/tree");S=j;
  if(first){sel=new Set(j.selected);done=new Set(j.done);Object.assign(prefs,j.prefs);applyPrefs()}
  $("root").textContent=j.root?base(j.root)||j.root:"No folder chosen";$("root").title=j.root||"";
  const own=j.folders.filter(f=>!isUp(f[0])),sum=l=>l.reduce((a,f)=>a+f[1],0),tot=sum(own),ups=sum(j.folders)-tot;
  $("scan").textContent=!j.root?"":!j.ok?"This folder is not available. Is the drive connected?":(j.running?"Scanning: ":"")+plural(tot,"photo")+" in "+plural(own.length,"folder")+(ups?", "+ups.toLocaleString("en")+" in uploads":"")+(j.errors?". "+plural(j.errors,"folder")+" could not be read":"");
  drawTree();drawBar();
  if(!folder&&!review&&j.folders.length){const has=j.last&&j.folders.some(f=>f[0]===j.last);if(has)open_(j.last);else if(!j.running||!j.last)open_((own[0]||j.folders[0])[0])}
  if(!folder&&!review)emptyState();
  if(j.running)setTimeout(()=>loadTree().catch(fail),700);
}
function emptyState(){
  const e=$("empty");e.hidden=files.length>0;if(files.length)return;e.replaceChildren();
  const b=(t,d,btn)=>{e.append(el("b","",t),el("div","",d));if(btn){const x=el("button","main","Choose folder");x.onclick=choose;e.append(x)}};
  if(review)b("Nothing selected yet","Go to a folder and press space on the pictures you like.");
  else if(!S.root)b("Choose the folder with your pictures","For example an external drive, or one year on it. Subfolders are included.",1);
  else if(!S.ok)b("Folder not available","Connect the drive and reload this page, or choose another folder.",1);
  else if(S.running)b("Looking for pictures","Folders appear on the left as they are found.");
  else if(folder)b("No pictures left here","Pick another folder on the left, or press D for the next one.");
  else b("No pictures found","There are no photos in this folder or its subfolders.",1);
}
// processed = everything in a folder marked as done, plus every photo already moved to uploads
function drawProgress(){
  let all=0,ok=0;for(const[p,n]of S.folders){all+=n;if(isUp(p)||done.has(p))ok+=n}
  $("prog").hidden=!S.root||!S.ok||S.running||!all;if(!all)return;
  const x=ok/all*100,t=(ok&&x<.1?"<0.1":x<10?String(Math.floor(x*10)/10):Math.floor(x))+"%";   // rounds down, so 100% means all
  $("ptext").replaceChildren(el("b","",t),` processed (${ok.toLocaleString("en")} of ${all.toLocaleString("en")})`);
  $("ptext").title="Photos in folders you marked as done, plus photos already in uploads";
  $("pbar").firstChild.style.width=x+"%";$("pbar").setAttribute("aria-valuenow",Math.floor(x));
}
function drawTree(){
  drawProgress();
  const rootLen=S.root?S.root.replace(/\/$/,"").length:0,nodes=new Map,picked={};
  for(const p of sel)picked[dir(p)]=(picked[dir(p)]||0)+1;
  const add=(p,n)=>{if(!nodes.has(p))nodes.set(p,{p,n:0,kids:[]});const x=nodes.get(p);if(n!=null)x.n=n;return x};
  for(const[p,n]of S.folders){let c=add(p,n);while(c.p.length>rootLen&&c.p!==S.root){const up=dir(c.p),had=nodes.has(up),u=add(up);if(!u.kids.includes(c))u.kids.push(c);if(had)break;c=u}}
  const out=document.createDocumentFragment();
  const deep=x=>(picked[x.p]||0)+x.kids.reduce((a,k)=>a+deep(k),0);
  const draw=(x,d)=>{
    const r=el("div","row"+(x.p===folder&&!review?" on":"")+(done.has(x.p)?" done":"")+(isUp(x.p)?" up":""));r.style.paddingLeft=6+d*14+"px";r.title=x.p;r.oncontextmenu=e=>folderMenu(e,x.p,r);
    const closed=shut.has(x.p),tw=el("span","tw",x.kids.length?(closed?"▸":"▾"):"");
    const tog=()=>{closed?shut.delete(x.p):shut.add(x.p);drawTree()};
    tw.onclick=e=>{if(x.kids.length){e.stopPropagation();tog()}};
    const s=closed?deep(x):picked[x.p]||0;
    r.append(tw,el("span","n",(done.has(x.p)?"✓ ":"")+(base(x.p)||x.p)));if(s)r.append(el("span","s",s));if(x.n)r.append(el("span","c",x.n));
    r.onclick=()=>x.n||x.p===folder?open_(x.p):tog();out.append(r);if(!closed)x.kids.forEach(k=>draw(k,d+1))};
  const top=nodes.get(S.root);if(top)draw(top,0);
  const y=$("tree").scrollTop;$("tree").replaceChildren(out);$("tree").scrollTop=y;
}
function drawBar(){
  const n=sel.size,f=new Set([...sel].map(dir)).size;
  $("count").textContent=n?plural(n,"photo")+" selected"+(f>1?" in "+f+" folders":""):"Nothing selected";
  $("move").disabled=!n;$("review").disabled=!n&&!review;$("review").textContent=review?"Back to folder":"Show selected";$("undo").disabled=!S.undo;$("undo").title=S.undo?"Puts "+plural(S.undo,"photo")+" back":"";
}
async function open_(p,keep){
  const no=++loadNo;let j;
  try{j=await get("/api/folder?p="+encodeURIComponent(p))}catch(e){return fail(e)}
  if(no!==loadNo)return;
  const was=keep&&files[cur]?cur:0;review=false;folder=p;files=j.files;sortFiles();
  const e=S.folders.find(f=>f[0]===p);if(e)e[1]=files.length;
  $("title").textContent=base(p)||p;$("title").title=p;$("info").textContent=plural(files.length,"photo");
  const up=isUp(p);document.body.classList.toggle("up",up);
  $("title").textContent=up?base(dir(p))+" / "+base(p):base(p)||p;
  $("reveal").hidden=!up&&!j.uploads;$("reveal").textContent=up?"Show in Finder":j.uploads+" in uploads";
  showGrid(Math.min(was,Math.max(0,files.length-1)));drawTree();drawBar();
  document.querySelector(".row.on")?.scrollIntoView({block:"nearest"});
}
function openReview(){
  loadNo++;review=true;document.body.classList.remove("up");files=[...sel].map(p=>({p,m:0}));$("title").textContent="Selected photos";$("title").title="";$("info").textContent=plural(files.length,"photo");$("reveal").hidden=true;
  showGrid(0);drawTree();drawBar();
}
const cmp=new Intl.Collator("en",{numeric:true,sensitivity:"base"}).compare;
function sortFiles(){files.sort((a,b)=>(prefs.sort==="date"?a.m-b.m:0)||cmp(base(a.p),base(b.p)))}
function showGrid(i){
  cells=files.map((f,i)=>{
    const c=el("div","cell"),im=el("img"),t=el("button","tick","✓");c.dataset.n=base(f.p);c.title=base(f.p);t.tabIndex=-1;t.setAttribute("aria-label","Select "+base(f.p));
    im.loading="lazy";im.draggable=false;im.alt=base(f.p);im.onerror=()=>c.classList.add("bad");im.src=src(f,"thumb");
    t.onclick=e=>{e.stopPropagation();focus(i);toggle([i])};t.ondblclick=e=>e.stopPropagation();
    c.onclick=e=>{if(e.shiftKey)focus(i,1);else if(e.metaKey||e.ctrlKey){hl.has(i)&&hl.size>1?hl.delete(i):hl.add(i);cur=anchor=i;paint()}else focus(i)};
    c.ondblclick=()=>openView([i]);c.append(im,t);return c});
  $("grid").replaceChildren(...cells);$("wrap").scrollTop=0;emptyState();if(files.length)focus(i);else hl.clear();
}
function focus(i,extend){
  cur=Math.max(0,Math.min(files.length-1,i));hl.clear();
  if(extend)for(let k=Math.min(anchor,cur);k<=Math.max(anchor,cur);k++)hl.add(k);else{anchor=cur;hl.add(cur)}
  paint();cells[cur]?.scrollIntoView({block:"nearest"});
}
function paint(){cells.forEach((c,i)=>{c.classList.toggle("sel",sel.has(files[i].p));c.classList.toggle("cur",i===cur);c.classList.toggle("hl",hl.has(i)&&hl.size>1)})}
let queue=Promise.resolve();
function toggle(ix){
  if(!review&&folder&&isUp(folder))return toast("These photos are already in uploads");
  const ps=ix.map(i=>files[i].p);if(!ps.length)return;const on=ps.some(p=>!sel.has(p));
  ps.forEach(p=>on?sel.add(p):sel.delete(p));paint();if(view)paintView();drawTree();drawBar();
  queue=queue.then(()=>post("/api/select",{paths:ps,on})).catch(fail);
}
const cols=()=>getComputedStyle($("grid")).gridTemplateColumns.split(" ").length;

function openView(ix){if(!files.length)return;view={ix,k:0,n:ix.length};zoomFrom=null;$("view").classList.add("on");drawView()}
function closeView(){if(zoomFrom){const i=view.ix[view.k];view=zoomFrom;zoomFrom=null;const k=view.ix.indexOf(i);if(k>=0)view.k=k;return drawView()}
  const i=view.ix[view.k];view=null;$("view").classList.remove("on");$("set").replaceChildren();focus(i)}
const run=(s,n)=>Array.from({length:Math.min(n,files.length-s)},(_,i)=>s+i);
function drawView(){
  const n=view.ix.length,w=innerWidth-20,h=innerHeight-80;let best=1,area=0;
  for(let c=1;c<=n;c++){const r=Math.ceil(n/c),cw=w/c,ch=h/r;for(const a of[1.5,.67]){const x=Math.min(cw,ch*a),s=x*x/a;if(s>area*1.001){area=s;best=c}}}
  view.c=best;$("set").style.gridTemplate=`repeat(${Math.ceil(n/best)},minmax(0,1fr))/repeat(${best},minmax(0,1fr))`;
  $("set").replaceChildren(...view.ix.map((i,k)=>{
    const f=files[i],b=el("div","big"),im=el("img"),t=el("button","tick","✓");t.tabIndex=-1;b.dataset.n=base(f.p);
    b.style.backgroundImage=`url("${src(f,"thumb")}")`;im.alt=base(f.p);im.onload=()=>b.style.backgroundImage="none";im.onerror=()=>{im.style.display="none"};im.src=src(f,"big");
    b.onclick=()=>{view.k=k;toggle([i])};b.append(im,t);return b}));
  paintView();const last=view.ix[n-1];for(const i of run(last+1,Math.min(view.n,6)))new Image().src=src(files[i],"big");
}
function paintView(){[...$("set").children].forEach((b,k)=>{b.classList.toggle("sel",sel.has(files[view.ix[k]].p));b.classList.toggle("cur",k===view.k&&view.ix.length>1)});
  const i=view.ix[view.k];$("vname").textContent=`${base(files[i].p)}  (${i+1} of ${files.length})`}
function jump(d){const n=view.n;
  if(d>0){const s=view.ix[view.ix.length-1]+1;if(s>=files.length)return toast("That was the last picture here");view.ix=run(s,n);view.k=0}
  else{const e=view.ix[0];if(e<=0)return toast("This is the first picture");const s=Math.max(0,e-n);view.ix=run(s,Math.min(n,e-s));view.k=view.ix.length-1}
  drawView()}
function step(d){const k=view.k+d;if(k>=0&&k<view.ix.length){view.k=k;paintView()}else if(Math.abs(d)===1)jump(d)}
function resize(d){const n=Math.max(1,Math.min(12,view.ix.length+d)),i=view.ix[view.k];let s=n<view.ix.length?(n===1?i:view.ix[0]):view.ix[0];s=Math.max(0,Math.min(s,files.length-n));view.ix=run(s,n);view.n=n;view.k=Math.max(0,view.ix.indexOf(i));zoomFrom=null;drawView()}

async function nextFolder(){
  if(!folder||review)return;if(!isUp(folder)){done.add(folder);await post("/api/done",{path:folder,on:true}).catch(fail)}
  const l=S.folders.filter(f=>f[0]===folder||f[1]>0&&!isUp(f[0])),i=l.findIndex(f=>f[0]===folder),n=[...l.slice(i+1),...l.slice(0,i)].find(f=>!done.has(f[0])&&!isUp(f[0]));
  if(n)open_(n[0]);else{drawTree();toast("All folders are done")}
}
function askMove(){
  if(!sel.size)return;const by={};for(const p of sel)(by[dir(p)]??=[]).push(p);
  const d=$("dlg"),ks=Object.keys(by).sort(cmp),ul=el("ul");ks.forEach(k=>{const li=el("li","",base(k)+": "+by[k].length);li.title=k+"/uploads";ul.append(li)});
  const btn=(t,c,f)=>{const b=el("button",c,t);b.onclick=()=>{d.close();f?.()};return b},bs=el("div","btns");
  bs.append(btn("Cancel"));if(ks.length>1&&!review&&by[folder])bs.append(btn("Only this folder ("+by[folder].length+")","",()=>doMove(by[folder])));
  const go=btn("Move "+plural(sel.size,"photo"),"main",()=>doMove([...sel]));bs.append(go);
  d.replaceChildren(el("h2","","Move "+plural(sel.size,"photo")+" to uploads?"),el("div","dim","Each photo goes into an uploads folder inside its own folder. You can undo this."),ul,bs);d.showModal();go.focus();
}
async function refresh(){if(review){review=false}const p=folder;sel=new Set((await get("/api/tree")).selected);await loadTree();if(p)await open_(isUp(p)&&!S.folders.some(f=>f[0]===p)?dir(p):p,1)}
async function doMove(ps){
  if(busy)return;busy=true;$("move").disabled=true;
  try{await queue;const r=await post("/api/move",{paths:ps});await refresh();
    toast("Moved "+plural(r.moved,"photo")+(r.missing?". "+plural(r.missing,"photo")+" could not be found":"")+(r.failed.length?". "+r.failed.length+" failed: "+r.failed[0][1]:""))}catch(e){fail(e)}
  busy=false;drawBar();
}
async function doUndo(){
  if(busy)return;busy=true;$("undo").disabled=true;
  try{await queue;const r=await post("/api/undo");await refresh();toast("Put "+plural(r.restored,"photo")+" back, still selected"+(r.failed.length?". "+r.failed.length+" could not be restored: "+r.failed[0][1]:""))}catch(e){fail(e)}
  busy=false;drawBar();
}
async function choose(){
  toast("Choose the folder in the window that opens");
  try{const r=await post("/api/choose");if(r.root){folder=null;review=false;files=[];$("title").textContent=$("info").textContent="";$("reveal").hidden=true;showGrid(0);await loadTree()}}catch(e){fail(e)}
}
function applyPrefs(){document.documentElement.style.setProperty("--cell",prefs.cell+"px");$("size").value=prefs.cell;$("sort").value=prefs.sort}
let menuPath=null;
function closeMenu(){$("menu").hidden=true;document.querySelector(".row.ctx")?.classList.remove("ctx")}
function folderMenu(e,p,r){
  e.preventDefault();closeMenu();menuPath=p;r.classList.add("ctx");const m=$("menu");m.hidden=false;
  m.style.left=Math.min(e.clientX,innerWidth-m.offsetWidth-8)+"px";m.style.top=Math.min(e.clientY,innerHeight-m.offsetHeight-8)+"px";
}
$("menu").firstChild.onclick=()=>{closeMenu();post("/api/reveal",{path:menuPath}).catch(fail)};
document.addEventListener("mousedown",e=>{if(!e.target.closest("#menu"))closeMenu()},true);
$("tree").addEventListener("scroll",closeMenu);addEventListener("blur",closeMenu);addEventListener("resize",closeMenu);
const savePrefs=()=>post("/api/prefs",prefs).catch(fail);
$("choose").onclick=choose;$("move").onclick=askMove;$("undo").onclick=doUndo;$("vclose").onclick=()=>closeView();
$("review").onclick=()=>review?(folder?open_(folder):(review=false,files=[],showGrid(0),drawBar())):openReview();
$("reveal").onclick=()=>{if(isUp(folder))return post("/api/reveal",{path:folder}).catch(fail);const u=S.folders.find(f=>isUp(f[0])&&dir(f[0])===folder);u?(shut.delete(folder),open_(u[0])):post("/api/rescan").then(()=>loadTree()).catch(fail)};
$("size").oninput=e=>{prefs.cell=+e.target.value;applyPrefs();cells[cur]?.scrollIntoView({block:"nearest"})};$("size").onchange=e=>{savePrefs();e.target.blur()};
$("sort").onchange=e=>{prefs.sort=e.target.value;savePrefs();e.target.blur();sortFiles();showGrid(0)};
addEventListener("resize",()=>view&&drawView());
document.addEventListener("mousedown",e=>{if(e.target.closest(".tick"))e.preventDefault()},true);
document.addEventListener("click",e=>e.target.closest("button")?.blur(),true);
addEventListener("keydown",e=>{
  if($("dlg").open||e.metaKey||e.ctrlKey||e.altKey||/^(INPUT|SELECT)$/.test(e.target.tagName))return;
  const b=e.target.closest?.("button");
  if(b&&(b.classList.contains("tick")||e.key.startsWith("Arrow")))b.blur();
  else if(b&&(e.key===" "||e.key==="Enter"))return;
  const k=e.key;let hit=true;
  if(!$("menu").hidden){closeMenu();if(k==="Escape")return e.preventDefault()}
  if(k==="m"||k==="M"){e.preventDefault();if(e.repeat||busy)return;if(!sel.size)return toast("Nothing selected yet");if(view){zoomFrom=null;closeView()}return askMove()}
  if(view){
    if(k===" "){if(!e.repeat)toggle([view.ix[view.k]])}
    else if(k==="ArrowRight")e.shiftKey?jump(1):step(1);else if(k==="ArrowLeft")e.shiftKey?jump(-1):step(-1);
    else if(k==="ArrowDown"){if(view.ix.length>1)step(view.c)}else if(k==="ArrowUp"){if(view.ix.length>1)step(-view.c)}
    else if(k==="+"||k==="=")resize(1);else if(k==="-")resize(-1);
    else if(k==="Escape")closeView();
    else if(k==="Enter"){if(e.repeat);else if(view.ix.length>1){const v=view;view={ix:[v.ix[v.k]],k:0,n:1};zoomFrom=v;drawView()}else closeView()}
    else hit=false;
  }else if(!files.length){if(k==="d"||k==="D")nextFolder();else hit=false}
  else if(k===" "){if(!e.repeat)toggle([...hl])}
  else if(k==="Enter"){if(!e.repeat)openView([...hl].sort((a,b)=>a-b).slice(0,12)),hl.size>12&&toast("Showing the first 12")}
  else if(k==="ArrowRight")focus(cur+1,e.shiftKey);else if(k==="ArrowLeft")focus(cur-1,e.shiftKey);
  else if(k==="ArrowDown")focus(cur+cols(),e.shiftKey);else if(k==="ArrowUp"){if(cur>=cols())focus(cur-cols(),e.shiftKey)}
  else if(k==="Home")focus(0,e.shiftKey);else if(k==="End")focus(files.length-1,e.shiftKey);
  else if(k==="Escape")focus(cur);
  else if(k==="d"||k==="D")nextFolder();else hit=false;
  if(hit)e.preventDefault();
});
loadTree(true).catch(fail);
</script></body></html>
"""


def main():
    server = None
    for port in PORTS:
        url = "http://127.0.0.1:%d/" % port
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            try:
                with urllib.request.urlopen(url + "ping", timeout=2) as r:
                    if json.load(r).get("app") == "photo-picker":
                        print("Photo Picker is already running, opening it.")
                        subprocess.run(["open", url])
                        return
            except Exception:
                pass
    if not server:
        sys.exit("Photo Picker could not start: no free port.")
    server.daemon_threads = True
    if os.path.exists(os.path.join(DATA, "state.json")):  # spare copy of selection and completed folders
        save("state.backup.json", STATE)
    if len(sys.argv) > 1:
        STATE["root"] = os.path.abspath(sys.argv[1])
    if STATE["root"] and os.path.isdir(STATE["root"]):
        SCAN.start(STATE["root"])
    threading.Thread(target=prune_cache, daemon=True).start()
    print("Photo Picker is running at %s\nKeep this window open. Close it when you are done." % url)
    if not os.environ.get("PHOTO_PICKER_NO_OPEN"):
        subprocess.run(["open", url])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
