"""
Sniffies Telegram Bot
=====================
Mirrors the architecture of the tblwrs bot exactly.

Setup:
  1. Copy .env.example → .env and set BOT_TOKEN
  2. pip install aiogram curl_cffi python-dotenv requests
  3. python main.py
  4. Use /config inside Telegram to set your Sniffies cookie & user ID
"""

import asyncio
import logging
import math
import os
import shutil
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests
from dotenv import load_dotenv

load_dotenv()

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, CallbackQuery, FSInputFile, Message

import api
import db
from ui import (
    I_BOT, I_EXPLORE, I_CHAT, I_LOC, I_HIST, I_SET, I_HELP,
    I_KEY, I_BACKUP, I_RESTORE, I_OK, I_FAIL, I_WARN, I_SKIP,
    I_SPEED, I_USERS, I_MSG,
    esc, title, bar, dur, quote,
    b, kb, back_row,
    kb_home, kb_back_home, kb_settings, kb_speed, kb_audience,
    kb_prompt, kb_review, kb_running, kb_done,
    kb_loc_menu, kb_loc_pick, kb_hist_menu, kb_hist_page, kb_confirm,
)

# ─── Startup ──────────────────────────────────────────────────

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN is not set. Copy .env.example → .env and set it.")

import logging.handlers as _lh

_fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%H:%M:%S")

# Console — always show DEBUG so you can see cookie rotations live
_ch = logging.StreamHandler()
_ch.setLevel(logging.DEBUG)
_ch.setFormatter(_fmt)

# Rotating file — keeps last 3 × 2 MB of logs on disk for post-mortem debugging
_fh = _lh.RotatingFileHandler("sniffies_debug.log", maxBytes=2*1024*1024, backupCount=3, encoding="utf-8")
_fh.setLevel(logging.DEBUG)
_fh.setFormatter(_fmt)

_root = logging.getLogger()
_root.setLevel(logging.DEBUG)
_root.addHandler(_ch)
_root.addHandler(_fh)

# Keep third-party noise at INFO — only our own loggers go to DEBUG
logging.getLogger("aiogram").setLevel(logging.INFO)
logging.getLogger("asyncio").setLevel(logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("curl_cffi").setLevel(logging.WARNING)
log = logging.getLogger("sniffies")
log.info("=== Bot starting — debug log: sniffies_debug.log ===")

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp  = Dispatcher(storage=MemoryStorage())

# ─── Global state ─────────────────────────────────────────────

cancel_flags: dict[int, bool] = {}

# Sniffies enforces a per-account rate limit on new_conversation.
# Running more than 1 concurrent sender triggers it immediately on message 2.
# Keep CONCURRENCY=1; speed (delay between sends) is the right knob to use.
CONCURRENCY = 1
executor    = ThreadPoolExecutor(max_workers=CONCURRENCY)

OWNER_IDS = {int(x) for x in os.getenv("OWNER_IDS", "").replace(" ", "").split(",") if x.isdigit()}

MAX_RESTORE_BYTES = 20 * 1024 * 1024
HIST_PAGE = 10

TXT   = (F.text, ~F.text.startswith("/"))
KINDS = {"explore": (I_EXPLORE, "Explore"), "chat": (I_CHAT, "Chat")}

# ─── FSM states ───────────────────────────────────────────────

class Cfg(StatesGroup):
    cookie    = State()
    user_id   = State()

class Loc(StatesGroup):
    query  = State()
    name   = State()

class Flow(StatesGroup):
    custom_speed = State()
    message      = State()
    review       = State()

class Restore(StatesGroup):
    file    = State()
    confirm = State()

# ─── Utilities ────────────────────────────────────────────────

def is_configured() -> bool:
    return bool(db.get_config("cookie")) and bool(db.get_config("my_user_id"))

def is_owner(user_id: int) -> bool:
    return not OWNER_IDS or user_id in OWNER_IDS

def geocode(query: str) -> dict | None:
    """Use Nominatim to look up a city/address → lat/lng."""
    try:
        resp = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": query, "format": "json", "limit": 1},
            headers={"User-Agent": "SniffiesBot/1.0"},
            timeout=10,
        )
        results = resp.json()
        if not results:
            return None
        r = results[0]
        return {
            "display": r.get("display_name", query),
            "lat":     float(r["lat"]),
            "lng":     float(r["lon"]),
        }
    except Exception:
        return None

async def edit_msg(chat_id: int, message_id: int, text: str, markup=None) -> bool:
    for _ in range(2):
        try:
            await bot.edit_message_text(
                text=text, chat_id=chat_id, message_id=message_id, reply_markup=markup
            )
            return True
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except TelegramBadRequest as e:
            return "not modified" in str(e).lower()
        except Exception:
            log.exception("edit_message_text failed")
            return False
    return False

async def screen(target, text: str, markup=None, state: FSMContext | None = None) -> None:
    """Edit existing pinned message or send a new one, tracking message ID in state."""
    chat_id = message_id = None
    if isinstance(target, CallbackQuery):
        chat_id, message_id = target.message.chat.id, target.message.message_id
        chat_for_new = chat_id
    else:
        chat_for_new = target.chat.id
        if state is not None:
            d = await state.get_data()
            chat_id, message_id = d.get("pc"), d.get("pid")

    if chat_id and message_id and await edit_msg(chat_id, message_id, text, markup):
        if state is not None:
            await state.update_data(pc=chat_id, pid=message_id)
        return

    sent = await bot.send_message(chat_for_new, text, reply_markup=markup)
    if state is not None:
        await state.update_data(pc=sent.chat.id, pid=sent.message_id)

async def refresh(state: FSMContext, msg: Message, text: str, markup=None):
    await screen(msg, text, markup, state)

async def drop(msg: Message):
    try:
        await msg.delete()
    except Exception:
        pass

# ─── Home screen ──────────────────────────────────────────────

def home_text() -> str:
    st  = db.stats()
    loc = db.location_get_active()
    acct = f"{I_OK} Connected" if is_configured() else f"{I_WARN} Not configured · open Settings"
    loc_label = esc(loc["name"]) if loc else "Default (LA area)"
    return (
        title(I_BOT, "Sniffies Bot")
        + f"{I_KEY} Account: {acct}\n"
        + f"{I_LOC} Location: <b>{loc_label}</b>\n"
        + f"{I_HIST} Contacted: <b>{st['explore']}</b> explore · <b>{st['chat']}</b> chat\n\n"
        + "Choose an action:"
    )

async def go_home(target, state: FSMContext | None = None, note: str = ""):
    if state is not None:
        await state.clear()
    await screen(target, (note + "\n\n" if note else "") + home_text(), kb_home(), state)

HELP_TEXT = (
    title(I_HELP, "Help")
    + f"{I_EXPLORE} <b>Explore</b> — message people found on the map\n"
    + f"{I_CHAT} <b>Chat</b> — message your existing conversations\n"
    + f"{I_LOC} <b>Location</b> — choose your search area\n"
    + f"{I_HIST} <b>History</b> — who was already contacted (never messaged twice)\n"
    + f"{I_SET} <b>Settings</b> — credentials, backup &amp; restore\n\n"
    + "<b>Commands</b>\n"
    + "/menu — main menu\n"
    + "/config — credentials\n"
    + "/location — locations\n"
    + "/history — history\n"
    + "/backup — download database backup\n"
    + "/restore — restore from a backup\n"
    + "/cancel — cancel the current action"
)

# ─── Nav ──────────────────────────────────────────────────────

@dp.message(Command("start", "menu"))
async def cmd_start(msg: Message, state: FSMContext):
    await go_home(msg, state)

@dp.callback_query(F.data == "nav:home")
async def nav_home(cb: CallbackQuery, state: FSMContext):
    await go_home(cb, state)
    await cb.answer()

@dp.callback_query(F.data == "nav:help")
async def nav_help(cb: CallbackQuery):
    await screen(cb, HELP_TEXT, kb_back_home())
    await cb.answer()

@dp.message(Command("help"))
async def cmd_help(msg: Message, state: FSMContext):
    await state.clear()
    await msg.answer(HELP_TEXT, reply_markup=kb_back_home())

@dp.callback_query(F.data == "nav:settings")
async def nav_settings(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await screen(cb, title(I_SET, "Settings") + "Manage credentials and your data.", kb_settings())
    await cb.answer()

@dp.callback_query(F.data == "noop")
async def noop(cb: CallbackQuery):
    await cb.answer()

@dp.message(Command("cancel"))
async def cmd_cancel(msg: Message, state: FSMContext):
    running = msg.from_user.id in cancel_flags
    if running:
        cancel_flags[msg.from_user.id] = True
    note = f"{I_OK} Cancelled." + (" Stopping the broadcast…" if running else "")
    await go_home(msg, state, note=note)

# ─── Config / Credentials ─────────────────────────────────────

def creds_text(note: str = "") -> str:
    cookie  = db.get_config("cookie") or ""
    user_id = db.get_config("my_user_id") or ""
    c_status = f"{I_OK} saved ({len(cookie):,} chars)" if cookie else f"{I_WARN} not set"
    u_status = f"{I_OK} {esc(user_id)}" if user_id else f"{I_WARN} not set"
    return (
        title(I_KEY, "Credentials")
        + (note + "\n\n" if note else "")
        + f"Cookie: {c_status}\nMy User ID: {u_status}"
    )

def kb_creds():
    return kb([b("✏️ Update", "cfg:start")], back_row("nav:settings"))

@dp.message(Command("config"))
async def cmd_config(msg: Message, state: FSMContext):
    await state.clear()
    await screen(msg, creds_text(), kb_creds(), state)

@dp.callback_query(F.data == "cfg:menu")
async def cfg_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await screen(cb, creds_text(), kb_creds(), state)
    await cb.answer()

@dp.callback_query(F.data == "cfg:start")
async def cfg_start(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Cfg.cookie)
    await screen(
        cb,
        title(I_KEY, "Credentials", "step 1/2")
        + "Paste your <b>Cookie</b> string.\n"
        + "<i>Find it in Sniffies network requests (Cookie header).</i>\n\n"
        + "<i>Your message is deleted right after it is saved.</i>",
        kb_prompt("cfg:menu"), state,
    )
    await cb.answer()

@dp.message(Cfg.cookie, *TXT)
async def cfg_cookie(msg: Message, state: FSMContext):
    import re
    cookie = msg.text.strip()
    db.set_config("cookie", cookie)
    # Auto-extract user ID from id= field inside the cookie — no need to ask
    m = re.search(r'(?:^|;\s*)id=([a-f0-9]+)', cookie)
    if m:
        db.set_config("my_user_id", m.group(1))
        await drop(msg)
        await state.set_state(None)
        await refresh(state, msg, creds_text(f"{I_OK} Credentials saved. User ID auto-detected: <code>{m.group(1)}</code>"), kb_creds())
    else:
        # Couldn't find id= in cookie, fall back to asking manually
        await drop(msg)
        await state.set_state(Cfg.user_id)
        await refresh(
            state, msg,
            title(I_KEY, "Credentials", "step 2/2")
            + f"{I_OK} Cookie saved.\n\nCouldn't auto-detect your user ID. Please paste it manually.\n"
            + "<i>It's the value after <code>id=</code> in your cookie, e.g. <code>6b10b5ed0f3b2308812baa89</code></i>",
            kb_prompt("cfg:menu"),
        )

@dp.message(Cfg.user_id, *TXT)
async def cfg_user_id(msg: Message, state: FSMContext):
    db.set_config("my_user_id", msg.text.strip())
    await drop(msg)
    await state.set_state(None)
    await refresh(state, msg, creds_text(f"{I_OK} Credentials updated."), kb_creds())

# ─── Location ─────────────────────────────────────────────────

def loc_menu_text(note: str = "") -> str:
    locs = db.location_list()
    if locs:
        lines = "\n".join(
            f"{'✅' if l['is_active'] else '▫️'} <b>{esc(l['name'])}</b>  "
            f"<i>{l['lat']:.4f}, {l['lng']:.4f} · r={l['radius']} mi</i>"
            for l in locs
        )
    else:
        lines = "<i>No saved locations. Using the default LA area.</i>"
    return title(I_LOC, "Locations") + (note + "\n\n" if note else "") + lines

async def show_loc_menu(target, state: FSMContext | None = None, note: str = ""):
    if state is not None:
        await state.clear()
    await screen(target, loc_menu_text(note), kb_loc_menu(bool(db.location_list())), state)

@dp.message(Command("location"))
async def cmd_location(msg: Message, state: FSMContext):
    await show_loc_menu(msg, state)

@dp.callback_query(F.data == "loc:menu")
async def loc_menu(cb: CallbackQuery, state: FSMContext):
    await show_loc_menu(cb, state)
    await cb.answer()

@dp.callback_query(F.data == "loc:add")
async def loc_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Loc.query)
    await screen(
        cb,
        title(I_LOC, "Add location", "step 1/2")
        + "Send a city, address or coordinates.\n\n"
        + "<b>Examples</b>\n"
        + "• <code>Karachi</code>\n"
        + "• <code>Los Angeles, CA</code>\n"
        + "• <code>24.8607, 67.0011</code>  <i>(lat, lng)</i>",
        kb_prompt("loc:menu"), state,
    )
    await cb.answer()

@dp.message(Loc.query, *TXT)
async def loc_query(msg: Message, state: FSMContext):
    query = msg.text.strip()
    await drop(msg)

    geo = None
    parts = [p.strip() for p in query.split(",")]
    if len(parts) == 2:
        try:
            lat, lng = float(parts[0]), float(parts[1])
            geo = {"display": query, "lat": lat, "lng": lng}
        except ValueError:
            pass

    if geo is None:
        await refresh(state, msg, title(I_LOC, "Add location", "step 1/2") + "🔎 Looking up location…")
        geo = await asyncio.get_running_loop().run_in_executor(None, geocode, query)
        if not geo:
            await refresh(
                state, msg,
                title(I_LOC, "Add location", "step 1/2")
                + f"{I_FAIL} Could not find that place.\nTry another name or use <code>lat, lng</code>.",
                kb_prompt("loc:menu"),
            )
            return

    await state.update_data(geo=geo)
    await state.set_state(Loc.name)
    await refresh(
        state, msg,
        title(I_LOC, "Add location", "step 2/2")
        + f"Found: <b>{esc(geo['display'][:100])}</b>\n"
        + f"<code>{geo['lat']:.4f}, {geo['lng']:.4f}</code>\n\n"
        + "Give it a short name (e.g. <code>Karachi</code>):",
        kb_prompt("loc:menu"),
    )

@dp.message(Loc.name, *TXT)
async def loc_name(msg: Message, state: FSMContext):
    name = msg.text.strip()[:30]
    await drop(msg)
    if not name:
        return
    geo = (await state.get_data()).get("geo")
    if not geo:
        await show_loc_menu(msg, state, f"{I_WARN} Session expired. Please add the location again.")
        return
    radius = db.get_config("radius", "11.7") or "11.7"
    db.location_save(name, geo["lat"], geo["lng"], radius)
    d = await state.get_data()
    pc, pid = d.get("pc"), d.get("pid")
    await state.clear()
    await state.update_data(pc=pc, pid=pid)
    await refresh(state, msg, loc_menu_text(f"{I_OK} <b>{esc(name)}</b> saved and activated."),
                  kb_loc_menu(True))

@dp.callback_query(F.data == "loc:switch")
async def loc_switch(cb: CallbackQuery):
    locs = db.location_list()
    if not locs:
        await cb.answer("No saved locations yet.", show_alert=True)
        return
    await screen(
        cb,
        title(I_LOC, "Switch location") + "Tap a location to activate it:",
        kb_loc_pick(locs, "act"),
    )
    await cb.answer()

@dp.callback_query(F.data.startswith("loc:act:"))
async def loc_activate(cb: CallbackQuery, state: FSMContext):
    loc = db.location_get_id(int(cb.data.split(":")[2]))
    if not loc or not db.location_set_active_id(loc["id"]):
        await cb.answer("That location no longer exists.", show_alert=True)
        await show_loc_menu(cb, state)
        return
    await show_loc_menu(cb, state, f"{I_OK} Switched to <b>{esc(loc['name'])}</b>.")
    await cb.answer()

@dp.callback_query(F.data == "loc:delete")
async def loc_delete_menu(cb: CallbackQuery):
    locs = db.location_list()
    if not locs:
        await cb.answer("No saved locations yet.", show_alert=True)
        return
    await screen(cb, title(I_LOC, "Delete location") + "Which one do you want to delete?",
                 kb_loc_pick(locs, "del"))
    await cb.answer()

@dp.callback_query(F.data.startswith("loc:del:"))
async def loc_delete_ask(cb: CallbackQuery):
    loc = db.location_get_id(int(cb.data.split(":")[2]))
    if not loc:
        await cb.answer("That location no longer exists.", show_alert=True)
        return
    await screen(
        cb,
        title(I_LOC, "Delete location") + f"Delete <b>{esc(loc['name'])}</b>?",
        kb_confirm("🗑 Delete", f"loc:delyes:{loc['id']}", "loc:menu"),
    )
    await cb.answer()

@dp.callback_query(F.data.startswith("loc:delyes:"))
async def loc_delete_do(cb: CallbackQuery, state: FSMContext):
    loc = db.location_get_id(int(cb.data.split(":")[2]))
    if loc:
        db.location_delete_id(loc["id"])
    await show_loc_menu(cb, state, f"{I_OK} Deleted <b>{esc(loc['name'])}</b>." if loc else "")
    await cb.answer()

# ─── History ──────────────────────────────────────────────────

async def show_hist_menu(target):
    st = db.stats()
    await screen(
        target,
        title(I_HIST, "History") + "People who were already messaged are skipped automatically.",
        kb_hist_menu(st["explore"], st["chat"]),
    )

@dp.message(Command("history"))
async def cmd_history(msg: Message, state: FSMContext):
    await state.clear()
    await show_hist_menu(msg)

@dp.callback_query(F.data == "hist:menu")
async def hist_menu(cb: CallbackQuery):
    await show_hist_menu(cb)
    await cb.answer()

@dp.callback_query(F.data.regexp(r"^hist:(explore|chat):\d+$"))
async def hist_page(cb: CallbackQuery):
    _, kind, page_str = cb.data.split(":")
    rows  = db.explore_list() if kind == "explore" else db.chat_list()
    pages = max(1, math.ceil(len(rows) / HIST_PAGE))
    page  = min(int(page_str), pages - 1)
    icon, name = KINDS[kind]
    if rows:
        chunk = rows[page * HIST_PAGE:(page + 1) * HIST_PAGE]
        body  = "\n".join(
            f"• <code>{esc(r['uid'])}</code>  <i>{esc(r['sent_at'])}</i>" for r in chunk
        )
        head = f"<b>{len(rows)}</b> contacted"
    else:
        body, head = "<i>Nobody contacted yet.</i>", ""
    await screen(
        cb,
        title(icon, f"{name} history") + (head + "\n\n" if head else "") + body,
        kb_hist_page(kind, page, pages, bool(rows)),
    )
    await cb.answer()

@dp.callback_query(F.data.regexp(r"^hist:clear:(explore|chat)$"))
async def hist_clear_ask(cb: CallbackQuery):
    kind = cb.data.split(":")[2]
    icon, name = KINDS[kind]
    await screen(
        cb,
        title(icon, f"Clear {name.lower()} history")
        + "This deletes the list of contacted people. They can be messaged again.\n\nAre you sure?",
        kb_confirm("🗑 Yes, clear", f"hist:clearyes:{kind}", f"hist:{kind}:0"),
    )
    await cb.answer()

@dp.callback_query(F.data.regexp(r"^hist:clearyes:(explore|chat)$"))
async def hist_clear_do(cb: CallbackQuery):
    kind = cb.data.split(":")[2]
    (db.explore_clear if kind == "explore" else db.chat_clear)()
    await show_hist_menu(cb)
    await cb.answer(f"{KINDS[kind][1]} history cleared")

# ─── Broadcast flow ───────────────────────────────────────────

def _steps_for(kind: str) -> int:
    return 4 if kind == "explore" else 3

def _head(kind: str, step: int, label: str = "") -> str:
    icon, name = KINDS[kind]
    return title(icon, f"{name} broadcast", f"step {step}/{_steps_for(kind)}") + (label + "\n\n" if label else "")

def _audience_label(d: dict) -> str:
    if d.get("kind") == "chat":
        return "All conversations (not yet contacted)"
    return "🟢 Online only" if d.get("aud") == "online" else f"{I_USERS} Everyone"

async def _flow_data(cb: CallbackQuery, state: FSMContext) -> dict | None:
    d = await state.get_data()
    if d.get("kind") not in KINDS:
        await go_home(cb, state, note=f"{I_WARN} That session expired. Please start again.")
        await cb.answer()
        return None
    return d

async def _show_speed(target, state: FSMContext, kind: str):
    await state.set_state(None)
    await screen(
        target,
        _head(kind, 1, f"{I_SPEED} Choose the delay between messages:")
        + "<i>Sniffies rate-limits new conversations. The bot enforces a 5s minimum between sends regardless of this setting. 5–10s is safe; lower values will cause 429 errors.</i>",
        kb_speed(), state,
    )

async def _show_audience(target, state: FSMContext):
    await state.set_state(None)
    await screen(target, _head("explore", 2, f"{I_USERS} Who do you want to message?"), kb_audience(), state)

async def _show_message_prompt(target, state: FSMContext, kind: str):
    await state.set_state(Flow.message)
    step = 3 if kind == "explore" else 2
    back = "step:aud" if kind == "explore" else "step:speed"
    await screen(
        target,
        _head(kind, step, f"{I_MSG} Type the message to send:")
        + "<i>Your message is deleted from the chat after you send it.</i>",
        kb_prompt(back), state,
    )

async def _show_review(target, state: FSMContext):
    d    = await state.get_data()
    kind = d["kind"]
    loc  = db.location_get_active()
    lines = []
    if kind == "explore":
        loc_label = esc(loc["name"]) if loc else "Default (LA area)"
        lines.append(f"{I_LOC} Location: <b>{loc_label}</b>")
    lines += [
        f"{I_USERS} Audience: <b>{_audience_label(d)}</b>",
        f"{I_SPEED} Delay: <b>{d['speed']:g}s</b> · ×{CONCURRENCY} parallel",
        f"\n{I_MSG} Message:\n{quote(d['message'])}",
    ]
    await state.set_state(Flow.review)
    await screen(
        target,
        _head(kind, _steps_for(kind), "Review and confirm")
        + "\n".join(lines) + "\n\nReady to send?",
        kb_review(), state,
    )

async def _after_speed(target, state: FSMContext, kind: str):
    if kind == "explore":
        await _show_audience(target, state)
    else:
        await _show_message_prompt(target, state, kind)

@dp.callback_query(F.data.regexp(r"^flow:(explore|chat)$"))
async def flow_start(cb: CallbackQuery, state: FSMContext):
    kind = cb.data.split(":")[1]
    if not is_configured():
        await cb.answer("Set your credentials first.", show_alert=True)
        await state.clear()
        await screen(cb, creds_text(f"{I_WARN} Credentials are required before sending."), kb_creds(), state)
        return
    if cancel_flags:
        await cb.answer("A broadcast is already running.", show_alert=True)
        return
    await state.clear()
    await state.update_data(kind=kind)
    await _show_speed(cb, state, kind)
    await cb.answer()

@dp.callback_query(F.data == "step:speed")
async def step_speed(cb: CallbackQuery, state: FSMContext):
    d = await _flow_data(cb, state)
    if d:
        await _show_speed(cb, state, d["kind"])
        await cb.answer()

@dp.callback_query(F.data == "step:aud")
async def step_aud(cb: CallbackQuery, state: FSMContext):
    if await _flow_data(cb, state):
        await _show_audience(cb, state)
        await cb.answer()

@dp.callback_query(F.data == "step:msg")
async def step_msg(cb: CallbackQuery, state: FSMContext):
    d = await _flow_data(cb, state)
    if d:
        await _show_message_prompt(cb, state, d["kind"])
        await cb.answer()

@dp.callback_query(F.data.regexp(r"^spd:(1|3)$"))
async def pick_speed(cb: CallbackQuery, state: FSMContext):
    d = await _flow_data(cb, state)
    if not d:
        return
    await state.update_data(speed=float(cb.data.split(":")[1]))
    await _after_speed(cb, state, d["kind"])
    await cb.answer()

@dp.callback_query(F.data == "spd:custom")
async def pick_speed_custom(cb: CallbackQuery, state: FSMContext):
    d = await _flow_data(cb, state)
    if not d:
        return
    await state.set_state(Flow.custom_speed)
    await screen(
        cb,
        _head(d["kind"], 1, f"{I_SPEED} Type the delay in seconds")
        + "Examples: <code>2</code> or <code>0.5</code>  <i>(0 = no delay)</i>",
        kb_prompt("step:speed"), state,
    )
    await cb.answer()

@dp.message(Flow.custom_speed, *TXT)
async def custom_speed_input(msg: Message, state: FSMContext):
    d = await state.get_data()
    await drop(msg)
    try:
        speed = float(msg.text.strip().replace(",", "."))
        if not (0 <= speed <= 3600):
            raise ValueError
    except ValueError:
        await refresh(
            state, msg,
            _head(d["kind"], 1, f"{I_SPEED} Type the delay in seconds")
            + f"{I_FAIL} Please enter a number between 0 and 3600.",
            kb_prompt("step:speed"),
        )
        return
    await state.update_data(speed=speed)
    await _after_speed(msg, state, d["kind"])

@dp.callback_query(F.data.regexp(r"^aud:(online|all)$"))
async def pick_audience(cb: CallbackQuery, state: FSMContext):
    d = await _flow_data(cb, state)
    if not d:
        return
    await state.update_data(aud=cb.data.split(":")[1])
    await _show_message_prompt(cb, state, d["kind"])
    await cb.answer()

@dp.message(Flow.message, *TXT)
async def message_input(msg: Message, state: FSMContext):
    text = msg.text.strip()
    await drop(msg)
    if not text:
        return
    await state.update_data(message=text)
    await _show_review(msg, state)

# ─── Broadcast runner ─────────────────────────────────────────

def _render_progress(head_text: str, st: dict, total: int, skipped: int, started: float) -> str:
    elapsed = time.monotonic() - started
    eta = ""
    if st["done"] and st["done"] < total:
        eta = f" · ETA {dur(elapsed / st['done'] * (total - st['done']))}"
    return (
        head_text
        + f"<code>{bar(st['done'], total)}</code>\n"
        + f"Processed <b>{st['done']}/{total}</b>\n"
        + f"{I_OK} Sent <b>{st['success']}</b>   {I_FAIL} Failed <b>{st['failed']}</b>   {I_SKIP} Skipped <b>{skipped}</b>\n"
        + f"⏱ {dur(elapsed)}{eta}"
    )

def _errors_text(errors: Counter) -> str:
    if not errors:
        return ""
    top = "\n".join(
        f"• <code>{esc(str(k))[:120]}</code> ×{v}" for k, v in errors.most_common(5)
    )
    return f"\n\n<b>Top failure reasons (see sniffies_debug.log for full details)</b>\n{top}"

def _call(fn, *args) -> tuple[bool, str]:
    try:
        return fn(*args)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"

async def _run_broadcast(
    panel: tuple[int, int],
    user_id: int,
    kind: str,
    items: list,
    send,
    on_ok,
    speed: float,
    head_text: str,
    skipped: int,
) -> dict:
    loop    = asyncio.get_running_loop()
    total   = len(items)
    queue   = asyncio.Queue()
    for it in items:
        queue.put_nowait(it)

    st      = {"success": 0, "failed": 0, "done": 0}
    errors  = Counter()
    started = time.monotonic()
    last_ui = 0.0

    async def progress(force: bool = False):
        nonlocal last_ui
        now = loop.time()
        if not force and now - last_ui < 2.0:
            return
        last_ui = now
        await edit_msg(
            panel[0], panel[1],
            _render_progress(head_text, st, total, skipped, started),
            kb_running(kind),
        )

    async def worker():
        while not cancel_flags.get(user_id):
            try:
                item = queue.get_nowait()
            except asyncio.QueueEmpty:
                return

            # Retry up to 4 times on 429 rate-limit with exponential backoff.
            # Sniffies rate-limits new_conversation per account; hitting it means
            # we sent too fast — back off and retry rather than counting as failed.
            ok, detail = False, ""
            for attempt in range(4):
                ok, detail = await loop.run_in_executor(executor, send, item)
                if ok:
                    break
                is_429 = "429" in detail
                if not is_429 or attempt == 3:
                    break
                wait = 10 * (2 ** attempt)   # 10s, 20s, 40s
                log.warning("rate-limited (429), backing off %ds (attempt %d/4)…", wait, attempt + 1)
                # Update progress so user sees we are paused
                await edit_msg(
                    panel[0], panel[1],
                    _render_progress(head_text, st, total, skipped, started)
                    + f"\n⏸ <i>Rate limited — waiting {wait}s before retry…</i>",
                    kb_running(kind),
                )
                await asyncio.sleep(wait)
                if cancel_flags.get(user_id):
                    return

            if ok:
                on_ok(item)
                st["success"] += 1
            else:
                st["failed"] += 1
                errors[detail] += 1
                log.warning("%s send failed: %s", kind, detail)
            st["done"] += 1
            await progress()
            # Always enforce at least 5s between sends regardless of user speed setting.
            # Sniffies rate-limit window appears to be ~5 req/min on new_conversation.
            min_delay = 5.0
            delay = max(speed, min_delay)
            if not queue.empty():
                await asyncio.sleep(delay)

    async def presence_heartbeat():
        """
        Keep the Sniffies session alive AND refresh __cf_bm every 90 seconds.
        Without this, Cloudflare's __cf_bm cookie (TTL ~30 min) goes stale and
        the server starts rejecting requests mid-broadcast.
        """
        while not cancel_flags.get(user_id):
            await asyncio.sleep(90)
            if cancel_flags.get(user_id):
                break
            log.debug("presence heartbeat firing…")
            await loop.run_in_executor(executor, api.update_presence)

    await asyncio.gather(
        presence_heartbeat(),
        *(worker() for _ in range(min(CONCURRENCY, total))),
    )
    return {
        **st,
        "errors":    errors,
        "cancelled": bool(cancel_flags.get(user_id)),
        "elapsed":   time.monotonic() - started,
    }

@dp.callback_query(F.data.regexp(r"^cancel:(explore|chat)$"))
async def cancel_running(cb: CallbackQuery):
    if cb.from_user.id in cancel_flags:
        cancel_flags[cb.from_user.id] = True
        await cb.answer("Cancelling…")
    else:
        await cb.answer("Nothing is running.")

@dp.callback_query(F.data == "go", StateFilter(Flow.review))
async def flow_go(cb: CallbackQuery, state: FSMContext):
    d = await _flow_data(cb, state)
    if not d:
        return
    if not d.get("message") or d.get("speed") is None:
        await go_home(cb, state, note=f"{I_WARN} That session expired. Please start again.")
        await cb.answer()
        return
    if cancel_flags:
        await cb.answer("A broadcast is already running.", show_alert=True)
        return

    kind    = d["kind"]
    speed   = d["speed"]
    message = d["message"]
    aud     = d.get("aud", "all")
    user_id = cb.from_user.id
    panel   = (cb.message.chat.id, cb.message.message_id)

    await state.clear()
    cancel_flags[user_id] = False
    await cb.answer()

    icon, name = KINDS[kind]
    base_head  = title(icon, f"{name} broadcast")
    fetch_text = "users from the map" if kind == "explore" else "conversations"
    await screen(cb, base_head + f"{I_MSG} Fetching {fetch_text}…", kb_running(kind))

    loop = asyncio.get_running_loop()
    try:
        if kind == "explore":
            online_only = (aud == "online")
            raw_users   = await loop.run_in_executor(None, api.fetch_map_users, online_only)

            seen_now, items = set(), []
            for u in raw_users:
                uid = u.get("_id", "")
                if uid and uid not in seen_now and not db.explore_seen(uid):
                    seen_now.add(uid)
                    items.append(u)

            found   = len(raw_users)
            loc     = db.location_get_active()
            loc_label = esc(loc["name"]) if loc else "Default (LA area)"
            send    = lambda u: _call(api.send_to_user, u["_id"], message)
            on_ok   = lambda u: db.explore_add(u["_id"])
            context = f"{I_LOC} <b>{loc_label}</b> · {_audience_label(d)} · {I_SPEED} {speed:g}s ×{CONCURRENCY}\n\n"

        else:
            convs = await loop.run_in_executor(None, api.fetch_conversations)
            items = [c for c in convs if not db.chat_seen(c.get("_partner", ""))]
            found = len(convs)
            send  = lambda c: _call(api.send_to_conv, c["_id"], c["_partner"], message)
            on_ok = lambda c: db.chat_add(c.get("_partner", ""), c["_id"])
            context = f"{I_SPEED} {speed:g}s ×{CONCURRENCY}\n\n"

    except Exception as e:
        cancel_flags.pop(user_id, None)
        await edit_msg(
            *panel,
            base_head + f"{I_FAIL} Could not fetch the list:\n<code>{esc(e)}</code>\n\n"
            "Your Cookie or User ID may have expired.",
            kb([b(f"{I_KEY} Credentials", "cfg:menu")], back_row("nav:home")),
        )
        return

    skipped = found - len(items)
    if not items:
        cancel_flags.pop(user_id, None)
        await edit_msg(
            *panel,
            base_head + context + f"Found <b>{found}</b> · nobody new to message "
            f"({skipped} already contacted).",
            kb_done(kind),
        )
        return

    res = await _run_broadcast(panel, user_id, kind, items, send, on_ok, speed,
                               base_head + context, skipped)
    cancel_flags.pop(user_id, None)

    summary = (
        f"{I_OK} Sent: <b>{res['success']}</b>\n"
        f"{I_FAIL} Failed: <b>{res['failed']}</b>\n"
        f"{I_SKIP} Skipped (already contacted): <b>{skipped}</b>\n"
        f"{I_USERS} Total found: <b>{found}</b>\n"
        f"⏱ Time: <b>{dur(res['elapsed'])}</b>"
    )
    prefix = "🛑 <b>Cancelled</b> · " + f"{len(items) - res['done']} remaining\n\n" \
        if res["cancelled"] else "🏁 <b>Done</b>\n\n"
    await edit_msg(*panel, base_head + prefix + summary + _errors_text(res["errors"]), kb_done(kind))

# ─── Backup / Restore ─────────────────────────────────────────

def _stats_text(st: dict) -> str:
    return (
        f"{I_EXPLORE} Explore history: <b>{st['explore']}</b>\n"
        f"{I_CHAT} Chat history: <b>{st['chat']}</b>\n"
        f"{I_LOC} Locations: <b>{st['locations']}</b>\n"
        f"{I_KEY} Credentials: <b>{'saved' if st['has_auth'] else 'not set'}</b>"
    )

def _cleanup_restore_dir(path: str | None):
    if path:
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)

def _prune_safety_copies(keep: int = 3):
    folder = os.path.dirname(os.path.abspath(db.DB_PATH))
    files  = sorted(f for f in os.listdir(folder) if f.startswith("pre_restore_") and f.endswith(".db"))
    for f in files[:-keep]:
        try:
            os.remove(os.path.join(folder, f))
        except OSError:
            pass

async def _send_backup(chat_id: int):
    tmpdir = tempfile.mkdtemp(prefix="snf_backup_")
    path   = os.path.join(tmpdir, f"sniffies_backup_{datetime.now():%Y%m%d_%H%M%S}.db")
    try:
        await asyncio.get_running_loop().run_in_executor(None, db.backup_to, path)
        await bot.send_document(
            chat_id,
            FSInputFile(path),
            caption=(
                title(I_BACKUP, "Database backup")
                + _stats_text(db.stats())
                + "\n\n<i>Contains your Cookie. Keep it private. Restore with /restore.</i>"
            ),
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

@dp.message(Command("backup"))
async def cmd_backup(msg: Message, state: FSMContext):
    if not is_owner(msg.from_user.id):
        await msg.answer(f"{I_FAIL} You are not allowed to use this command.")
        return
    await state.clear()
    try:
        await _send_backup(msg.chat.id)
    except Exception as e:
        log.exception("Backup failed")
        await msg.answer(f"{I_FAIL} Backup failed: <code>{esc(e)}</code>")

@dp.callback_query(F.data == "bk:do")
async def bk_do(cb: CallbackQuery):
    if not is_owner(cb.from_user.id):
        await cb.answer("You are not allowed to do this.", show_alert=True)
        return
    await cb.answer("Preparing backup…")
    try:
        await _send_backup(cb.message.chat.id)
    except Exception as e:
        log.exception("Backup failed")
        await bot.send_message(cb.message.chat.id, f"{I_FAIL} Backup failed: <code>{esc(e)}</code>")

async def _start_restore(target, state: FSMContext, user_id: int):
    if not is_owner(user_id):
        await screen(target, f"{I_FAIL} You are not allowed to use this command.", kb_back_home())
        return
    if cancel_flags:
        await screen(target, f"{I_WARN} A broadcast is running. Cancel it first.", kb_back_home())
        return
    await state.clear()
    await state.set_state(Restore.file)
    await screen(
        target,
        title(I_RESTORE, "Restore database")
        + "Send me a backup file (<code>.db</code>) created by /backup.\n\n"
        + f"{I_WARN} <i>This replaces ALL current data: history, locations and credentials.</i>",
        kb_prompt("nav:settings"), state,
    )

@dp.message(Command("restore"))
async def cmd_restore(msg: Message, state: FSMContext):
    await _start_restore(msg, state, msg.from_user.id)

@dp.callback_query(F.data == "rs:start")
async def rs_start(cb: CallbackQuery, state: FSMContext):
    await _start_restore(cb, state, cb.from_user.id)
    await cb.answer()

@dp.message(Restore.file, F.document)
async def restore_receive(msg: Message, state: FSMContext):
    doc = msg.document
    if doc.file_size and doc.file_size > MAX_RESTORE_BYTES:
        await refresh(
            state, msg,
            title(I_RESTORE, "Restore database")
            + f"{I_FAIL} That file is too large (max 20 MB). Send another file.",
            kb_prompt("nav:settings"),
        )
        return

    tmpdir = tempfile.mkdtemp(prefix="snf_restore_")
    path   = os.path.join(tmpdir, "upload.db")
    try:
        await bot.download(doc, destination=path)
        info = await asyncio.get_running_loop().run_in_executor(None, db.inspect_backup, path)
    except ValueError as e:
        shutil.rmtree(tmpdir, ignore_errors=True)
        await refresh(
            state, msg,
            title(I_RESTORE, "Restore database")
            + f"{I_FAIL} {esc(e)}\n\nSend another file.",
            kb_prompt("nav:settings"),
        )
        return
    except Exception as e:
        log.exception("Restore download failed")
        shutil.rmtree(tmpdir, ignore_errors=True)
        await refresh(
            state, msg,
            title(I_RESTORE, "Restore database")
            + f"{I_FAIL} Could not read the file: <code>{esc(e)}</code>",
            kb_prompt("nav:settings"),
        )
        return

    await state.update_data(restore_path=path)
    await state.set_state(Restore.confirm)
    await refresh(
        state, msg,
        title(I_RESTORE, "Restore database", "confirm")
        + f"{I_OK} Backup file is valid.\n\n"
        + "<b>Backup contains</b>\n" + _stats_text(info) + "\n\n"
        + "<b>Current database</b>\n" + _stats_text(db.stats()) + "\n\n"
        + "A safety copy of the current database is kept on the server first.",
        kb_confirm("♻️ Restore", "rs:confirm", "rs:cancel"),
    )

@dp.callback_query(F.data == "rs:cancel")
async def rs_cancel(cb: CallbackQuery, state: FSMContext):
    _cleanup_restore_dir((await state.get_data()).get("restore_path"))
    await state.clear()
    await screen(cb, title(I_SET, "Settings") + f"{I_OK} Restore cancelled.", kb_settings())
    await cb.answer()

@dp.callback_query(F.data == "rs:confirm", StateFilter(Restore.confirm))
async def rs_confirm(cb: CallbackQuery, state: FSMContext):
    if not is_owner(cb.from_user.id):
        await cb.answer("Not allowed.", show_alert=True)
        return
    if cancel_flags:
        await cb.answer("A broadcast is running. Try again when it finishes.", show_alert=True)
        return

    path = (await state.get_data()).get("restore_path")
    await state.clear()
    if not path or not os.path.exists(path):
        await screen(cb, f"{I_WARN} The uploaded file is gone. Run /restore again.", kb_back_home())
        await cb.answer()
        return

    loop = asyncio.get_running_loop()
    try:
        safety = os.path.join(
            os.path.dirname(os.path.abspath(db.DB_PATH)),
            f"pre_restore_{datetime.now():%Y%m%d_%H%M%S}.db",
        )
        await loop.run_in_executor(None, db.backup_to, safety)
        await loop.run_in_executor(None, db.restore_from, path)
        _prune_safety_copies()
        await screen(
            cb,
            title(I_RESTORE, "Restore database")
            + f"{I_OK} <b>Database restored.</b>\n\n" + _stats_text(db.stats()),
            kb_done(),
        )
    except Exception as e:
        log.exception("Restore failed")
        await screen(
            cb,
            title(I_RESTORE, "Restore database")
            + f"{I_FAIL} Restore failed: <code>{esc(e)}</code>",
            kb_back_home(),
        )
    finally:
        _cleanup_restore_dir(path)
    await cb.answer()

# ─── Catch-all handlers ───────────────────────────────────────

@dp.message(StateFilter(Restore.file))
async def restore_wrong_input(msg: Message):
    await drop(msg)
    await msg.answer(f"{I_WARN} Please send the backup as a <b>file</b>, or press Cancel above.")

@dp.message(StateFilter(
    Flow.review, Flow.custom_speed, Flow.message,
    Cfg.cookie, Cfg.user_id,
    Loc.query, Loc.name,
    Restore.confirm,
))
async def stray_input(msg: Message):
    await drop(msg)

@dp.message(StateFilter(None))
async def unknown_message(msg: Message, state: FSMContext):
    await msg.answer(
        "I didn't understand that. Use the menu below or /help.\n\n" + home_text(),
        reply_markup=kb_home(),
    )

@dp.callback_query()
async def stale_callback(cb: CallbackQuery, state: FSMContext):
    await cb.answer("This button is no longer active.")
    if cb.message:
        await go_home(cb, state)

# ─── Startup ──────────────────────────────────────────────────

async def on_startup():
    await bot.set_my_commands([
        BotCommand(command="menu",     description="Main menu"),
        BotCommand(command="config",   description="Credentials (Cookie & User ID)"),
        BotCommand(command="location", description="Manage locations"),
        BotCommand(command="history",  description="View & clear history"),
        BotCommand(command="backup",   description="Download database backup"),
        BotCommand(command="restore",  description="Restore database from backup"),
        BotCommand(command="help",     description="Help"),
        BotCommand(command="cancel",   description="Cancel current action"),
    ])

async def main():
    db.init()
    await on_startup()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
