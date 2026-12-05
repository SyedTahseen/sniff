"""
Sniffies API wrapper.
Uses curl_cffi to impersonate Chrome TLS fingerprint (avoids Cloudflare blocks).
"""

import json
import threading
import time
from datetime import datetime, timezone

try:
    from curl_cffi import requests as cf_requests
    _IMPERSONATE = "chrome110"
except ImportError:
    import requests as cf_requests  # type: ignore
    _IMPERSONATE = None

import db

REFRESH_URL   = "https://uswapi2.sniffies.com/api/refresh"
CONV_URL      = "https://uswapi2.sniffies.com/api/conversation/new"
CONVLIST_URL  = "https://uswapi2.sniffies.com/api/conversations/more"
IS_HUMAN_URL  = "https://uswapi.sniffies.com/aapi/isHuman"

_local = threading.local()

def _session():
    s = getattr(_local, "session", None)
    if s is None:
        if _IMPERSONATE:
            from curl_cffi import requests as _r
            s = _r.Session()
        else:
            import requests as _r  # type: ignore
            s = _r.Session()
        _local.session = s
    return s

import re as _re

def _persist_cookies(resp):
    """Persist all rotated cookies (access_token, AWSALBTG, __cf_bm) back to DB."""
    old_cookie = db.get_config("cookie", "")
    updated = old_cookie
    for name in ("access_token", "AWSALBTG", "AWSALBTGCORS", "__cf_bm"):
        val = resp.cookies.get(name)
        if val:
            if f"{name}=" in updated:
                updated = _re.sub(rf'{name}=[^;]*', f'{name}={val}', updated)
            else:
                updated = updated.rstrip("; ") + f"; {name}={val}"
    if updated != old_cookie:
        db.set_config("cookie", updated)

def _get(url: str, timeout: int = 15, webview: bool = False):
    """GET request — used for isHuman and similar WebView endpoints."""
    h = db.get_headers(webview=webview)
    kwargs = dict(headers=h, timeout=timeout)
    if _IMPERSONATE:
        kwargs["impersonate"] = _IMPERSONATE
    resp = _session().get(url, **kwargs)
    _persist_cookies(resp)
    return resp

def _post(url: str, payload: dict, timeout: int = 15, webview: bool = False):
    """POST request. Set webview=True for uswapi2 and /aapi/* endpoints."""
    h = db.get_headers(webview=webview)
    if not webview:
        h["Content-Type"] = "application/json"
    kwargs = dict(data=json.dumps(payload), headers=h, timeout=timeout)
    if _IMPERSONATE:
        kwargs["impersonate"] = _IMPERSONATE
    resp = _session().post(url, **kwargs)
    _persist_cookies(resp)
    return resp

def call_is_human():
    """
    Call /aapi/isHuman to get the Cloudflare __cf_bm cookie.
    The real app does this after authentication and before hitting
    the conversation/refresh endpoints. Without __cf_bm, Cloudflare
    starts blocking after a few requests.
    """
    try:
        _get(IS_HUMAN_URL, webview=True)
    except Exception:
        pass  # non-fatal — best effort

def _build_refresh_payload(lat: float, lng: float, radius: str) -> dict:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    return {
        "timeThreshold":   now,
        "physicalLocation": {"lat": lat, "lng": lng},
        "virtualLocation":  {"lat": lat, "lng": lng},
        "placeRadius": radius,
        "currentConversationUserIds": [],
        "otherConversationUserIds":   [],
        "filters": {
            "BASIC_FILTERS": {
                "GUYS_WITH_PHOTOS": db.get_config("filter_photos", "true") == "true",
                "CONNECTED_NOW":    False,   # fetch all; we filter in-bot
            }
        },
        "privateExtendedProfile": {
            "stats": {
                "age":        int(db.get_config("age", "22") or 22),
                "heightInCm": int(db.get_config("height_cm", "175") or 175),
                "weightInKg": None,
                "endowment":  {"lengthInCm": None, "isCut": None},
                "body":       None,
            },
            "sexuality": {
                "gender":     db.get_config("gender", "man") or "man",
                "spectrum":   None,
                "attitude":   None,
                "expression": [],
            },
            "identity":  {"gender": None, "ethnicity": None},
            "scene": {
                "hosting": [], "public": [], "attraction": [],
                "fetishes": [], "kinks": [], "action": [], "interaction": [],
            },
            "health": {
                "protection": None, "hivStatus": None,
                "immunizations": [], "drugAbuse": [], "carrying": [],
            },
        },
        "chatDataTimeThreshold": 1796313895491,
    }

# ─── Public API ───────────────────────────────────────────────

def fetch_map_users(online_only: bool = False) -> list:
    loc = db.location_get_active()
    if loc:
        lat, lng, radius = loc["lat"], loc["lng"], loc["radius"]
    else:
        lat, lng, radius = 33.8599, -118.2383, "11.7"

    payload = _build_refresh_payload(lat, lng, radius)
    # uswapi2.sniffies.com uses the WebView Chrome UA — Dalvik gets blocked
    resp = _post(REFRESH_URL, payload, webview=True)
    resp.raise_for_status()
    visitors = resp.json().get("nearbyVisitors", {}).get("visitors", [])
    if online_only:
        visitors = [v for v in visitors if v.get("data", {}).get("isBroadcasting", False)]
    return visitors

def fetch_conversations() -> list:
    """Pages through /api/conversations/more. Returns conversations where
    the other person replied last, excluding spam/denied/deleted threads."""
    my_id    = db.get_config("my_user_id", "")
    earliest = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    all_convos: list = []

    for _ in range(20):  # max pages
        payload = {"earliestLoadedConversationTimestamp": earliest}
        # uswapi2.sniffies.com requires WebView UA
        resp = _post(CONVLIST_URL, payload, webview=True)
        resp.raise_for_status()
        convos = resp.json().get("conversations", [])
        if not convos:
            break
        all_convos.extend(convos)
        earliest = convos[-1].get("createdAt", earliest)
        if len(convos) < 25:
            break
        time.sleep(0.5)

    result = []
    for c in all_convos:
        # Skip if we sent the last message (they haven't replied yet)
        last = c.get("lastSentMessage") or {}
        if last.get("author", "") == my_id:
            continue

        # Skip spam / denied
        if c.get("isSpam") or c.get("isDenied"):
            continue

        # FIX: skip conversations the partner already deleted.
        # deletedConversationMarker is a list of {user, date} objects.
        # If any entry belongs to someone other than us, they deleted it.
        deleted_markers = c.get("deletedConversationMarker") or []
        if any(m.get("user", "") != my_id for m in deleted_markers):
            continue

        partner = next((p for p in c.get("participants", []) if p != my_id), None)
        if partner:
            c["_partner"] = partner
            result.append(c)
    return result

def send_to_user(uid: str, message: str) -> tuple[bool, str]:
    """Open a new conversation and send a message."""
    payload = {
        "userIdTo":          uid,
        "global":            False,
        "conversationId":    None,
        "file":              None,
        "body":              message,
        "forcePhoneMessage": False,
    }
    # CONV_URL is on uswapi2 — requires WebView UA
    resp = _post(CONV_URL, payload, webview=True)
    if resp.status_code in (200, 201):
        return True, ""
    return False, f"HTTP {resp.status_code}"

def send_to_conv(conv_id: str, partner_id: str, message: str) -> tuple[bool, str]:
    """Reply into an existing conversation thread."""
    payload = {
        "userIdTo":          partner_id,
        "global":            False,
        "conversationId":    conv_id,
        "file":              None,
        "body":              message,
        "forcePhoneMessage": False,
    }
    # CONV_URL is on uswapi2 — requires WebView UA
    resp = _post(CONV_URL, payload, webview=True)
    if resp.status_code in (200, 201):
        return True, ""
    return False, f"HTTP {resp.status_code}"
