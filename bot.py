"""
Телеграм-бот регистрации на мероприятия (Амбассадоры отдыха).
- Мини-приложение (Web App) для регистрации гостей по их Telegram-аккаунту.
- Админ-панель в мини-приложении (видна только администраторам) и в боте:
  таблица регистраций, добавление мероприятий и администраторов.
- Первый вход в админ-панель бота привязан к токену (ADMIN_TOKEN).
"""

import asyncio
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import sqlite3
from datetime import datetime
from urllib.parse import parse_qsl

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    WebAppInfo,
)
from aiohttp import web

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("eventbot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "9182391826:AAHTFhXStEQIvi4FnmkCEwDUIWuofvwCLto")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "ambassadors-admin")
WEBAPP_URL = os.getenv("WEBAPP_URL", "http://localhost:8080/")
DB_PATH = os.getenv("DB_PATH", "bot.db")
PORT = int(os.getenv("PORT", "8080"))
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp")

# Предустановленные администраторы (Telegram ID): добавляются в таблицу admins
# при первом запуске и видят кнопку «Админ-панель» в мини-приложении.
PRESET_ADMINS = [1087353427]

# Предустановленные мероприятия: добавляются при первом запуске,
# если таблица событий пустая (название, дата/время, цена, описание).
DEFAULT_EVENTS = [
    ("Вечер игры «Бункер»", "15 декабря, сбор в 18:00", "400 ₽",
     "Настольная игра «Бункер». Площадка: PEREPLЁT, наб. Обводного канала, 118АУ"),
]

# ---------------------------------------------------------------------------
# База данных
# ---------------------------------------------------------------------------

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS admins(
            user_id   INTEGER PRIMARY KEY,
            username  TEXT,
            added_at  TEXT
        );
        CREATE TABLE IF NOT EXISTS events(
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            title       TEXT NOT NULL,
            event_date  TEXT,
            price       TEXT,
            description TEXT,
            is_active   INTEGER DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS registrations(
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id   INTEGER REFERENCES events(id),
            user_id    INTEGER,
            username   TEXT,
            name       TEXT,
            phone      TEXT,
            comment    TEXT,
            created_at TEXT
        );
        """
    )
    for preset_id in PRESET_ADMINS:
        conn.execute(
            "INSERT OR IGNORE INTO admins(user_id, username, added_at) VALUES(?,?,?)",
            (preset_id, "", datetime.now().isoformat(timespec="seconds")),
        )
    events_empty = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    if events_empty:
        for title, date, price, descr in DEFAULT_EVENTS:
            conn.execute(
                "INSERT INTO events(title, event_date, price, description) VALUES(?,?,?,?)",
                (title, date, price, descr),
            )
    conn.commit()
    conn.close()


def is_admin(user_id: int) -> bool:
    conn = db()
    row = conn.execute("SELECT 1 FROM admins WHERE user_id=?", (user_id,)).fetchone()
    conn.close()
    return row is not None


def add_admin(user_id: int, username: str) -> None:
    conn = db()
    conn.execute(
        "INSERT OR IGNORE INTO admins(user_id, username, added_at) VALUES(?,?,?)",
        (user_id, username, datetime.now().isoformat(timespec="seconds")),
    )
    conn.commit()
    conn.close()


def get_events(active_only: bool = True) -> list[sqlite3.Row]:
    conn = db()
    q = "SELECT * FROM events"
    if active_only:
        q += " WHERE is_active=1"
    q += " ORDER BY id DESC"
    rows = conn.execute(q).fetchall()
    conn.close()
    return rows


def get_registrations(event_id: int | None = None) -> list[sqlite3.Row]:
    conn = db()
    q = (
        "SELECT r.*, e.title AS event_title FROM registrations r "
        "LEFT JOIN events e ON e.id = r.event_id"
    )
    params: tuple = ()
    if event_id:
        q += " WHERE r.event_id=?"
        params = (event_id,)
    q += " ORDER BY r.id"
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return rows


def insert_registration(event_id, user_id, username, name, comment) -> int:
    conn = db()
    cur = conn.execute(
        "INSERT INTO registrations(event_id,user_id,username,name,comment,created_at)"
        " VALUES(?,?,?,?,?,?)",
        (event_id, user_id, username, name, comment,
         datetime.now().isoformat(timespec="seconds")),
    )
    conn.commit()
    rid = cur.lastrowid
    conn.close()
    return rid


# ---------------------------------------------------------------------------
# Таблица регистраций (текст + CSV)
# ---------------------------------------------------------------------------

def _clip(text: str, width: int) -> str:
    text = (text or "").replace("\n", " ")
    return text[: width - 1] + "…" if len(text) > width else text.ljust(width)


def render_table(rows: list[sqlite3.Row]) -> str:
    def h(text: str, w: int) -> str:
        return text[:w].ljust(w) + " "
    header = (h("ID", 4) + h("Имя", 14) + h("Telegram", 16)
              + h("Мероприятие", 16) + h("Комментарий", 14) + h("Дата", 12))
    line = "─" * len(header)
    body = []
    for r in rows:
        tg_name = f"@{r['username']}" if r["username"] else "—"
        body.append(
            h(str(r["id"]), 4)
            + h(_clip(r["name"], 14).strip(), 14)
            + h(_clip(tg_name, 16).strip(), 16)
            + h(_clip(r["event_title"] or "—", 16).strip(), 16)
            + h(_clip(r["comment"] or "—", 14).strip(), 14)
            + h((r["created_at"] or "")[:10], 12)
        )
    return "\n".join([header, line, *body]) if body else "Пока пусто — регистраций нет."


def make_csv(rows: list[sqlite3.Row]) -> BufferedInputFile:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "имя", "telegram", "комментарий", "мероприятие",
                     "дата регистрации"])
    for r in rows:
        username = f"@{r['username']}" if r["username"] else ""
        writer.writerow([r["id"], r["name"], username, r["comment"],
                         r["event_title"] or "", r["created_at"]])
    return BufferedInputFile(buf.getvalue().encode("utf-8-sig"), filename="registrations.csv")


# ---------------------------------------------------------------------------
# Клавиатуры
# ---------------------------------------------------------------------------

def admin_panel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📋 Регистрации", callback_data="regs:menu")],
        [InlineKeyboardButton(text="📅 Мероприятия", callback_data="events:menu")],
        [InlineKeyboardButton(text="➕ Добавить мероприятие", callback_data="event:add")],
        [InlineKeyboardButton(text="👤 Администраторы", callback_data="admins:menu")],
    ])


def events_pick_kb(prefix: str) -> InlineKeyboardMarkup:
    events = get_events(active_only=False)
    buttons = [[InlineKeyboardButton(text=e["title"], callback_data=f"{prefix}{e['id']}")]
               for e in events]
    buttons.append([InlineKeyboardButton(text="🔙 В панель", callback_data="panel")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# ---------------------------------------------------------------------------
# Бот: хендлеры
# ---------------------------------------------------------------------------

dp = Dispatcher(storage=MemoryStorage())
bot = Bot(token=BOT_TOKEN)


class AddEvent(StatesGroup):
    title = State()
    date = State()
    price = State()
    description = State()


class AuthToken(StatesGroup):
    waiting = State()


class AddAdmin(StatesGroup):
    tg_id = State()


@dp.message(Command("start"))
async def cmd_start(message: Message) -> None:
    buttons = []
    if WEBAPP_URL:
        buttons.append([InlineKeyboardButton(
            text="📝 Зарегистрироваться на мероприятие",
            web_app=WebAppInfo(url=WEBAPP_URL))])
    kb = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
    events = get_events()
    events_text = "\n".join(
        f"• <b>{e['title']}</b> — {e['event_date'] or 'дата уточняется'}, "
        f"{e['price'] or 'вход свободный'}" for e in events
    ) or "Пока мероприятий нет — следите за анонсами."
    await message.answer(
        "Привет! Это бот регистрации <b>Амбассадоров отдыха</b>.\n\n"
        f"{events_text}\n\n"
        "Нажми кнопку ниже, чтобы зарегистрироваться через мини-приложение.",
        reply_markup=kb,
    )


@dp.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext) -> None:
    if is_admin(message.from_user.id):
        await message.answer("🛠 Админ-панель:", reply_markup=admin_panel_kb())
    else:
        await state.set_state(AuthToken.waiting)
        await message.answer("Введите токен администратора:")


@dp.message(AuthToken.waiting)
async def process_token(message: Message, state: FSMContext) -> None:
    if message.text and message.text.strip() == ADMIN_TOKEN:
        add_admin(message.from_user.id, message.from_user.username or "")
        await state.clear()
        await message.answer(
            "✅ Токен принят, доступ открыт.\n🛠 Админ-панель:",
            reply_markup=admin_panel_kb(),
        )
    else:
        await message.answer("❌ Неверный токен. Попробуйте ещё раз или /admin.")


@dp.callback_query(F.data == "panel")
async def cb_panel(call: CallbackQuery) -> None:
    await call.message.edit_text("🛠 Админ-панель:", reply_markup=admin_panel_kb())


# ---- Регистрации -----------------------------------------------------------

@dp.callback_query(F.data == "regs:menu")
async def cb_regs_menu(call: CallbackQuery) -> None:
    await call.message.edit_text(
        "Выберите мероприятие для просмотра регистраций:",
        reply_markup=events_pick_kb("regs:evt:"),
    )


async def send_table(message: Message, event_id: int | None, title: str) -> None:
    rows = get_registrations(event_id)
    table = render_table(rows)
    await message.answer(
        f"📋 <b>Регистрации: {title}</b> ({len(rows)})\n\n<pre>{table}</pre>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="⬇️ Скачать CSV", callback_data=f"csv:{event_id or 0}"),
            InlineKeyboardButton(text="🔙 В панель", callback_data="panel"),
        ]]),
    )


@dp.callback_query(F.data.startswith("regs:evt:"))
async def cb_regs_table(call: CallbackQuery) -> None:
    event_id = int(call.data.split(":")[-1])
    conn = db()
    ev = conn.execute("SELECT title FROM events WHERE id=?", (event_id,)).fetchone()
    conn.close()
    await call.answer()
    await send_table(call.message, event_id, ev["title"] if ev else "—")


@dp.callback_query(F.data.startswith("csv:"))
async def cb_csv(call: CallbackQuery) -> None:
    event_id = int(call.data.split(":")[-1]) or None
    rows = get_registrations(event_id)
    await call.answer()
    await call.message.answer_document(make_csv(rows), caption="Регистрации (CSV)")


# ---- Мероприятия -----------------------------------------------------------

@dp.callback_query(F.data == "events:menu")
async def cb_events_menu(call: CallbackQuery) -> None:
    events = get_events(active_only=False)
    text = "📅 Мероприятия:\n\n" + ("\n".join(
        f"{e['id']}. <b>{e['title']}</b> — {e['event_date'] or '—'}, {e['price'] or '—'} "
        f"({'активно' if e['is_active'] else 'скрыто'})" for e in events
    ) or "Пока нет ни одного мероприятия.")
    buttons = []
    for e in events:
        buttons.append([
            InlineKeyboardButton(
                text=("🙈 Скрыть" if e["is_active"] else "👁 Показать") + f" {e['id']}",
                callback_data=f"evt:tgl:{e['id']}"),
            InlineKeyboardButton(text=f"🗑 Удалить {e['id']}", callback_data=f"evt:del:{e['id']}"),
        ])
    buttons.append([InlineKeyboardButton(text="🔙 В панель", callback_data="panel")])
    await call.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@dp.callback_query(F.data.startswith("evt:tgl:"))
async def cb_event_toggle(call: CallbackQuery) -> None:
    event_id = int(call.data.split(":")[-1])
    conn = db()
    conn.execute("UPDATE events SET is_active=1-is_active WHERE id=?", (event_id,))
    conn.commit()
    conn.close()
    await call.answer("Статус изменён")
    await cb_events_menu(call)


@dp.callback_query(F.data.startswith("evt:del:"))
async def cb_event_delete(call: CallbackQuery) -> None:
    event_id = int(call.data.split(":")[-1])
    conn = db()
    conn.execute("DELETE FROM events WHERE id=?", (event_id,))
    conn.commit()
    conn.close()
    await call.answer("Мероприятие удалено")
    await cb_events_menu(call)


@dp.callback_query(F.data == "event:add")
async def cb_event_add(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AddEvent.title)
    await call.message.answer("Введите название мероприятия (например: Турнир по CS2):")
    await call.answer()


@dp.message(AddEvent.title)
async def add_event_title(message: Message, state: FSMContext) -> None:
    await state.update_data(title=message.text.strip())
    await state.set_state(AddEvent.date)
    await message.answer("Введите дату и время (например: 2 декабря, 19:00):")


@dp.message(AddEvent.date)
async def add_event_date(message: Message, state: FSMContext) -> None:
    await state.update_data(date=message.text.strip())
    await state.set_state(AddEvent.price)
    await message.answer("Введите цену входа (например: 1500 ₽ или «бесплатно»):")


@dp.message(AddEvent.price)
async def add_event_price(message: Message, state: FSMContext) -> None:
    await state.update_data(price=message.text.strip())
    await state.set_state(AddEvent.description)
    await message.answer("Короткое описание (или отправьте «-» чтобы пропустить):")


@dp.message(AddEvent.description)
async def add_event_description(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    descr = "" if message.text.strip() == "-" else message.text.strip()
    conn = db()
    conn.execute(
        "INSERT INTO events(title, event_date, price, description) VALUES(?,?,?,?)",
        (data["title"], data["date"], data["price"], descr),
    )
    conn.commit()
    conn.close()
    await state.clear()
    await message.answer(
        f"✅ Мероприятие «{data['title']}» добавлено и доступно для регистрации.",
        reply_markup=admin_panel_kb(),
    )


# ---- Администраторы --------------------------------------------------------

@dp.callback_query(F.data == "admins:menu")
async def cb_admins(call: CallbackQuery) -> None:
    conn = db()
    rows = conn.execute("SELECT * FROM admins ORDER BY added_at").fetchall()
    conn.close()
    listing = "\n".join(
        f"• @{r['username'] or '—'} (id {r['user_id']})" for r in rows
    ) or "Пока пусто."
    text = "👤 Администраторы:\n\n" + listing
    await call.message.edit_text(
        text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="➕ Добавить админа", callback_data="admins:add")],
            [InlineKeyboardButton(text="🔙 В панель", callback_data="panel")],
        ]))


@dp.callback_query(F.data == "admins:add")
async def cb_admin_add(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AddAdmin.tg_id)
    await call.message.answer(
        "Введите Telegram ID пользователя, которого нужно сделать администратором "
        "(например: 1087353427).\nID можно узнать через @userinfobot:"
    )
    await call.answer()


@dp.message(AddAdmin.tg_id)
async def add_admin_by_id(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text.isdigit():
        await message.answer("❌ Нужен числовой Telegram ID. Попробуйте ещё раз:")
        return
    tg_id = int(text)
    add_admin(tg_id, "")
    await state.clear()
    await message.answer(
        f"✅ Пользователь {tg_id} добавлен в администраторы.\n"
        "Он увидит кнопку «Админ-панель» в мини-приложении и получит доступ "
        "к /admin без токена (уведомления о регистрациях приходят после того, "
        "как он хотя бы раз напишет боту /start).",
        reply_markup=admin_panel_kb(),
    )


# ---------------------------------------------------------------------------
# Web App: сервер и API
# ---------------------------------------------------------------------------

def validate_init_data(init_data: str) -> dict | None:
    """Проверка подписи initData Telegram Web App."""
    try:
        data = dict(parse_qsl(init_data, strict_parsing=True))
    except ValueError:
        return None
    received_hash = data.pop("hash", None)
    if not received_hash:
        return None
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    return data if hmac.compare_digest(digest, received_hash) else None


async def handle_index(request: web.Request) -> web.Response:
    return web.FileResponse(os.path.join(WEB_DIR, "index.html"))


async def handle_events(request: web.Request) -> web.Response:
    events = get_events()
    return web.json_response([
        {"id": e["id"], "title": e["title"], "date": e["event_date"],
         "price": e["price"], "description": e["description"]}
        for e in events
    ])


async def handle_register(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad json"}, status=400)

    init_data = payload.get("initData", "")
    data = validate_init_data(init_data)
    if data is None:
        return web.json_response({"ok": False, "error": "invalid initData"}, status=403)

    event_id = payload.get("event_id")
    name = (payload.get("name") or "").strip()
    comment = (payload.get("comment") or "").strip()
    if not event_id or not name:
        return web.json_response({"ok": False, "error": "Заполните имя и выберите мероприятие"}, status=400)

    user = json.loads(data.get("user", "{}"))
    rid = insert_registration(event_id, user.get("id", 0), user.get("username", ""),
                              name, comment)

    conn = db()
    ev = conn.execute("SELECT title FROM events WHERE id=?", (event_id,)).fetchone()
    admins = conn.execute("SELECT user_id FROM admins").fetchall()
    conn.close()

    note = (f"🆕 Новая регистрация #{rid}\n"
            f"Мероприятие: {ev['title'] if ev else event_id}\n"
            f"Имя: {name}\n"
            f"Telegram: @{user.get('username') or '—'}\n"
            f"Комментарий: {comment or '—'}")
    for admin in admins:
        try:
            await bot.send_message(admin["user_id"], note)
        except Exception as exc:
            log.warning("notify admin failed: %s", exc)

    return web.json_response({"ok": True, "id": rid})


# ---- API админ-панели мини-приложения ---------------------------------------

def _user_from_init_data(data: dict | None) -> dict:
    if not data:
        return {}
    try:
        return json.loads(data.get("user", "{}"))
    except Exception:
        return {}


async def handle_is_admin(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"admin": False})
    user = _user_from_init_data(validate_init_data(payload.get("initData", "")))
    uid = int(user.get("id") or 0)
    return web.json_response({"admin": bool(uid and is_admin(uid))})


async def _admin_payload(request: web.Request) -> dict | None:
    """Возвращает payload, если запрос подписан и отправлен админом, иначе None."""
    try:
        payload = await request.json()
    except Exception:
        return None
    user = _user_from_init_data(validate_init_data(payload.get("initData", "")))
    uid = int(user.get("id") or 0)
    if not uid or not is_admin(uid):
        return None
    return payload


async def handle_admin_events(request: web.Request) -> web.Response:
    payload = await _admin_payload(request)
    if payload is None:
        return web.json_response({"ok": False, "error": "Недоступно: вы не администратор"}, status=403)
    conn = db()
    rows = conn.execute(
        "SELECT e.*, (SELECT COUNT(*) FROM registrations r WHERE r.event_id=e.id) AS cnt "
        "FROM events e ORDER BY e.id DESC"
    ).fetchall()
    conn.close()
    return web.json_response({"ok": True, "events": [
        {"id": r["id"], "title": r["title"], "date": r["event_date"],
         "price": r["price"], "description": r["description"],
         "active": bool(r["is_active"]), "count": r["cnt"]} for r in rows
    ]})


async def handle_admin_registrations(request: web.Request) -> web.Response:
    payload = await _admin_payload(request)
    if payload is None:
        return web.json_response({"ok": False, "error": "Недоступно: вы не администратор"}, status=403)
    event_id = payload.get("event_id") or None
    rows = get_registrations(event_id)
    return web.json_response({"ok": True, "registrations": [
        {"id": r["id"], "name": r["name"], "username": r["username"] or "",
         "comment": r["comment"] or "", "created_at": r["created_at"] or "",
         "event_title": r["event_title"] or ""} for r in rows
    ]})


async def handle_admin_add_event(request: web.Request) -> web.Response:
    payload = await _admin_payload(request)
    if payload is None:
        return web.json_response({"ok": False, "error": "Недоступно: вы не администратор"}, status=403)
    title = (payload.get("title") or "").strip()
    if not title:
        return web.json_response({"ok": False, "error": "Введите название мероприятия"}, status=400)
    conn = db()
    cur = conn.execute(
        "INSERT INTO events(title, event_date, price, description) VALUES(?,?,?,?)",
        (title, (payload.get("date") or "").strip(),
         (payload.get("price") or "").strip(),
         (payload.get("description") or "").strip()),
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return web.json_response({"ok": True, "id": new_id})


async def handle_admin_toggle_event(request: web.Request) -> web.Response:
    payload = await _admin_payload(request)
    if payload is None:
        return web.json_response({"ok": False, "error": "Недоступно: вы не администратор"}, status=403)
    event_id = payload.get("event_id")
    conn = db()
    conn.execute("UPDATE events SET is_active=1-is_active WHERE id=?", (event_id,))
    conn.commit()
    conn.close()
    return web.json_response({"ok": True})


async def handle_admin_delete_event(request: web.Request) -> web.Response:
    payload = await _admin_payload(request)
    if payload is None:
        return web.json_response({"ok": False, "error": "Недоступно: вы не администратор"}, status=403)
    event_id = payload.get("event_id")
    conn = db()
    conn.execute("DELETE FROM events WHERE id=?", (event_id,))
    conn.commit()
    conn.close()
    return web.json_response({"ok": True})


async def handle_admin_admins(request: web.Request) -> web.Response:
    payload = await _admin_payload(request)
    if payload is None:
        return web.json_response({"ok": False, "error": "Недоступно: вы не администратор"}, status=403)
    conn = db()
    rows = conn.execute("SELECT * FROM admins ORDER BY added_at").fetchall()
    conn.close()
    return web.json_response({"ok": True, "admins": [
        {"user_id": r["user_id"], "username": r["username"] or ""} for r in rows
    ]})


async def handle_admin_add_admin(request: web.Request) -> web.Response:
    payload = await _admin_payload(request)
    if payload is None:
        return web.json_response({"ok": False, "error": "Недоступно: вы не администратор"}, status=403)
    tg_id = payload.get("tg_id")
    try:
        tg_id = int(tg_id)
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "Нужен числовой Telegram ID"}, status=400)
    add_admin(tg_id, "")
    return web.json_response({"ok": True, "id": tg_id})


async def start_web() -> None:
    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/events", handle_events)
    app.router.add_post("/api/register", handle_register)
    app.router.add_post("/api/is_admin", handle_is_admin)
    app.router.add_post("/api/admin/events", handle_admin_events)
    app.router.add_post("/api/admin/registrations", handle_admin_registrations)
    app.router.add_post("/api/admin/add_event", handle_admin_add_event)
    app.router.add_post("/api/admin/toggle_event", handle_admin_toggle_event)
    app.router.add_post("/api/admin/delete_event", handle_admin_delete_event)
    app.router.add_post("/api/admin/admins", handle_admin_admins)
    app.router.add_post("/api/admin/add_admin", handle_admin_add_admin)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("Mini App served at http://0.0.0.0:%s", PORT)


# ---------------------------------------------------------------------------

async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Задайте BOT_TOKEN в переменных окружения")
    init_db()
    await start_web()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
