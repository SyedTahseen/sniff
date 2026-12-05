import html

from aiogram.types import InlineKeyboardButton as Btn, InlineKeyboardMarkup

# ─── Icons ────────────────────────────────────────────────────
I_BOT, I_EXPLORE, I_CHAT = "🤖", "🧭", "💬"
I_LOC, I_HIST, I_SET, I_HELP = "📍", "🕘", "⚙️", "❓"
I_KEY, I_BACKUP, I_RESTORE = "🔑", "💾", "♻️"
I_OK, I_FAIL, I_WARN, I_SKIP = "✅", "❌", "⚠️", "⏭"
I_SPEED, I_USERS, I_MSG = "⚡", "👥", "✉️"

# ─── Text helpers ─────────────────────────────────────────────
def esc(x) -> str:
    return html.escape(str(x), quote=False)

def title(icon: str, name: str, sub: str = "") -> str:
    return f"{icon} <b>{esc(name)}</b>" + (f"  <i>{esc(sub)}</i>" if sub else "") + "\n\n"

def bar(done: int, total: int, width: int = 10) -> str:
    pct = 1.0 if total <= 0 else min(1.0, done / total)
    filled = round(pct * width)
    return "▰" * filled + "▱" * (width - filled) + f" {int(pct * 100)}%"

def dur(seconds: float) -> str:
    seconds = max(0, int(seconds))
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

def quote(text: str, limit: int = 300) -> str:
    t = text if len(text) <= limit else text[:limit].rstrip() + "…"
    return f"<blockquote>{esc(t)}</blockquote>"

# ─── Keyboard helpers ─────────────────────────────────────────
def b(text: str, data: str) -> Btn:
    return Btn(text=text, callback_data=data)

def kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows])

def back_row(back: str | None = "nav:home", home: bool = True) -> list:
    row = []
    if back:
        row.append(b("⬅️ Back", back))
    if home and back != "nav:home":
        row.append(b("🏠 Home", "nav:home"))
    return row

# ─── Screen keyboards ─────────────────────────────────────────
def kb_home():
    return kb(
        [b(f"{I_EXPLORE} Explore", "flow:explore"), b(f"{I_CHAT} Chat", "flow:chat")],
        [b(f"{I_LOC} Location", "loc:menu"),        b(f"{I_HIST} History", "hist:menu")],
        [b(f"{I_SET} Settings", "nav:settings"),    b(f"{I_HELP} Help", "nav:help")],
    )

def kb_back_home():
    return kb(back_row("nav:home"))

def kb_settings():
    return kb(
        [b(f"{I_KEY} Credentials", "cfg:menu")],
        [b(f"{I_BACKUP} Backup", "bk:do"), b(f"{I_RESTORE} Restore", "rs:start")],
        back_row("nav:home"),
    )

def kb_speed():
    return kb(
        [b(f"{I_SPEED} Safe · 5s", "spd:5"), b("🐢 Slow · 10s", "spd:10")],
        [b("🐌 Very slow · 20s", "spd:20"), b("✏️ Custom", "spd:custom")],
        back_row("nav:home"),
    )

def kb_audience():
    return kb(
        [b("🟢 Online only", "aud:online"), b(f"{I_USERS} Everyone", "aud:all")],
        back_row("step:speed"),
    )

def kb_prompt(back: str):
    return kb(back_row(back))

def kb_review():
    return kb(
        [b("🚀 Start", "go")],
        [b("✏️ Edit message", "step:msg"), b("✖️ Cancel", "nav:home")],
    )

def kb_running(kind: str):
    return kb([b("✖️ Cancel broadcast", f"cancel:{kind}")])

def kb_done(kind: str | None = None):
    row = [b("🏠 Home", "nav:home")]
    if kind:
        row.insert(0, b("🔁 Again", f"flow:{kind}"))
    return kb(row)

def kb_loc_menu(has_any: bool):
    rows = [[b("➕ Add", "loc:add")]]
    if has_any:
        rows[0] += [b("🔄 Switch", "loc:switch"), b("🗑 Delete", "loc:delete")]
    rows.append(back_row("nav:home"))
    return kb(*rows)

def kb_loc_pick(locations: list, action: str):
    rows = []
    for loc in locations:
        mark = "✅ " if loc["is_active"] else ""
        rows.append([b(f"{mark}{loc['name']}", f"loc:{action}:{loc['id']}")])
    rows.append(back_row("loc:menu"))
    return kb(*rows)

def kb_hist_menu(n_explore: int, n_chat: int):
    return kb(
        [b(f"{I_EXPLORE} Explore ({n_explore})", "hist:explore:0"),
         b(f"{I_CHAT} Chat ({n_chat})",           "hist:chat:0")],
        back_row("nav:home"),
    )

def kb_hist_page(kind: str, page: int, pages: int, has_rows: bool):
    rows = []
    if pages > 1:
        rows.append([
            b("◀️", f"hist:{kind}:{max(0, page - 1)}"),
            b(f"{page + 1}/{pages}", "noop"),
            b("▶️", f"hist:{kind}:{min(pages - 1, page + 1)}"),
        ])
    if has_rows:
        rows.append([b("🗑 Clear all", f"hist:clear:{kind}")])
    rows.append(back_row("hist:menu"))
    return kb(*rows)

def kb_confirm(yes_text: str, yes_data: str, no_data: str):
    return kb([b(yes_text, yes_data), b("✖️ Cancel", no_data)])
