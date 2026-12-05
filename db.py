import os
import sqlite3
from contextlib import contextmanager

DB_PATH = os.getenv("DB_PATH", "sniffies.db")

@contextmanager
def conn():
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()

def init():
    with conn() as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS config (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS explore_history (
                uid        TEXT PRIMARY KEY,
                sent_at    TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS chat_history (
                uid        TEXT PRIMARY KEY,
                conv_id    TEXT,
                sent_at    TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS locations (
                name       TEXT PRIMARY KEY,
                lat        REAL NOT NULL,
                lng        REAL NOT NULL,
                radius     TEXT NOT NULL DEFAULT '11.7',
                is_active  INTEGER DEFAULT 0
            );
        """)

# ─── Config ───────────────────────────────────────────────────

def set_config(key: str, value: str):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)", (key, value))

def get_config(key: str, default=None):
    with conn() as c:
        row = c.execute("SELECT value FROM config WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

def get_headers(webview: bool = False) -> dict:
    """
    Sniffies uses two different User-Agents depending on the endpoint:
    - Dalvik UA for the main uswapi.sniffies.com API (authenticate, refresh, location).
    - WebView/Chrome UA for uswapi2.sniffies.com and /aapi/* endpoints
      (conversations, isHuman, validate-jurisdiction, post-authentication).
    Cloudflare fingerprints both and blocks if they mismatch.
    """
    if webview:
        # WebView Chrome UA — required for uswapi2 and /aapi/* endpoints
        ua = (
            "Mozilla/5.0 (Linux; Android 16; CPH2691 Build/UKQ1.231108.001; wv) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 "
            "Chrome/157.0.8103.50 Mobile Safari/537.36"
        )
        headers = {
            "User-Agent":                  ua,
            "Accept":                      "application/json, text/plain, */*",
            "Accept-Encoding":             "gzip",
            "accept-language":             "en-US,en;q=0.5",
            "referer":                     "https://localhost/",
            "is-native":                   "android",
            "native-source":               "android",
            "ngsw-bypass":                 "true",
            "user-timezone":               "Asia/Karachi",
            "sec-ch-ua":                   '"Not-A.Brand";v="99", "Android WebView";v="157", "Chromium";v="157"',
            "sec-ch-ua-full-version-list": '"Not-A.Brand";v="99.0.0.0", "Android WebView";v="157.0.8103.50", "Chromium";v="157.0.8103.50"',
            "sec-ch-ua-mobile":            "?1",
            "sec-ch-ua-platform":          '"Android"',
            "sec-ch-ua-platform-version":  '"16.0.0"',
            "sec-ch-ua-arch":              '""',
            "sec-ch-ua-bitness":           '""',
            "sec-ch-ua-model":             '"CPH2691"',
            "sec-ch-ua-full-version":      '"157.0.8103.50"',
            "Cookie":                      get_config("cookie", ""),
        }
    else:
        # Dalvik UA — required for uswapi.sniffies.com main API
        headers = {
            "User-Agent":      "Dalvik/2.1.0 (Linux; U; Android 16; CPH2691 Build/UKQ1.231108.001)",
            "Accept":          "application/json, text/plain, */*",
            "Accept-Encoding": "gzip",
            "accept-language": "en-US,en;q=0.5",
            "Content-Type":    "application/json",
            "ngsw-bypass":     "true",
            "is-native":       "android",
            "native-source":   "android",
            "user-timezone":   "Asia/Karachi",
            "Cookie":          get_config("cookie", ""),
        }
    return headers

# ─── Explore history ──────────────────────────────────────────

def explore_seen(uid: str) -> bool:
    with conn() as c:
        return c.execute("SELECT 1 FROM explore_history WHERE uid = ?", (uid,)).fetchone() is not None

def explore_add(uid: str):
    with conn() as c:
        c.execute("INSERT OR IGNORE INTO explore_history (uid) VALUES (?)", (uid,))

def explore_clear():
    with conn() as c:
        c.execute("DELETE FROM explore_history")

def explore_list() -> list:
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT uid, sent_at FROM explore_history ORDER BY sent_at DESC"
        ).fetchall()]

# ─── Chat history ─────────────────────────────────────────────

def chat_seen(uid: str) -> bool:
    with conn() as c:
        return c.execute("SELECT 1 FROM chat_history WHERE uid = ?", (uid,)).fetchone() is not None

def chat_add(uid: str, conv_id: str = ""):
    with conn() as c:
        c.execute("INSERT OR IGNORE INTO chat_history (uid, conv_id) VALUES (?, ?)", (uid, conv_id))

def chat_clear():
    with conn() as c:
        c.execute("DELETE FROM chat_history")

def chat_list() -> list:
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT uid, conv_id, sent_at FROM chat_history ORDER BY sent_at DESC"
        ).fetchall()]

# ─── Locations ────────────────────────────────────────────────

def location_save(name: str, lat: float, lng: float, radius: str = "11.7"):
    with conn() as c:
        c.execute("UPDATE locations SET is_active = 0")
        c.execute("""
            INSERT INTO locations (name, lat, lng, radius, is_active)
            VALUES (?, ?, ?, ?, 1)
            ON CONFLICT(name) DO UPDATE SET
                lat       = excluded.lat,
                lng       = excluded.lng,
                radius    = excluded.radius,
                is_active = 1
        """, (name, lat, lng, radius))

def location_get_active() -> dict | None:
    with conn() as c:
        row = c.execute("SELECT * FROM locations WHERE is_active = 1").fetchone()
        return dict(row) if row else None

def location_list() -> list:
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT rowid AS id, * FROM locations ORDER BY is_active DESC, name"
        ).fetchall()]

def location_get_id(loc_id: int) -> dict | None:
    with conn() as c:
        row = c.execute(
            "SELECT rowid AS id, * FROM locations WHERE rowid = ?", (loc_id,)
        ).fetchone()
        return dict(row) if row else None

def location_set_active_id(loc_id: int) -> bool:
    with conn() as c:
        if not c.execute("SELECT 1 FROM locations WHERE rowid = ?", (loc_id,)).fetchone():
            return False
        c.execute("UPDATE locations SET is_active = 0")
        c.execute("UPDATE locations SET is_active = 1 WHERE rowid = ?", (loc_id,))
        return True

def location_delete_id(loc_id: int) -> bool:
    with conn() as c:
        return c.execute("DELETE FROM locations WHERE rowid = ?", (loc_id,)).rowcount > 0

# ─── Stats & backup ───────────────────────────────────────────

_REQUIRED_TABLES = {"config", "explore_history", "chat_history", "locations"}

def stats() -> dict:
    with conn() as c:
        return {
            "explore":   c.execute("SELECT COUNT(*) FROM explore_history").fetchone()[0],
            "chat":      c.execute("SELECT COUNT(*) FROM chat_history").fetchone()[0],
            "locations": c.execute("SELECT COUNT(*) FROM locations").fetchone()[0],
            "has_auth":  bool(get_config("cookie")),
        }

def backup_to(dest_path: str):
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(dest_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

def inspect_backup(path: str) -> dict:
    try:
        c = sqlite3.connect(path)
        try:
            if c.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("The file is corrupted (integrity check failed).")
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            missing = _REQUIRED_TABLES - tables
            if missing:
                raise ValueError("Not a bot backup, missing tables: " + ", ".join(sorted(missing)))
            auth = {r[0] for r in c.execute("SELECT key FROM config")}
            return {
                "explore":   c.execute("SELECT COUNT(*) FROM explore_history").fetchone()[0],
                "chat":      c.execute("SELECT COUNT(*) FROM chat_history").fetchone()[0],
                "locations": c.execute("SELECT COUNT(*) FROM locations").fetchone()[0],
                "has_auth":  "cookie" in auth,
            }
        finally:
            c.close()
    except sqlite3.DatabaseError:
        raise ValueError("That file is not a valid SQLite database.")

def restore_from(path: str):
    src = sqlite3.connect(path)
    dst = sqlite3.connect(DB_PATH)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    init()
