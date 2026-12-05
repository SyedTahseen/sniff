"""
Sniffies API wrapper.
Uses curl_cffi to impersonate Chrome TLS fingerprint (avoids Cloudflare blocks).
"""

import json
import logging
import re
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

log = logging.getLogger("sniffies.api")

# Two different subdomains — confirmed from raw bot sniff:
# refresh uses usw.api.sniffies.com, messaging uses uswapi2.sniffies.com
REFRESH_URL  = "https://usw.api.sniffies.com/api/refresh"
CONV_URL     = "https://uswapi2.sniffies.com/api/conversation/new"
CONVLIST_URL = "https://uswapi2.sniffies.com/api/conversations/more"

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

def _update_cookie_from_response(resp):
    """Persist the rotated access_token back to DB.
    Server delivers the new token in TWO places:
      1. Set-Cookie header (standard)
      2. mobile-cookie response header (JSON array) — android app reads this
    We check both so the cookie stays valid across requests.
    """
    old_cookie = db.get_config("cookie", "")

    # Try Set-Cookie first
    new_token = resp.cookies.get("access_token")

    # Also check the mobile-cookie header (JSON array of cookie objects)
    if not new_token:
        mobile_cookie_hdr = resp.headers.get("mobile-cookie", "")
        if mobile_cookie_hdr:
            try:
                cookies_list = json.loads(mobile_cookie_hdr)
                for entry in cookies_list:
                    if "access_token" in entry and entry["access_token"] != "true":
                        new_token = entry["access_token"]
                        break
            except (json.JSONDecodeError, TypeError):
                pass

    if new_token:
        updated = re.sub(r'access_token=[^;]*', f'access_token={new_token}', old_cookie)
        if updated != old_cookie:
            db.set_config("cookie", updated)
            log.debug("access_token rotated and saved")

def _post(url: str, payload: dict, timeout: int = 15, params: dict = None):
    h = db.get_headers()
    kwargs = dict(data=json.dumps(payload), headers=h, timeout=timeout)
    if params:
        kwargs["params"] = params
    if _IMPERSONATE:
        kwargs["impersonate"] = _IMPERSONATE

    log.debug("POST %s  payload_keys=%s", url, list(payload.keys()))
    try:
        resp = _session().post(url, **kwargs)
    except Exception as exc:
        log.error("POST %s  FAILED — %s: %s", url, type(exc).__name__, exc)
        raise

    log.debug("POST %s  → HTTP %s  (%.2fs)", url, resp.status_code,
              getattr(resp, "elapsed", None) and resp.elapsed.total_seconds() or 0)

    if resp.status_code >= 400:
        # Log the full error body so we can see exactly what the server says
        log.warning("POST %s  → HTTP %s\n  Response body: %s",
                    url, resp.status_code, resp.text[:500])

    _update_cookie_from_response(resp)
    return resp

def _build_refresh_payload(lat: float, lng: float, radius) -> dict:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    return {
        "timeThreshold":    now,
        "physicalLocation": {"lat": lat, "lng": lng},
        "virtualLocation":  {"lat": lat, "lng": lng},
        "placeRadius":      str(radius),   # string, e.g. "11.7" — matches sniff exactly
        "currentConversationUserIds": [],
        "otherConversationUserIds":   [],
        "filters": {
            "BASIC_FILTERS": {
                "GUYS_WITH_PHOTOS": db.get_config("filter_photos", "true") == "true",
                "CONNECTED_NOW":    False,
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
        "chatDataTimeThreshold": int(datetime.now(timezone.utc).timestamp() * 1000),
    }

# ─── Public API ───────────────────────────────────────────────

def fetch_map_users(online_only: bool = False) -> list:
    loc = db.location_get_active()
    if loc:
        lat, lng, radius = loc["lat"], loc["lng"], loc["radius"]
        log.debug("fetch_map_users: location=%s lat=%.4f lng=%.4f radius=%s",
                  loc.get("name"), lat, lng, radius)
    else:
        lat, lng, radius = 33.8599, -118.2383, 20
        log.warning("fetch_map_users: no active location saved — using default LA coords")

    payload = _build_refresh_payload(lat, lng, radius)
    resp = _post(REFRESH_URL, payload)
    resp.raise_for_status()
    data = resp.json()
    visitors = data.get("nearbyVisitors", {}).get("visitors", [])
    log.debug("fetch_map_users: got %d total visitors", len(visitors))
    if online_only:
        visitors = [v for v in visitors if v.get("data", {}).get("isBroadcasting", False)]
        log.debug("fetch_map_users: %d visitors online (isBroadcasting)", len(visitors))
    return visitors

def fetch_conversations() -> list:
    """Pages through /api/conversations/more. Returns conversations where
    the other person replied last, excluding spam/denied/deleted threads."""
    my_id    = db.get_config("my_user_id", "")
    earliest = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    all_convos: list = []
    log.debug("fetch_conversations: my_id=%s", my_id)

    for page in range(20):  # max pages
        payload = {"earliestLoadedConversationTimestamp": earliest}
        resp = _post(CONVLIST_URL, payload)
        resp.raise_for_status()
        convos = resp.json().get("conversations", [])
        log.debug("fetch_conversations: page %d → %d conversations", page, len(convos))
        if not convos:
            break
        all_convos.extend(convos)
        earliest = convos[-1].get("createdAt", earliest)
        if len(convos) < 25:
            break
        time.sleep(0.5)

    log.debug("fetch_conversations: %d total before filtering", len(all_convos))
    result = []
    for c in all_convos:
        # Skip if we sent the last message (they haven't replied yet)
        last = c.get("lastSentMessage") or {}
        if last.get("author", "") == my_id:
            continue

        # Skip spam / denied
        if c.get("isSpam") or c.get("isDenied"):
            continue

        # Skip conversations the partner already deleted.
        deleted_markers = c.get("deletedConversationMarker") or []
        if any(m.get("user", "") != my_id for m in deleted_markers):
            continue

        partner = next((p for p in c.get("participants", []) if p != my_id), None)
        if partner:
            c["_partner"] = partner
            result.append(c)

    log.debug("fetch_conversations: %d actionable conversations after filtering", len(result))
    return result

def send_to_user(uid: str, message: str) -> tuple[bool, str]:
    """Open a new conversation and send a message."""
    log.debug("send_to_user: uid=%s msg_len=%d", uid, len(message))
    payload = {
        "userIdTo":          uid,
        "global":            False,
        "conversationId":    None,
        "file":              None,
        "body":              message,
        "forcePhoneMessage": False,
    }
    resp = _post(CONV_URL, payload)
    if resp.status_code in (200, 201):
        log.debug("send_to_user: OK uid=%s", uid)
        return True, ""
    log.warning("send_to_user: FAILED uid=%s status=%s body=%s",
                uid, resp.status_code, resp.text[:200])
    return False, f"HTTP {resp.status_code}"

def send_to_conv(conv_id: str, partner_id: str, message: str) -> tuple[bool, str]:
    """Reply into an existing conversation thread."""
    log.debug("send_to_conv: conv_id=%s partner_id=%s msg_len=%d",
              conv_id, partner_id, len(message))
    payload = {
        "userIdTo":          partner_id,
        "global":            False,
        "conversationId":    conv_id,
        "file":              None,
        "body":              message,
        "forcePhoneMessage": False,
    }
    resp = _post(CONV_URL, payload)
    if resp.status_code in (200, 201):
        log.debug("send_to_conv: OK conv_id=%s", conv_id)
        return True, ""
    log.warning("send_to_conv: FAILED conv_id=%s status=%s body=%s",
                conv_id, resp.status_code, resp.text[:200])
    return False, f"HTTP {resp.status_code}"
