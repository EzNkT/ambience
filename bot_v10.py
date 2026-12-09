"""
Телеграм-бот регистрации на мероприятия (Амбассадоры отдыха).
- Мини-приложение (Web App) для регистрации гостей по их Telegram-аккаунту.
- Админ-панель в мини-приложении и в боте: мероприятия, регистрации,
  ручное добавление и удаление участников, администраторы.
- Автоматические напоминания участникам за 24 часа и за 2 часа до начала.
"""

import asyncio
import csv
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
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
APP_VERSION = "v10"

BOT_TOKEN = os.getenv("BOT_TOKEN", "9182391826:AAHTFhXStEQIvi4FnmkCEwDUIWuofvwCLto")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "ambassadors-admin")
WEBAPP_URL = os.getenv("WEBAPP_URL", "http://localhost:8080/")
DB_PATH = os.getenv("DB_PATH", "bot.db")
PORT = int(os.getenv("PORT", "8080"))
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp")

REMINDER_HOURS = int(os.getenv("REMINDER_HOURS", "24"))
REMINDER_SECOND_HOURS = int(os.getenv("REMINDER_SECOND_HOURS", "2"))
REMINDER_CHECK_INTERVAL = int(os.getenv("REMINDER_CHECK_INTERVAL", "900"))
try:
    REMINDER_TZ = ZoneInfo(os.getenv("REMINDER_TIMEZONE", "Europe/Moscow"))
except ZoneInfoNotFoundError:
    REMINDER_TZ = timezone(timedelta(hours=3))

PRESET_ADMINS = [1087353427]
DEFAULT_EVENTS = [
    ("Вечер игры «Бункер»", "15 декабря, сбор в 18:00", "400 ₽",
     "Настольная игра «Бункер». Площадка: PEREPLЁT, наб. Обводного канала, 118АУ"),
]


def esc(value) -> str:
    return html.escape(str(value or ""))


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
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id          INTEGER REFERENCES events(id),
            user_id           INTEGER,
            username          TEXT,
            name              TEXT,
            phone             TEXT,
            comment           TEXT,
            reminder_24h_sent INTEGER DEFAULT 0,
            reminder_2h_sent  INTEGER DEFAULT 0,
            created_at        TEXT
        );
        """
    )
    # Мягкая миграция существующей базы без удаления регистраций.
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(registrations)")}
    migrations = {
        "phone": "TEXT",
        "reminder_24h_sent": "INTEGER DEFAULT 0",
        "reminder_2h_sent": "INTEGER DEFAULT 0",
    }
    for column, definition in migrations.items():
        if column not in columns:
            conn.execute(f"ALTER TABLE registrations ADD COLUMN {column} {definition}")

    for preset_id in PRESET_ADMINS:
        conn.execute(
            "INSERT OR IGNORE INTO admins(user_id, username, added_at) VALUES(?,?,?)",
            (preset_id, "", datetime.now().isoformat(timespec="seconds")),
        )
    if conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0:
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


def get_event(event_id: int) -> sqlite3.Row | None:
    conn = db()
    row = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    conn.close()
    return row


def get_events(active_only: bool = True) -> list[sqlite3.Row]:
    conn = db()
    query = "SELECT * FROM events"
    if active_only:
        query += " WHERE is_active=1"
    query += " ORDER BY id DESC"
    rows = conn.execute(query).fetchall()
    conn.close()
    return rows


def get_registrations(event_id: int | None = None) -> list[sqlite3.Row]:
    conn = db()
    query = (
        "SELECT r.*, e.title AS event_title, e.event_date AS event_date, "
        "e.price AS event_price FROM registrations r "
        "LEFT JOIN events e ON e.id = r.event_id"
    )
    params: tuple = ()
    if event_id:
        query += " WHERE r.event_id=?"
        params = (event_id,)
    query += " ORDER BY r.id"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return rows


def get_registration(reg_id: int) -> sqlite3.Row | None:
    conn = db()
    row = conn.execute(
        "SELECT r.*, e.title AS event_title FROM registrations r "
        "LEFT JOIN events e ON e.id = r.event_id WHERE r.id=?",
        (reg_id,),
    ).fetchone()
    conn.close()
    return row


def insert_registration(event_id, user_id, username, name, comment) -> int:
    conn = db()
    cur = conn.execute(
        "INSERT INTO registrations(event_id,user_id,username,name,comment,created_at)"
        " VALUES(?,?,?,?,?,?)",
        (event_id, user_id, username, name, comment,
         datetime.now().isoformat(timespec="seconds")),
    )
    conn.commit()
    reg_id = cur.lastrowid
    conn.close()
    return reg_id


def add_registration_manual(event_id: int, name: str, phone: str = "",
                            comment: str = "") -> int:
    """Добавляет участника без привязки к Telegram-аккаунту."""
    conn = db()
    cur = conn.execute(
        "INSERT INTO registrations(event_id,user_id,username,name,phone,comment,created_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (event_id, 0, "", name, phone, comment,
         datetime.now().isoformat(timespec="seconds")),
    )
    conn.commit()
    reg_id = cur.lastrowid
    conn.close()
    return reg_id


def delete_registration(reg_id: int) -> sqlite3.Row | None:
    row = get_registration(reg_id)
    if row is None:
        return None
    conn = db()
    conn.execute("DELETE FROM registrations WHERE id=?", (reg_id,))
    conn.commit()
    conn.close()
    return row


def mark_reminder_sent(reg_id: int, reminder_type: str) -> None:
    column = {"day": "reminder_24h_sent", "soon": "reminder_2h_sent"}[reminder_type]
    conn = db()
    conn.execute(f"UPDATE registrations SET {column}=1 WHERE id=?", (reg_id,))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Таблица регистраций (текст + CSV)
# ---------------------------------------------------------------------------

def _clip(text: str, width: int) -> str:
    text = (text or "").replace("\n", " ")
    return text[: width - 1] + "…" if len(text) > width else text.ljust(width)


def render_table(rows: list[sqlite3.Row]) -> str:
    def h(text: str, width: int) -> str:
        return text[:width].ljust(width) + " "

    header = (h("ID", 4) + h("Имя", 14) + h("Телефон", 14) + h("Telegram", 16)
              + h("Мероприятие", 16) + h("Комментарий", 14) + h("Дата", 12))
    line = "─" * len(header)
    body = []
    for row in rows:
        tg_name = f"@{row['username']}" if row["username"] else "—"
        phone = row["phone"] if "phone" in row.keys() and row["phone"] else "—"
        body.append(
            h(str(row["id"]), 4)
            + h(_clip(row["name"], 14).strip(), 14)
            + h(_clip(phone, 14).strip(), 14)
            + h(_clip(tg_name, 16).strip(), 16)
            + h(_clip(row["event_title"] or "—", 16).strip(), 16)
            + h(_clip(row["comment"] or "—", 14).strip(), 14)
            + h((row["created_at"] or "")[:10], 12)
        )
    return "\n".join([header, line, *body]) if body else "Пока пусто — регистраций нет."


def make_csv(rows: list[sqlite3.Row]) -> BufferedInputFile:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "имя", "телефон", "telegram", "комментарий",
                     "мероприятие", "дата регистрации"])
    for row in rows:
        username = f"@{row['username']}" if row["username"] else ""
        phone = row["phone"] if "phone" in row.keys() and row["phone"] else ""
        writer.writerow([row["id"], row["name"], phone, username, row["comment"],
                         row["event_title"] or "", row["created_at"]])
    return BufferedInputFile(buf.getvalue().encode("utf-8-sig"), filename="registrations.csv")


# ---------------------------------------------------------------------------
# Клавиатуры и состояния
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
    buttons = [[InlineKeyboardButton(text=event["title"], callback_data=f"{prefix}{event['id']}")]
               for event in events]
    buttons.append([InlineKeyboardButton(text="🔙 В панель", callback_data="panel")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


dp = Dispatcher(storage=MemoryStorage())
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))


class AddEvent(StatesGroup):
    title = State()
    date = State()
    price = State()
    description = State()


class AuthToken(StatesGroup):
    waiting = State()


class AddAdmin(StatesGroup):
    tg_id = State()


class AddParticipant(StatesGroup):
    name = State()
    phone = State()
    comment = State()


# ---------------------------------------------------------------------------
# Бот: общие команды
# ---------------------------------------------------------------------------

@dp.message(Command("start"))
async def cmd_start(message: Message) -> None:
    buttons = []
    if WEBAPP_URL:
        buttons.append([InlineKeyboardButton(
            text="📝 Зарегистрироваться на мероприятие",
            web_app=WebAppInfo(url=WEBAPP_URL))])
    keyboard = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
    events = get_events()
    events_text = "\n".join(
        f"• <b>{esc(event['title'])}</b> — {esc(event['event_date'] or 'дата уточняется')}, "
        f"{esc(event['price'] or 'вход свободный')}" for event in events
    ) or "Пока мероприятий нет — следите за анонсами."
    await message.answer(
        "Привет! Это бот регистрации <b>Амбассадоров отдыха</b>.\n\n"
        f"{events_text}\n\n"
        "Нажми кнопку ниже, чтобы зарегистрироваться через мини-приложение. "
        "Перед мероприятием бот пришлёт напоминание.",
        reply_markup=keyboard,
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Действие отменено.")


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
    await call.answer()


# ---------------------------------------------------------------------------
# Бот: регистрации и ручное добавление участников
# ---------------------------------------------------------------------------

@dp.callback_query(F.data == "regs:menu")
async def cb_regs_menu(call: CallbackQuery) -> None:
    await call.message.edit_text(
        "Выберите мероприятие для просмотра регистраций:",
        reply_markup=events_pick_kb("regs:evt:"),
    )
    await call.answer()


async def send_table(message: Message, event_id: int | None, title: str) -> None:
    rows = get_registrations(event_id)
    buttons = []
    if event_id:
        buttons.append([
            InlineKeyboardButton(text="➕ Добавить участника", callback_data=f"regs:add:{event_id}"),
            InlineKeyboardButton(text="🗑 Удалить участника", callback_data=f"regs:delete:{event_id}"),
        ])
    buttons.append([
        InlineKeyboardButton(text="⬇️ Скачать CSV", callback_data=f"csv:{event_id or 0}"),
        InlineKeyboardButton(text="🔙 В панель", callback_data="panel"),
    ])
    await message.answer(
        f"📋 <b>Регистрации: {esc(title)}</b> ({len(rows)})\n\n"
        f"<pre>{esc(render_table(rows))}</pre>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.startswith("regs:evt:"))
async def cb_regs_table(call: CallbackQuery) -> None:
    event_id = int(call.data.split(":")[-1])
    event = get_event(event_id)
    await call.answer()
    await send_table(call.message, event_id, event["title"] if event else "—")


@dp.callback_query(F.data.startswith("csv:"))
async def cb_csv(call: CallbackQuery) -> None:
    event_id = int(call.data.split(":")[-1]) or None
    rows = get_registrations(event_id)
    await call.answer()
    await call.message.answer_document(make_csv(rows), caption="Регистрации (CSV)")


@dp.callback_query(F.data.startswith("regs:add:"))
async def cb_regs_add(call: CallbackQuery, state: FSMContext) -> None:
    event_id = int(call.data.split(":")[-1])
    event = get_event(event_id)
    if event is None:
        await call.answer("Мероприятие не найдено", show_alert=True)
        return
    await state.clear()
    await state.update_data(event_id=event_id)
    await state.set_state(AddParticipant.name)
    await call.message.answer(
        f"Добавление участника на «{esc(event['title'])}».\n"
        "Введите имя и фамилию участника.\n\nДля отмены отправьте /cancel."
    )
    await call.answer()


@dp.message(AddParticipant.name)
async def add_participant_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if not name:
        await message.answer("Введите имя и фамилию участника:")
        return
    await state.update_data(name=name)
    await state.set_state(AddParticipant.phone)
    await message.answer("Введите телефон участника или «-», чтобы пропустить:")


@dp.message(AddParticipant.phone)
async def add_participant_phone(message: Message, state: FSMContext) -> None:
    phone = (message.text or "").strip()
    await state.update_data(phone="" if phone == "-" else phone)
    await state.set_state(AddParticipant.comment)
    await message.answer("Введите комментарий или «-», чтобы пропустить:")


@dp.message(AddParticipant.comment)
async def add_participant_comment(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    comment = (message.text or "").strip()
    comment = "" if comment == "-" else comment
    event_id = data["event_id"]
    event = get_event(event_id)
    if event is None:
        await state.clear()
        await message.answer("Мероприятие уже удалено. Участник не добавлен.")
        return
    reg_id = add_registration_manual(event_id, data["name"], data.get("phone", ""), comment)
    await state.clear()
    await message.answer(
        f"✅ Участник <b>{esc(data['name'])}</b> добавлен на мероприятие "
        f"«{esc(event['title'])}».\nID регистрации: #{reg_id}\n\n"
        "Участник добавлен без привязки к Telegram, поэтому автоматические "
        "напоминания ему отправляться не будут.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📋 К регистрациям", callback_data=f"regs:evt:{event_id}"),
        ]]),
    )


# ---------------------------------------------------------------------------
# Бот: удаление участников с уведомлением
# ---------------------------------------------------------------------------

async def notify_registration_cancelled(row: sqlite3.Row) -> bool:
    if not row["user_id"]:
        return False
    try:
        await bot.send_message(
            row["user_id"],
            "❌ <b>Регистрация отклонена</b>\n\n"
            f"Ваша регистрация на мероприятие «{esc(row['event_title'] or '—')}» "
            "была отклонена организатором. Вы удалены из списка участников.\n\n"
            "Если у вас есть вопросы, свяжитесь с организаторами.",
        )
        return True
    except Exception as exc:
        log.warning("notify user %s failed: %s", row["user_id"], exc)
        return False


@dp.callback_query(F.data.startswith("regs:delete:"))
async def cb_regs_delete_menu(call: CallbackQuery) -> None:
    event_id = int(call.data.split(":")[-1])
    rows = get_registrations(event_id)
    if not rows:
        await call.answer("Нет участников для удаления", show_alert=True)
        return
    buttons = []
    for row in rows:
        label = f"🗑 {row['id']}. {_clip(row['name'], 24).strip()}"
        buttons.append([InlineKeyboardButton(
            text=label, callback_data=f"regs:delete_confirm:{row['id']}")])
    buttons.append([InlineKeyboardButton(text="🔙 Назад", callback_data=f"regs:evt:{event_id}")])
    await call.message.edit_text(
        "🗑 <b>Удаление участника</b>\n\nВыберите участника:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("regs:delete_confirm:"))
async def cb_regs_delete_confirm(call: CallbackQuery) -> None:
    reg_id = int(call.data.split(":")[-1])
    row = get_registration(reg_id)
    if row is None:
        await call.answer("Регистрация уже удалена", show_alert=True)
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Удалить и уведомить",
                              callback_data=f"regs:delete_do:{reg_id}")],
        [InlineKeyboardButton(text="🔙 Отмена",
                              callback_data=f"regs:delete:{row['event_id']}")],
    ])
    await call.message.edit_text(
        "⚠️ <b>Подтверждение удаления</b>\n\n"
        f"Участник: <b>{esc(row['name'])}</b>\n"
        f"Мероприятие: {esc(row['event_title'] or '—')}\n"
        f"Telegram: {esc('@' + row['username'] if row['username'] else '—')}\n\n"
        "Участник с привязанным Telegram получит уведомление об отклонении регистрации.",
        reply_markup=keyboard,
    )
    await call.answer()


@dp.callback_query(F.data.startswith("regs:delete_do:"))
async def cb_regs_delete_do(call: CallbackQuery) -> None:
    reg_id = int(call.data.split(":")[-1])
    row = delete_registration(reg_id)
    if row is None:
        await call.answer("Регистрация уже удалена", show_alert=True)
        return
    notified = await notify_registration_cancelled(row)
    if notified:
        status = "✅ Пользователь уведомлён."
    elif row["user_id"]:
        status = "⚠️ Не удалось доставить уведомление. Возможно, пользователь заблокировал бота."
    else:
        status = "Участник был добавлен вручную, без Telegram — уведомление не требуется."
    await call.answer("Участник удалён", show_alert=True)
    await call.message.edit_text(
        f"🗑 <b>Участник «{esc(row['name'])}» удалён</b>\n\n{status}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔙 К списку удаления",
                                 callback_data=f"regs:delete:{row['event_id']}"),
        ]]),
    )


# ---------------------------------------------------------------------------
# Бот: мероприятия
# ---------------------------------------------------------------------------

@dp.callback_query(F.data == "events:menu")
async def cb_events_menu(call: CallbackQuery) -> None:
    events = get_events(active_only=False)
    text = "📅 Мероприятия:\n\n" + ("\n".join(
        f"{event['id']}. <b>{esc(event['title'])}</b> — "
        f"{esc(event['event_date'] or '—')}, {esc(event['price'] or '—')} "
        f"({'активно' if event['is_active'] else 'скрыто'})" for event in events
    ) or "Пока нет ни одного мероприятия.")
    buttons = []
    for event in events:
        buttons.append([
            InlineKeyboardButton(
                text=("🙈 Скрыть" if event["is_active"] else "👁 Показать") + f" {event['id']}",
                callback_data=f"evt:tgl:{event['id']}"),
            InlineKeyboardButton(text=f"🗑 Удалить {event['id']}",
                                 callback_data=f"evt:del:{event['id']}"),
        ])
    buttons.append([InlineKeyboardButton(text="🔙 В панель", callback_data="panel")])
    await call.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await call.answer()


@dp.callback_query(F.data.startswith("evt:tgl:"))
async def cb_event_toggle(call: CallbackQuery) -> None:
    event_id = int(call.data.split(":")[-1])
    conn = db()
    conn.execute("UPDATE events SET is_active=1-is_active WHERE id=?", (event_id,))
    conn.commit()
    conn.close()
    await cb_events_menu(call)


@dp.callback_query(F.data.startswith("evt:del:"))
async def cb_event_delete(call: CallbackQuery) -> None:
    event_id = int(call.data.split(":")[-1])
    conn = db()
    conn.execute("DELETE FROM events WHERE id=?", (event_id,))
    conn.commit()
    conn.close()
    await cb_events_menu(call)


@dp.callback_query(F.data == "event:add")
async def cb_event_add(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AddEvent.title)
    await call.message.answer("Введите название мероприятия (например: Турнир по CS2):")
    await call.answer()


@dp.message(AddEvent.title)
async def add_event_title(message: Message, state: FSMContext) -> None:
    await state.update_data(title=(message.text or "").strip())
    await state.set_state(AddEvent.date)
    await message.answer(
        "Введите дату и время (например: 15 декабря, 18:00).\n"
        "По этой дате бот отправит участникам напоминания."
    )


@dp.message(AddEvent.date)
async def add_event_date(message: Message, state: FSMContext) -> None:
    await state.update_data(date=(message.text or "").strip())
    await state.set_state(AddEvent.price)
    await message.answer("Введите цену входа (например: 1500 ₽ или «бесплатно»):")


@dp.message(AddEvent.price)
async def add_event_price(message: Message, state: FSMContext) -> None:
    await state.update_data(price=(message.text or "").strip())
    await state.set_state(AddEvent.description)
    await message.answer("Короткое описание (или отправьте «-» чтобы пропустить):")


@dp.message(AddEvent.description)
async def add_event_description(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    descr = (message.text or "").strip()
    descr = "" if descr == "-" else descr
    conn = db()
    conn.execute(
        "INSERT INTO events(title, event_date, price, description) VALUES(?,?,?,?)",
        (data["title"], data["date"], data["price"], descr),
    )
    conn.commit()
    conn.close()
    await state.clear()
    await message.answer(
        f"✅ Мероприятие «{esc(data['title'])}» добавлено и доступно для регистрации.",
        reply_markup=admin_panel_kb(),
    )


# ---------------------------------------------------------------------------
# Бот: администраторы
# ---------------------------------------------------------------------------

@dp.callback_query(F.data == "admins:menu")
async def cb_admins(call: CallbackQuery) -> None:
    conn = db()
    rows = conn.execute("SELECT * FROM admins ORDER BY added_at").fetchall()
    conn.close()
    listing = "\n".join(
        f"• @{esc(row['username'] or '—')} (id {row['user_id']})" for row in rows
    ) or "Пока пусто."
    await call.message.edit_text(
        "👤 Администраторы:\n\n" + listing,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="➕ Добавить админа", callback_data="admins:add")],
            [InlineKeyboardButton(text="🔙 В панель", callback_data="panel")],
        ]))
    await call.answer()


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
        "к /admin без токена (уведомления приходят после того, как он хотя бы "
        "раз напишет боту /start).",
        reply_markup=admin_panel_kb(),
    )


# ---------------------------------------------------------------------------
# Web App: проверка данных и публичные API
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
    check_string = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    return data if hmac.compare_digest(digest, received_hash) else None


def _user_from_init_data(data: dict | None) -> dict:
    if not data:
        return {}
    try:
        return json.loads(data.get("user", "{}"))
    except Exception:
        return {}


async def handle_index(request: web.Request) -> web.Response:
    response = web.FileResponse(os.path.join(WEB_DIR, "index.html"))
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


async def handle_version(request: web.Request) -> web.Response:
    return web.json_response(
        {"version": APP_VERSION},
        headers={"Cache-Control": "no-store, max-age=0"},
    )


async def handle_events(request: web.Request) -> web.Response:
    events = get_events()
    return web.json_response([
        {"id": event["id"], "title": event["title"], "date": event["event_date"],
         "price": event["price"], "description": event["description"]}
        for event in events
    ])


async def handle_register(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad json"}, status=400)

    data = validate_init_data(payload.get("initData", ""))
    if data is None:
        return web.json_response({"ok": False, "error": "invalid initData"}, status=403)

    event_id = payload.get("event_id")
    name = (payload.get("name") or "").strip()
    comment = (payload.get("comment") or "").strip()
    if not event_id or not name:
        return web.json_response(
            {"ok": False, "error": "Заполните имя и выберите мероприятие"}, status=400)
    try:
        event_id = int(event_id)
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "Неверный ID мероприятия"}, status=400)
    event = get_event(event_id)
    if event is None or not event["is_active"]:
        return web.json_response({"ok": False, "error": "Мероприятие недоступно"}, status=404)

    user = _user_from_init_data(data)
    reg_id = insert_registration(event_id, user.get("id", 0), user.get("username", ""),
                                 name, comment)
    conn = db()
    admins = conn.execute("SELECT user_id FROM admins").fetchall()
    conn.close()

    note = (f"🆕 Новая регистрация #{reg_id}\n"
            f"Мероприятие: {esc(event['title'])}\n"
            f"Имя: {esc(name)}\n"
            f"Telegram: {esc('@' + user.get('username', '') if user.get('username') else '—')}\n"
            f"Комментарий: {esc(comment or '—')}")
    for admin in admins:
        try:
            await bot.send_message(admin["user_id"], note)
        except Exception as exc:
            log.warning("notify admin failed: %s", exc)

    return web.json_response({"ok": True, "id": reg_id})


# ---------------------------------------------------------------------------
# Web App: API админ-панели
# ---------------------------------------------------------------------------

async def _admin_payload(request: web.Request) -> dict | None:
    try:
        payload = await request.json()
    except Exception:
        return None
    user = _user_from_init_data(validate_init_data(payload.get("initData", "")))
    uid = int(user.get("id") or 0)
    if not uid or not is_admin(uid):
        return None
    return payload


async def handle_is_admin(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"admin": False})
    user = _user_from_init_data(validate_init_data(payload.get("initData", "")))
    uid = int(user.get("id") or 0)
    return web.json_response({"admin": bool(uid and is_admin(uid))})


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
        {"id": row["id"], "title": row["title"], "date": row["event_date"],
         "price": row["price"], "description": row["description"],
         "active": bool(row["is_active"]), "count": row["cnt"]} for row in rows
    ]})


async def handle_admin_registrations(request: web.Request) -> web.Response:
    payload = await _admin_payload(request)
    if payload is None:
        return web.json_response({"ok": False, "error": "Недоступно: вы не администратор"}, status=403)
    event_id = payload.get("event_id") or None
    rows = get_registrations(event_id)
    return web.json_response({"ok": True, "registrations": [
        {"id": row["id"], "name": row["name"], "username": row["username"] or "",
         "phone": row["phone"] or "", "comment": row["comment"] or "",
         "created_at": row["created_at"] or "", "event_title": row["event_title"] or ""}
        for row in rows
    ]})


async def handle_admin_add_participant(request: web.Request) -> web.Response:
    payload = await _admin_payload(request)
    if payload is None:
        return web.json_response({"ok": False, "error": "Недоступно: вы не администратор"}, status=403)
    event_id = payload.get("event_id")
    name = (payload.get("name") or "").strip()
    phone = (payload.get("phone") or "").strip()
    comment = (payload.get("comment") or "").strip()
    if not event_id or not name:
        return web.json_response(
            {"ok": False, "error": "Заполните имя и выберите мероприятие"}, status=400)
    try:
        event_id = int(event_id)
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "Неверный ID мероприятия"}, status=400)
    if get_event(event_id) is None:
        return web.json_response({"ok": False, "error": "Мероприятие не найдено"}, status=404)
    reg_id = add_registration_manual(event_id, name, phone, comment)
    return web.json_response({"ok": True, "id": reg_id})


async def handle_admin_delete_registration(request: web.Request) -> web.Response:
    payload = await _admin_payload(request)
    if payload is None:
        return web.json_response({"ok": False, "error": "Недоступно: вы не администратор"}, status=403)
    try:
        reg_id = int(payload.get("reg_id"))
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "Неверный ID регистрации"}, status=400)
    row = delete_registration(reg_id)
    if row is None:
        return web.json_response({"ok": False, "error": "Регистрация не найдена"}, status=404)
    notified = await notify_registration_cancelled(row)
    return web.json_response({
        "ok": True,
        "deleted": {
            "id": row["id"], "name": row["name"], "notified": notified,
            "has_telegram": bool(row["user_id"]),
        },
    })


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
        {"user_id": row["user_id"], "username": row["username"] or ""} for row in rows
    ]})


async def handle_admin_add_admin(request: web.Request) -> web.Response:
    payload = await _admin_payload(request)
    if payload is None:
        return web.json_response({"ok": False, "error": "Недоступно: вы не администратор"}, status=403)
    try:
        tg_id = int(payload.get("tg_id"))
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "Нужен числовой Telegram ID"}, status=400)
    add_admin(tg_id, "")
    return web.json_response({"ok": True, "id": tg_id})


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/version", handle_version)
    app.router.add_get("/api/events", handle_events)
    app.router.add_post("/api/register", handle_register)
    app.router.add_post("/api/is_admin", handle_is_admin)
    app.router.add_post("/api/admin/events", handle_admin_events)
    app.router.add_post("/api/admin/registrations", handle_admin_registrations)
    app.router.add_post("/api/admin/add_participant", handle_admin_add_participant)
    app.router.add_post("/api/admin/delete_registration", handle_admin_delete_registration)
    app.router.add_post("/api/admin/add_event", handle_admin_add_event)
    app.router.add_post("/api/admin/toggle_event", handle_admin_toggle_event)
    app.router.add_post("/api/admin/delete_event", handle_admin_delete_event)
    app.router.add_post("/api/admin/admins", handle_admin_admins)
    app.router.add_post("/api/admin/add_admin", handle_admin_add_admin)
    return app


async def start_web() -> None:
    runner = web.AppRunner(create_app())
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("Mini App served at http://0.0.0.0:%s", PORT)


# ---------------------------------------------------------------------------
# Автоматические напоминания
# ---------------------------------------------------------------------------

MONTHS = {
    "января": 1, "январь": 1, "янв": 1,
    "февраля": 2, "февраль": 2, "фев": 2,
    "марта": 3, "март": 3, "мар": 3,
    "апреля": 4, "апрель": 4, "апр": 4,
    "мая": 5, "май": 5,
    "июня": 6, "июнь": 6, "июн": 6,
    "июля": 7, "июль": 7, "июл": 7,
    "августа": 8, "август": 8, "авг": 8,
    "сентября": 9, "сентябрь": 9, "сен": 9,
    "октября": 10, "октябрь": 10, "окт": 10,
    "ноября": 11, "ноябрь": 11, "ноя": 11,
    "декабря": 12, "декабрь": 12, "дек": 12,
}


def parse_event_datetime(event_date: str, now: datetime | None = None) -> datetime | None:
    """Распознаёт ISO, 15.12.2026 и русские даты вида «15 декабря, сбор в 18:00»."""
    if not event_date:
        return None
    now = now or datetime.now(REMINDER_TZ)
    tz = now.tzinfo or REMINDER_TZ
    text = event_date.lower().strip()
    time_match = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text)
    hour = int(time_match.group(1)) if time_match else 12
    minute = int(time_match.group(2)) if time_match else 0

    iso_match = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if iso_match:
        year, month, day = map(int, iso_match.groups())
        try:
            return datetime(year, month, day, hour, minute, tzinfo=tz)
        except ValueError:
            return None

    dot_match = re.search(r"\b(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?", text)
    if dot_match:
        day, month, year = dot_match.groups()
        if year:
            year = int(year)
            if year < 100:
                year += 2000
        else:
            year = now.year
        try:
            result = datetime(year, int(month), int(day), hour, minute, tzinfo=tz)
            if not dot_match.group(3) and result < now - timedelta(days=1):
                result = result.replace(year=result.year + 1)
            return result
        except ValueError:
            return None

    text_match = re.search(r"\b(\d{1,2})\s+([а-яё]+)", text)
    if not text_match:
        return None
    day, month_name = text_match.groups()
    month = MONTHS.get(month_name)
    if not month:
        return None
    try:
        result = datetime(now.year, month, int(day), hour, minute, tzinfo=tz)
        if result < now - timedelta(days=1):
            result = result.replace(year=result.year + 1)
        return result
    except ValueError:
        return None


async def send_reminders(now: datetime | None = None) -> dict:
    """Отправляет напоминания и возвращает статистику отправки."""
    now = now or datetime.now(REMINDER_TZ)
    stats = {"day": 0, "soon": 0, "errors": 0}
    for event in get_events(active_only=True):
        event_dt = parse_event_datetime(event["event_date"] or "", now)
        if event_dt is None:
            continue
        delta = event_dt - now
        if delta <= timedelta(0):
            continue
        for reg in get_registrations(event["id"]):
            if not reg["user_id"]:
                continue
            if delta <= timedelta(hours=REMINDER_SECOND_HOURS):
                reminder_type = "soon"
                already_sent = reg["reminder_2h_sent"]
            elif delta <= timedelta(hours=REMINDER_HOURS):
                reminder_type = "day"
                already_sent = reg["reminder_24h_sent"]
            else:
                continue
            if already_sent:
                continue
            heading = ("мероприятие уже скоро" if reminder_type == "soon"
                       else "мероприятие завтра")
            try:
                await bot.send_message(
                    reg["user_id"],
                    f"⏰ <b>Напоминание: {heading}</b>\n\n"
                    f"Вы зарегистрированы на мероприятие:\n"
                    f"📌 <b>{esc(event['title'])}</b>\n"
                    f"🕐 {esc(event['event_date'] or 'дата уточняется')}\n"
                    f"💰 {esc(event['price'] or 'вход свободный')}\n\n"
                    "Ждём вас! Если планы изменились — напишите организаторам.",
                )
                mark_reminder_sent(reg["id"], reminder_type)
                stats[reminder_type] += 1
            except Exception as exc:
                stats["errors"] += 1
                log.warning("reminder failed for %s: %s", reg["user_id"], exc)
    return stats


async def reminder_loop() -> None:
    while True:
        try:
            stats = await send_reminders()
            if stats["day"] or stats["soon"] or stats["errors"]:
                log.info("reminders sent: %s", stats)
        except Exception as exc:
            log.error("reminder loop error: %s", exc)
        await asyncio.sleep(REMINDER_CHECK_INTERVAL)


# ---------------------------------------------------------------------------

async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Задайте BOT_TOKEN в переменных окружения")
    init_db()
    log.info("Starting Ambience bot %s", APP_VERSION)
    await start_web()
    asyncio.create_task(reminder_loop())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
