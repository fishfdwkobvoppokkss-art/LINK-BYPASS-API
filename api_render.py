"""
SHUVO API — Render deployment entry point
Run: gunicorn api_render:app --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120
Needs in same directory: sessions.py  config.py  nick_bypass.py  keystore.py
"""

from flask import Flask, request, jsonify
from functools import wraps
import os, sys, time, threading, uuid
import requests as http_requests

sys.path.insert(0, os.path.dirname(__file__))

from sessions import ALL_SESSIONS
from config import API_ID, API_HASH, VALID_API_KEYS
from nick_bypass import Bypasser
import keystore

app = Flask(__name__)

print("SHUVO API Starting...")

bypassers: list[Bypasser] = []

for i, sess in enumerate(ALL_SESSIONS):
    try:
        print(f"Connecting account {i+1}...")
        bp = Bypasser(sess, API_ID, API_HASH, account_index=i)
        if bp.is_ready():
            bypassers.append(bp)
            print(f"Account {i+1} ready!")
        else:
            print(f"Account {i+1}: not authorized")
    except Exception as e:
        print(f"Account {i+1} failed: {e}")

print(f"Active accounts: {len(bypassers)}/{len(ALL_SESSIONS)}")

key_info = keystore.stats()
print(f"Keys: {key_info['active_keys']} active (+{len(VALID_API_KEYS)} master)")


_tasks: dict = {}
_tasks_lock  = threading.Lock()


def _new_task() -> str:
    tid = str(uuid.uuid4())[:12]
    with _tasks_lock:
        _tasks[tid] = {"status": "pending", "result": None, "created_at": time.time()}
    return tid


def _set_task_result(tid: str, result: dict):
    with _tasks_lock:
        if tid in _tasks:
            _tasks[tid]["status"]      = "done" if result.get("success") else "failed"
            _tasks[tid]["result"]      = result
            _tasks[tid]["finished_at"] = time.time()


def _cleanup_tasks():
    while True:
        time.sleep(300)
        cutoff = time.time() - 600
        with _tasks_lock:
            old = [k for k, v in _tasks.items() if v["created_at"] < cutoff]
            for k in old:
                del _tasks[k]

threading.Thread(target=_cleanup_tasks, daemon=True).start()


def _available() -> list[Bypasser]:
    active = [b for b in bypassers]
    active.sort(key=lambda b: b.last_used)
    return active


def _do_bypass(url: str) -> dict:
    accounts = _available()
    if not accounts:
        return {"success": False, "error": "No active accounts available."}

    start = time.time()

    winner      = [None]
    winner_lock = threading.Lock()
    done_event  = threading.Event()

    def _run_account(bp: Bypasser, method: str):
        acc = bp.account_index + 1
        bot = "DZHQ group" if method == "group" else "DM bot"
        print(f"[parallel] acc {acc} → {bot} | {url[:60]}")
        result = bp.bypass_group(url) if method == "group" else bp.bypass_dm(url)
        if result:
            with winner_lock:
                if winner[0] is None:
                    winner[0] = (result, acc, bot)
            done_event.set()
            print(f"[parallel] acc {acc} WON via {bot} in {round(time.time()-start,1)}s")
        else:
            print(f"[parallel] acc {acc} failed via {bot}")
            done_event.set()

    pairs = [
        (accounts[0], "group"),
        (accounts[1] if len(accounts) > 1 else accounts[0], "dm"),
    ]

    threads = []
    for bp, method in pairs:
        t = threading.Thread(target=_run_account, args=(bp, method), daemon=True)
        threads.append(t)
        t.start()

    done_event.wait(timeout=45)

    with winner_lock:
        if winner[0]:
            bypassed, acc_used, bot_used = winner[0]
            return {
                "success":      True,
                "original":     url,
                "bypassed":     bypassed,
                "account_used": acc_used,
                "bot_used":     bot_used,
                "elapsed_sec":  round(time.time() - start, 1),
            }

    used_indices = {p[0].account_index for p in pairs}
    fallbacks    = [b for b in accounts if b.account_index not in used_indices]

    for bp in fallbacks:
        acc = bp.account_index + 1
        print(f"[fallback] acc {acc} sequential | {url[:60]}")
        result = bp.bypass(url)
        if result:
            return {
                "success":      True,
                "original":     url,
                "bypassed":     result,
                "account_used": acc,
                "bot_used":     "fallback-sequential",
                "elapsed_sec":  round(time.time() - start, 1),
            }

    return {
        "success":     False,
        "error":       "All bypass attempts failed.",
        "elapsed_sec": round(time.time() - start, 1),
    }


def _async_worker(tid: str, url: str, callback_url: str | None):
    result = _do_bypass(url)
    result["task_id"] = tid
    _set_task_result(tid, result)
    if callback_url:
        try:
            http_requests.post(callback_url, json=result, timeout=15,
                               headers={"Content-Type": "application/json", "X-Task-ID": tid})
            print(f"[webhook] Delivered {tid} → {callback_url}")
        except Exception as e:
            print(f"[webhook] Failed {tid}: {e}")


def _key():
    return request.headers.get("X-API-Key") or request.args.get("key")


def require_key(f):
    @wraps(f)
    def w(*a, **kw):
        k = _key()
        if not k or not keystore.is_valid(k, VALID_API_KEYS):
            return jsonify({"error": "Invalid or missing API key", "success": False}), 401
        keystore.record_usage(k, VALID_API_KEYS)
        return f(*a, **kw)
    return w


def require_master(f):
    @wraps(f)
    def w(*a, **kw):
        k = _key()
        if not k or not keystore.is_master(k, VALID_API_KEYS):
            return jsonify({"error": "Master key required", "success": False}), 403
        return f(*a, **kw)
    return w


def _parse_request():
    if request.method == "POST":
        d = request.get_json() or {}
        return d.get("url", "").strip(), d.get("callback_url", "").strip() or None
    return (request.args.get("url") or "").strip(), (request.args.get("callback_url") or "").strip() or None


@app.route("/api/bypass", methods=["GET", "POST"])
@require_key
def bypass():
    url, callback_url = _parse_request()
    if not url:
        return jsonify({"error": "Missing url", "success": False}), 400
    if not url.startswith("http"):
        return jsonify({"error": "Invalid URL", "success": False}), 400

    if callback_url:
        tid = _new_task()
        threading.Thread(target=_async_worker, args=(tid, url, callback_url), daemon=True).start()
        return jsonify({"queued": True, "task_id": tid, "poll_url": f"/api/task/{tid}"})

    result = _do_bypass(url)
    code   = 200 if result.get("success") else (503 if "No active" in result.get("error", "") else 500)
    return jsonify(result), code


@app.route("/api/bypass/async", methods=["GET", "POST"])
@require_key
def bypass_async():
    url, callback_url = _parse_request()
    if not url:
        return jsonify({"error": "Missing url", "success": False}), 400
    if not url.startswith("http"):
        return jsonify({"error": "Invalid URL", "success": False}), 400

    tid = _new_task()
    threading.Thread(target=_async_worker, args=(tid, url, callback_url), daemon=True).start()
    return jsonify({"queued": True, "task_id": tid, "poll_url": f"/api/task/{tid}", "callback_url": callback_url})


@app.route("/api/task/<tid>", methods=["GET"])
@require_key
def task_status(tid: str):
    with _tasks_lock:
        task = _tasks.get(tid)
    if not task:
        return jsonify({"error": "Task not found or expired", "task_id": tid}), 404
    resp = {"task_id": tid, "status": task["status"], "created_at": task["created_at"]}
    if task["status"] != "pending":
        resp["result"]      = task["result"]
        resp["finished_at"] = task.get("finished_at")
    return jsonify(resp)


@app.route("/api/status", methods=["GET"])
@require_key
def status():
    accs = []
    for bp in bypassers:
        accs.append({
            "account":   bp.account_index + 1,
            "success":   bp.success_count,
            "fail":      bp.fail_count,
            "bot_stats": bp.bot_stats,
            "last_used": round(time.time() - bp.last_used, 1),
        })
    with _tasks_lock:
        pending = sum(1 for t in _tasks.values() if t["status"] == "pending")
    return jsonify({
        "api":             "SHUVO ULTIMATE",
        "status":          "online",
        "active_accounts": len(bypassers),
        "total_sessions":  len(ALL_SESSIONS),
        "pending_tasks":   pending,
        "keys":            keystore.stats(),
        "accounts":        accs,
    })


@app.route("/api/keys/add", methods=["POST"])
@require_master
def keys_add():
    d     = request.get_json() or {}
    label = (d.get("label") or "").strip()
    if not label:
        return jsonify({"error": "Missing label", "success": False}), 400
    prefix          = (d.get("prefix") or "SHUVO").strip().upper()
    expires_seconds = d.get("expires_seconds")
    if expires_seconds is not None:
        try:
            expires_seconds = int(expires_seconds)
            if expires_seconds <= 0:
                expires_seconds = None
        except (ValueError, TypeError):
            expires_seconds = None
    entry = keystore.add_key(label, prefix, expires_seconds=expires_seconds)
    return jsonify({"success": True, **entry})


@app.route("/api/keys/list", methods=["GET"])
@require_master
def keys_list():
    master = [{"key": k, "label": "MASTER", "active": True} for k in VALID_API_KEYS]
    return jsonify({"success": True, "master_keys": master, "user_keys": keystore.list_keys()})


@app.route("/api/keys/delete", methods=["POST"])
@require_master
def keys_delete():
    d = request.get_json() or {}
    k = (d.get("key") or "").strip()
    if not k:
        return jsonify({"error": "Missing key", "success": False}), 400
    if keystore.is_master(k, VALID_API_KEYS):
        return jsonify({"error": "Cannot delete master key", "success": False}), 400
    return jsonify({"success": keystore.delete_key(k)})


@app.route("/api/keys/toggle", methods=["POST"])
@require_master
def keys_toggle():
    d = request.get_json() or {}
    k, active = (d.get("key") or "").strip(), d.get("active")
    if not k or active is None:
        return jsonify({"error": "Missing key or active", "success": False}), 400
    return jsonify({"success": keystore.toggle_key(k, bool(active))})


@app.route("/api/healthz", methods=["GET"])
def healthz():
    return jsonify({"status": "ok"})


@app.route("/", methods=["GET"])
@app.route("/api", methods=["GET"])
@app.route("/api/", methods=["GET"])
def home():
    return jsonify({
        "name":            "SHUVO API",
        "status":          "running",
        "active_accounts": len(bypassers),
        "endpoints": {
            "bypass":       "GET /api/bypass?url=LINK&key=KEY",
            "bypass_async": "GET /api/bypass/async?url=LINK&key=KEY",
            "task_status":  "GET /api/task/<id>?key=KEY",
            "status":       "GET /api/status?key=KEY",
        },
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port, threaded=True)
