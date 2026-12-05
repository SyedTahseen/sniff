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
REFRESH_URL     = "https://usw.api.sniffies.com/api/refresh"
CONV_URL        = "https://uswapi2.sniffies.com/api/conversation/new"
CONVLIST_URL    = "https://uswapi2.sniffies.com/api/conversations/more"
UPDATE_TIME_URL = "https://uswapi2.sniffies.com/api/visitor/current/updatedTime"

_local = threading.local()

# Cookies that Cloudflare / AWS / Sniffies rotate on every response.
# We must capture and persist ALL of them — not just access_token.
# __cf_bm expires in ~30 min; ignoring it is what causes the crash at msg 6-7.
_ROTATING_COOKIES = {
    "__cf_bm",        # Cloudflare Bot Management — SHORT-LIVED (~30 min), the main culprit
    "_cfuvid",        # Cloudflare per-user fingerprint
    "AWSALBTG",       # AWS load-balancer stickiness
    "AWSALBTGCORS",   # Same, CORS variant
    "access_token",   # Sniffies JWT (rotated on every request)
    "session_id",     # Sniffies session
    "access_token_set",
}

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
    """
    Persist ALL rotating cookies back to DB after every response.

    Previously only access_token was updated — meaning __cf_bm (Cloudflare Bot
    Management, TTL ~30 min) was never refreshed.  After 6-7 messages Cloudflare
    would see the stale __cf_bm and start blocking requests.

    Now we capture every cookie in _ROTATING_COOKIES from both Set-Cookie and
    the proprietary mobile-cookie header.
    """
    old_cookie = db.get_config("cookie", "")
    updated    = old_cookie

    # --- 1. Standard Set-Cookie (curl_cffi / requests populate resp.cookies) ---
    rotated = []
    for name in _ROTATING_COOKIES:
        new_val = resp.cookies.get(name)
        if not new_val:
            continue
        pattern = rf'(?<![A-Za-z0-9_]){re.escape(name)}=[^;]*'
        if re.search(pattern, updated):
            updated = re.sub(pattern, f"{name}={new_val}", updated)
        else:
            updated = updated.rstrip("; ") + f"; {name}={new_val}"
        rotated.append(name)

    # --- 2. mobile-cookie header (JSON array) — Sniffies Android quirk ---
    # The server sends new access_token here even when Set-Cookie is absent.
    mobile_cookie_hdr = resp.headers.get("mobile-cookie", "")
    if mobile_cookie_hdr:
        try:
            cookies_list = json.loads(mobile_cookie_hdr)
            for entry in cookies_list:
                for name in _ROTATING_COOKIES:
                    val = entry.get(name)
                    if val and val != "true":
                        pattern = rf'(?<![A-Za-z0-9_]){re.escape(name)}=[^;]*'
                        if re.search(pattern, updated):
                            updated = re.sub(pattern, f"{name}={val}", updated)
                        else:
                            updated = updated.rstrip("; ") + f"; {name}={val}"
                        if name not in rotated:
                            rotated.append(name)
        except (json.JSONDecodeError, TypeError) as e:
            log.debug("mobile-cookie parse error: %s", e)

    if updated != old_cookie:
        db.set_config("cookie", updated)
        log.debug("🍪 Cookies rotated: %s", ", ".join(rotated))
    else:
        log.debug("🍪 No new cookies in response")

def _post(url: str, payload: dict, timeout: int = 15, params: dict = None):
    h = db.get_headers()
    kwargs = dict(data=json.dumps(payload), headers=h, timeout=timeout)
    if params:
        kwargs["params"] = params
    if _IMPERSONATE:
        kwargs["impersonate"] = _IMPERSONATE

    log.debug("→ POST %s  keys=%s", url, list(payload.keys()))
    t0 = time.monotonic()
    try:
        resp = _session().post(url, **kwargs)
    except Exception as exc:
        log.error("✗ POST %s  FAILED — %s: %s", url, type(exc).__name__, exc)
        raise

    elapsed = time.monotonic() - t0
    log.debug("← POST %s  HTTP %s  %.2fs", url, resp.status_code, elapsed)

    if resp.status_code >= 400:
        log.warning(
            "✗ POST %s  HTTP %s\n"
            "  Cookie (first 120): %s\n"
            "  Response body:      %s",
            url, resp.status_code,
            h.get("Cookie", "")[:120],
            resp.text[:500],
        )

    _update_cookie_from_response(resp)
    return resp

def _put(url: str, payload: dict, timeout: int = 15):
    h = db.get_headers()
    kwargs = dict(data=json.dumps(payload), headers=h, timeout=timeout)
    if _IMPERSONATE:
        kwargs["impersonate"] = _IMPERSONATE

    log.debug("→ PUT  %s", url)
    t0 = time.monotonic()
    try:
        resp = _session().put(url, **kwargs)
    except Exception as exc:
        log.error("✗ PUT %s  FAILED — %s: %s", url, type(exc).__name__, exc)
        raise

    elapsed = time.monotonic() - t0
    log.debug("← PUT  %s  HTTP %s  %.2fs", url, resp.status_code, elapsed)

    if resp.status_code >= 400:
        log.warning("✗ PUT %s  HTTP %s  body: %s", url, resp.status_code, resp.text[:300])

    _update_cookie_from_response(resp)
    return resp

def _build_refresh_payload(lat: float, lng: float, radius) -> dict:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    return {
        "timeThreshold":    now,
        "physicalLocation": {"lat": lat, "lng": lng},
        "virtualLocation":  {"lat": lat, "lng": lng},
        "placeRadius":      str(radius),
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

def update_presence() -> bool:
    """
    PUT /api/visitor/current/updatedTime — keeps the session marked 'online'.
    Call every ~2 minutes during a broadcast or the server may invalidate the
    session mid-run.  Also refreshes __cf_bm as a side-effect.
    Returns True on success.
    """
    try:
        resp = _put(UPDATE_TIME_URL, {})
        ok = resp.status_code < 400
        if ok:
            log.debug("✓ presence updated")
        else:
            log.warning("✗ presence update failed: HTTP %s  %s", resp.status_code, resp.text[:200])
        return ok
    except Exception as e:
        log.warning("✗ presence update exception: %s", e)
        return False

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

    for page in range(20):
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
        last = c.get("lastSentMessage") or {}
        if last.get("author", "") == my_id:
            continue
        if c.get("isSpam") or c.get("isDenied"):
            continue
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
        log.debug("✓ send_to_user: OK uid=%s", uid)
        return True, ""
    body = resp.text[:300]
    log.warning("✗ send_to_user: FAILED uid=%s status=%s body=%s", uid, resp.status_code, body)
    return False, f"HTTP {resp.status_code}: {body}"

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
        log.debug("✓ send_to_conv: OK conv_id=%s", conv_id)
        return True, ""
    body = resp.text[:300]
    log.warning("✗ send_to_conv: FAILED conv_id=%s status=%s body=%s",
                conv_id, resp.status_code, body)
    return False, f"HTTP {resp.status_code}: {body}"
