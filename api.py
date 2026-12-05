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

REFRESH_URL     = "https://usw.api.sniffies.com/api/refresh"
CONV_URL        = "https://uswapi2.sniffies.com/api/conversation/new"
CONVLIST_URL    = "https://uswapi2.sniffies.com/api/conversations/more"
UPDATE_TIME_URL = "https://uswapi2.sniffies.com/api/visitor/current/updatedTime"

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

# ---------------------------------------------------------------------------
# Cookie rotation — the previous bug
# ---------------------------------------------------------------------------
# PROBLEM 1: resp.cookies and resp.headers.get("set-cookie") only return ONE
#   Set-Cookie header.  The server sends a SEPARATE Set-Cookie line for every
#   cookie (__cf_bm, AWSALBTG, access_token …).  Calling .get() silently
#   dropped all but the first.
#
# PROBLEM 2: We only looked for "access_token" in the mobile-cookie JSON, so
#   __cf_bm was never captured at all.
#
# FIX: iterate resp.raw_headers (list of (bytes,bytes) tuples in curl_cffi,
#   or resp.headers.items() for requests) to collect EVERY Set-Cookie header,
#   then parse name=value from the first segment of each one.
# ---------------------------------------------------------------------------

def _collect_set_cookies(resp) -> dict:
    """
    Return {name: value} for every Set-Cookie header in the response.
    Works with both curl_cffi and plain requests.
    """
    set_cookie_lines = []

    # curl_cffi exposes raw_headers as list[(bytes, bytes)]
    if hasattr(resp, "raw_headers"):
        for k, v in resp.raw_headers:
            if k.lower() == b"set-cookie":
                set_cookie_lines.append(v.decode("latin-1", errors="replace"))
    else:
        # requests / httpx: headers is a case-insensitive multi-dict
        # .items() yields duplicates for repeated headers
        for k, v in resp.headers.items():
            if k.lower() == "set-cookie":
                set_cookie_lines.append(v)

    result = {}
    for line in set_cookie_lines:
        # "name=value; Path=/; HttpOnly; ..."  → take only "name=value"
        first = line.split(";")[0].strip()
        if "=" in first:
            name, val = first.split("=", 1)
            result[name.strip()] = val.strip()

    log.debug("Set-Cookie headers received: %s", list(result.keys()))
    return result


def _update_cookie_from_response(resp):
    """
    Persist all rotating cookies back to the DB string after every response.

    Previously only access_token was updated via resp.cookies.get() — which
    also only ever returned ONE header.  __cf_bm (Cloudflare Bot Management,
    TTL ≈30 min) was never captured, causing Cloudflare to block the session
    after 6-7 messages.
    """
    old_cookie = db.get_config("cookie", "")
    updated    = old_cookie
    rotated    = []

    # --- 1. Parse every Set-Cookie header ----------------------------------
    new_cookies = _collect_set_cookies(resp)

    for name, new_val in new_cookies.items():
        if not new_val or new_val == "true" and name == "access_token":
            continue
        # Replace existing value or append
        # Use word-boundary on the LEFT only: AWSALBTG must not match inside AWSALBTGCORS
        pattern = rf'(?<![A-Za-z0-9_]){re.escape(name)}=[^;]*'
        if re.search(pattern, updated):
            updated = re.sub(pattern, f"{name}={new_val}", updated)
        else:
            updated = updated.rstrip("; ") + f"; {name}={new_val}"
        rotated.append(name)

    # --- 2. mobile-cookie header (Sniffies Android quirk) ------------------
    # JSON array of {cookie_name: value, Domain:…} objects.
    # Captures access_token when the server omits a standard Set-Cookie for it.
    mobile_hdr = resp.headers.get("mobile-cookie", "")
    if mobile_hdr:
        try:
            entries = json.loads(mobile_hdr)
            for entry in entries:
                for name, val in entry.items():
                    if name in ("Domain", "Path", "Expires") or not val or val == "true":
                        continue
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
        log.debug("🍪  Rotated: %s", ", ".join(rotated))
    else:
        log.debug("🍪  No new cookies in this response")


def _post(url: str, payload: dict, timeout: int = 15, params: dict = None):
    h = db.get_headers()

    # Log __cf_bm age hint (first 20 chars contain the timestamp)
    cookie_str = h.get("Cookie", "")
    cf_bm_match = re.search(r'__cf_bm=([^;]{0,60})', cookie_str)
    log.debug("→ POST %s  __cf_bm_prefix=%s",
              url, cf_bm_match.group(1)[:30] if cf_bm_match else "MISSING")

    kwargs = dict(data=json.dumps(payload), headers=h, timeout=timeout)
    if params:
        kwargs["params"] = params
    if _IMPERSONATE:
        kwargs["impersonate"] = _IMPERSONATE

    t0 = time.monotonic()
    try:
        resp = _session().post(url, **kwargs)
    except Exception as exc:
        log.error("✗ POST %s  %s: %s", url, type(exc).__name__, exc)
        raise

    elapsed = time.monotonic() - t0
    log.debug("← POST %s  HTTP %s  %.2fs", url, resp.status_code, elapsed)

    if resp.status_code >= 400:
        log.warning(
            "✗ POST %s  HTTP %s\n"
            "  __cf_bm sent:  %s\n"
            "  Response body: %s",
            url, resp.status_code,
            cf_bm_match.group(1)[:60] if cf_bm_match else "MISSING",
            resp.text[:600],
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
        log.error("✗ PUT %s  %s: %s", url, type(exc).__name__, exc)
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
    PUT /api/visitor/current/updatedTime — keeps session online AND
    refreshes __cf_bm as a side-effect every 90 s during a broadcast.
    """
    try:
        resp = _put(UPDATE_TIME_URL, {})
        ok = resp.status_code < 400
        log.debug("%s presence ping", "✓" if ok else "✗")
        return ok
    except Exception as e:
        log.warning("✗ presence ping failed: %s", e)
        return False


def fetch_map_users(online_only: bool = False) -> list:
    loc = db.location_get_active()
    if loc:
        lat, lng, radius = loc["lat"], loc["lng"], loc["radius"]
        log.debug("fetch_map_users: location=%s lat=%.4f lng=%.4f radius=%s",
                  loc.get("name"), lat, lng, radius)
    else:
        lat, lng, radius = 33.8599, -118.2383, 20
        log.warning("fetch_map_users: no active location — using default LA coords")

    payload = _build_refresh_payload(lat, lng, radius)
    resp = _post(REFRESH_URL, payload)
    resp.raise_for_status()
    data     = resp.json()
    visitors = data.get("nearbyVisitors", {}).get("visitors", [])
    log.debug("fetch_map_users: got %d visitors total", len(visitors))
    if online_only:
        visitors = [v for v in visitors if v.get("data", {}).get("isBroadcasting", False)]
        log.debug("fetch_map_users: %d online (isBroadcasting)", len(visitors))
    return visitors


def fetch_conversations() -> list:
    my_id    = db.get_config("my_user_id", "")
    earliest = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    all_convos: list = []

    for page in range(20):
        payload = {"earliestLoadedConversationTimestamp": earliest}
        resp    = _post(CONVLIST_URL, payload)
        resp.raise_for_status()
        convos  = resp.json().get("conversations", [])
        log.debug("fetch_conversations page %d: %d convos", page, len(convos))
        if not convos:
            break
        all_convos.extend(convos)
        earliest = convos[-1].get("createdAt", earliest)
        if len(convos) < 25:
            break
        time.sleep(0.5)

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

    log.debug("fetch_conversations: %d actionable after filter", len(result))
    return result


def send_to_user(uid: str, message: str) -> tuple[bool, str]:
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
        log.debug("✓ send_to_user uid=%s", uid)
        return True, ""
    body = resp.text[:300]
    log.warning("✗ send_to_user uid=%s  status=%s  body=%s", uid, resp.status_code, body)
    return False, f"HTTP {resp.status_code}: {body}"


def send_to_conv(conv_id: str, partner_id: str, message: str) -> tuple[bool, str]:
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
        log.debug("✓ send_to_conv conv=%s", conv_id)
        return True, ""
    body = resp.text[:300]
    log.warning("✗ send_to_conv conv=%s  status=%s  body=%s", conv_id, resp.status_code, body)
    return False, f"HTTP {resp.status_code}: {body}"
