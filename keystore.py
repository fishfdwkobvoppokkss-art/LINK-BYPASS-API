"""
API Key management — keys.json  (with expiry support)
"""

import json
import os
import time
import threading
import secrets

KEYS_FILE = os.path.join(os.path.dirname(__file__), "keys.json")
_lock = threading.Lock()


def _load() -> dict:
    if not os.path.exists(KEYS_FILE):
        return {}
    try:
        with open(KEYS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save(data: dict):
    with open(KEYS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def generate_key(prefix: str = "SHUVO") -> str:
    rand = secrets.token_hex(6).upper()
    return f"{prefix}_{rand}"


def is_valid(key: str, master_keys: list) -> bool:
    if key in master_keys:
        return True
    with _lock:
        data = _load()
        entry = data.get(key)
        if not entry:
            return False
        if not entry.get("active", True):
            return False
        expires_at = entry.get("expires_at")
        if expires_at is not None and time.time() > expires_at:
            return False
        return True


def is_master(key: str, master_keys: list) -> bool:
    return key in master_keys


def record_usage(key: str, master_keys: list):
    if key in master_keys:
        return
    with _lock:
        data = _load()
        if key in data:
            data[key]["usage_count"] = data[key].get("usage_count", 0) + 1
            data[key]["last_used"]   = time.time()
            _save(data)


def add_key(label: str, prefix: str = "SHUVO", expires_seconds: int | None = None) -> dict:
    key        = generate_key(prefix)
    expires_at = (time.time() + expires_seconds) if expires_seconds is not None else None
    entry = {
        "label":       label,
        "created_at":  time.time(),
        "usage_count": 0,
        "last_used":   None,
        "active":      True,
        "expires_at":  expires_at,
    }
    with _lock:
        data = _load()
        data[key] = entry
        _save(data)
    return {"key": key, **entry}


def list_keys() -> list:
    with _lock:
        data = _load()
    now    = time.time()
    result = []
    for key, meta in data.items():
        expires_at = meta.get("expires_at")
        expired    = (expires_at is not None and now > expires_at)
        result.append({
            "key":         key,
            "label":       meta.get("label", ""),
            "active":      meta.get("active", True) and not expired,
            "expired":     expired,
            "usage_count": meta.get("usage_count", 0),
            "last_used":   meta.get("last_used"),
            "created_at":  meta.get("created_at"),
            "expires_at":  expires_at,
        })
    result.sort(key=lambda x: x["created_at"] or 0, reverse=True)
    return result


def delete_key(key: str) -> bool:
    with _lock:
        data = _load()
        if key in data:
            del data[key]
            _save(data)
            return True
    return False


def toggle_key(key: str, active: bool) -> bool:
    with _lock:
        data = _load()
        if key in data:
            data[key]["active"] = active
            _save(data)
            return True
    return False


def stats() -> dict:
    with _lock:
        data = _load()
    now         = time.time()
    total       = len(data)
    active      = sum(
        1 for v in data.values()
        if v.get("active", True) and (v.get("expires_at") is None or now <= v["expires_at"])
    )
    total_usage = sum(v.get("usage_count", 0) for v in data.values())
    return {"total_keys": total, "active_keys": active, "total_usage": total_usage}
