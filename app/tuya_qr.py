"""Tuya / Smart Life QR login and device sync for local control."""

import io
import json
import os
from pathlib import Path

from smart_devices import LIGHT_CATEGORIES

CLIENT_ID = "HA_3y9q4ak7g4ephrvke"
SCHEMA = "haauthorize"
TOKEN_FIELDS = ("t", "uid", "expire_time", "access_token", "refresh_token")


class TuyaCloudError(Exception):
    pass


def default_session_path():
    override = os.environ.get("KINECT_TUYA_SESSION")
    if override:
        return Path(override)
    return Path.home() / ".config" / "tuya-smartlife" / "session.json"


def _atomic_write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(path)


def load_session(path=None):
    session_path = Path(path) if path else default_session_path()
    if not session_path.exists():
        return None
    try:
        data = json.loads(session_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    required = ("user_code", "terminal_id", "endpoint", "token_info")
    if not isinstance(data, dict) or not all(data.get(k) for k in required):
        return None
    return data


def save_session(session, path=None):
    _atomic_write_json(path or default_session_path(), session)


class _SessionListener:
    def __init__(self, session, path):
        self.session = session
        self.path = path

    def update_token(self, token_info):
        self.session["token_info"] = token_info
        save_session(self.session, self.path)


def _import_sharing():
    try:
        import tuya_sharing
    except ImportError as error:
        raise TuyaCloudError(
            "tuya-device-sharing-sdk is not installed. Run: pip install -r requirements.txt"
        ) from error
    return tuya_sharing


def mint_qr_token(user_code):
    """Request a Tuya login QR token and return ``(token, qr_url)``."""
    user_code = (user_code or "").strip()
    if not user_code:
        raise TuyaCloudError("Enter your Smart Life User Code first.")
    tuya_sharing = _import_sharing()
    resp = tuya_sharing.LoginControl().qr_code(CLIENT_ID, SCHEMA, user_code)
    if not resp.get("success"):
        raise TuyaCloudError(f"Could not start QR login [{resp.get('code')}]: {resp.get('msg')}")
    token = resp["result"]["qrcode"]
    return token, f"{SCHEMA}--qrLogin?token={token}"


def qr_png_bytes(content):
    """Render ``content`` into PNG bytes for display in Qt."""
    try:
        import qrcode
    except ImportError as error:
        raise TuyaCloudError("qrcode is not installed. Run: pip install -r requirements.txt") from error
    image = qrcode.make(content)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def poll_login(token, user_code):
    """Check once whether the user confirmed the QR login in Smart Life."""
    tuya_sharing = _import_sharing()
    try:
        ok, info = tuya_sharing.LoginControl().login_result(token, CLIENT_ID, user_code.strip())
    except Exception:
        return None
    if not ok or not isinstance(info, dict):
        return None
    return {
        "client_id": CLIENT_ID,
        "user_code": user_code.strip(),
        "terminal_id": info.get("terminal_id"),
        "endpoint": info.get("endpoint") or info.get("end_point"),
        "token_info": {k: info.get(k) for k in TOKEN_FIELDS},
    }


def fetch_devices(session, session_path=None):
    """Fetch devices and their local keys using an active Tuya sharing session."""
    tuya_sharing = _import_sharing()
    path = Path(session_path) if session_path else default_session_path()
    manager = tuya_sharing.Manager(
        session.get("client_id", CLIENT_ID),
        session["user_code"],
        session["terminal_id"],
        session["endpoint"],
        session["token_info"],
        _SessionListener(session, path),
    )
    homes = manager.home_repository.query_homes() or []
    devices = []
    seen_ids = set()
    for home in homes:
        for dev in manager.device_repository.query_devices_by_home(home.id) or []:
            dev_id = getattr(dev, "id", None)
            local_key = getattr(dev, "local_key", None)
            if not dev_id or not local_key or dev_id in seen_ids:
                continue
            seen_ids.add(dev_id)
            category = getattr(dev, "category", "") or ""
            kind = "bulb" if category in LIGHT_CATEGORIES else "plug"
            devices.append({
                "id": str(dev_id),
                "key": str(local_key),
                "name": str(getattr(dev, "name", None) or dev_id),
                "category": str(category),
                "type": kind,
                "online": bool(getattr(dev, "online", False)),
            })
    return devices


def _unique_name(base, used):
    if base not in used:
        used.add(base)
        return base
    suffix = 2
    while f"{base} {suffix}" in used:
        suffix += 1
    candidate = f"{base} {suffix}"
    used.add(candidate)
    return candidate


def merge_into_config(config_path, cloud_devices):
    """Merge fetched cloud devices into ``smart-devices.json``, keeping bindings."""
    path = Path(config_path)
    if path.exists():
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {"scan_networks": [], "devices": list(raw)}
    else:
        raw = {"scan_networks": [], "devices": []}

    existing = raw.get("devices") or []
    by_id = {e.get("id") or e.get("device_id"): e for e in existing if e.get("id") or e.get("device_id")}
    by_name = {e.get("name"): e for e in existing if e.get("name")}
    cloud_ids = {d["id"] for d in cloud_devices}

    merged = []
    used_names = set()
    matched_existing = set()

    for dev in cloud_devices:
        prev = by_id.get(dev["id"])
        if prev is None:
            candidate = by_name.get(dev["name"])
            if candidate is not None and (candidate.get("id") or candidate.get("device_id")) not in cloud_ids:
                prev = candidate
        if prev is not None:
            matched_existing.add(id(prev))
            entry = dict(prev)
            name = str(prev.get("name") or dev["name"])
            entry["name"] = _unique_name(name, used_names)
            entry["type"] = prev.get("type") or dev["type"]
            entry["id"] = dev["id"]
            entry["key"] = dev["key"]
            entry["category"] = dev["category"]
            entry.setdefault("ip", "auto")
            entry.setdefault("version", 3.5)
            entry.setdefault("bindings", {})
        else:
            entry = {
                "name": _unique_name(dev["name"], used_names),
                "type": dev["type"],
                "category": dev["category"],
                "id": dev["id"],
                "key": dev["key"],
                "ip": "auto",
                "version": 3.5,
                "bindings": {},
            }
        merged.append(entry)

    # Preserve any manually added devices that were not part of this cloud list.
    for prev in existing:
        if id(prev) not in matched_existing:
            entry = dict(prev)
            entry["name"] = _unique_name(str(prev.get("name") or prev.get("id") or "Device"), used_names)
            merged.append(entry)

    raw["devices"] = merged
    _atomic_write_json(path, raw)
    return merged
