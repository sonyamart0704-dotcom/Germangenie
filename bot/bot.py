"""Telegram-бот German Genie: приветствие + бесплатный пробный файл,
через час — предложение купить курс (оплата по ссылке Stripe),
через сутки — напоминание тем, кто не купил.

Тексты сообщений лежат в texts.toml — их можно менять без правки кода.
Настройки задаются переменными окружения (см. .env.example).
"""

import asyncio
import hashlib
import hmac
import logging
import os
import re
import sqlite3
import time
import tomllib
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

BASE_DIR = Path(__file__).resolve().parent

# ---------- настройки ----------
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
STRIPE_PAYMENT_LINK = os.getenv("STRIPE_PAYMENT_LINK", "")
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "0") or 0)
OFFER_DELAY_MINUTES = float(os.getenv("OFFER_DELAY_MINUTES", "60"))
# Через сколько часов после предложения напомнить тем, кто не купил (0 — не напоминать)
REMINDER_DELAY_HOURS = float(os.getenv("REMINDER_DELAY_HOURS", "24"))
# Через сколько часов после напоминания — последнее сообщение «Что помешало?» (0 — не отправлять)
FOLLOWUP_DELAY_HOURS = float(os.getenv("FOLLOWUP_DELAY_HOURS", "48"))
# Тихие часы: с QUIET_START до QUIET_END бот не присылает предложения и напоминания
# (они уйдут утром). Одинаковые значения — тихие часы выключены.
QUIET_START = int(os.getenv("QUIET_START", "22"))
QUIET_END = int(os.getenv("QUIET_END", "9"))
TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Europe/Berlin"))
# Публичный адрес бота на Railway (Settings → Networking → Generate Domain), например
# https://germangenie-production.up.railway.app — тогда нажатия «Купить» считаются.
# Без него кнопка ведёт прямо в Stripe, как раньше.
PUBLIC_URL = os.getenv("PUBLIC_URL", "").strip().rstrip("/")
if PUBLIC_URL and not PUBLIC_URL.startswith("http"):
    PUBLIC_URL = "https://" + PUBLIC_URL
PORT = int(os.getenv("PORT", "8080"))
TRIAL_FILE = Path(os.getenv("TRIAL_FILE", str(BASE_DIR / "files" / "probe.pdf")))
DB_PATH = os.getenv("DB_PATH", str(BASE_DIR / "bot.db"))
CHECK_INTERVAL_SECONDS = 30

TEXTS = tomllib.loads((BASE_DIR / "texts.toml").read_text(encoding="utf-8"))

log = logging.getLogger("germangenie-bot")


# ---------- база подписчиков (SQLite) ----------
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS users (
                user_id      INTEGER PRIMARY KEY,
                first_name   TEXT,
                username     TEXT,
                source       TEXT,
                started_at   REAL,
                offer_due_at REAL,
                offer_sent_at REAL,
                stopped      INTEGER DEFAULT 0
            )"""
        )
        # Новые колонки для уже существующей базы
        cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "reminder_sent_at" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN reminder_sent_at REAL")
        if "followup_sent_at" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN followup_sent_at REAL")
        conn.execute("CREATE TABLE IF NOT EXISTS feedback (user_id INTEGER, reason TEXT, at REAL)")
        if "paid" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN paid INTEGER DEFAULT 0")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS buy_clicks (user_id INTEGER, source TEXT, clicked_at REAL)"
        )


def register_user(user_id: int, first_name: str, username: str | None, source: str | None) -> bool:
    """Сохраняет подписчика. Возвращает True, если человек новый."""
    now = time.time()
    due = now + OFFER_DELAY_MINUTES * 60
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO users (user_id, first_name, username, source, started_at, offer_due_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, first_name, username, source, now, due),
            )
            return True
        # Повторный /start: снова подписываем; предложение — только если ещё не отправлялось.
        conn.execute(
            "UPDATE users SET stopped = 0, first_name = ?, username = ?, "
            "offer_due_at = CASE WHEN offer_sent_at IS NULL THEN ? ELSE offer_due_at END "
            "WHERE user_id = ?",
            (first_name, username, due, user_id),
        )
        return False


def stop_user(user_id: int) -> None:
    with db() as conn:
        conn.execute("UPDATE users SET stopped = 1 WHERE user_id = ?", (user_id,))


def due_offers() -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE stopped = 0 AND offer_sent_at IS NULL AND offer_due_at <= ?",
            (time.time(),),
        ).fetchall()


def due_reminders() -> list[sqlite3.Row]:
    if REMINDER_DELAY_HOURS <= 0:
        return []
    with db() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE stopped = 0 AND paid = 0 AND offer_sent_at IS NOT NULL "
            "AND reminder_sent_at IS NULL AND offer_sent_at <= ?",
            (time.time() - REMINDER_DELAY_HOURS * 3600,),
        ).fetchall()


def mark_reminder_sent(user_id: int) -> None:
    with db() as conn:
        conn.execute("UPDATE users SET reminder_sent_at = ? WHERE user_id = ?", (time.time(), user_id))


def due_followups() -> list[sqlite3.Row]:
    if FOLLOWUP_DELAY_HOURS <= 0:
        return []
    with db() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE stopped = 0 AND paid = 0 AND reminder_sent_at IS NOT NULL "
            "AND followup_sent_at IS NULL AND reminder_sent_at <= ?",
            (time.time() - FOLLOWUP_DELAY_HOURS * 3600,),
        ).fetchall()


def mark_followup_sent(user_id: int) -> None:
    with db() as conn:
        conn.execute("UPDATE users SET followup_sent_at = ? WHERE user_id = ?", (time.time(), user_id))


def mark_paid(user_id: int) -> bool:
    with db() as conn:
        return conn.execute("UPDATE users SET paid = 1 WHERE user_id = ?", (user_id,)).rowcount > 0


def mark_offer_sent(user_id: int) -> None:
    with db() as conn:
        conn.execute("UPDATE users SET offer_sent_at = ? WHERE user_id = ?", (time.time(), user_id))


def stats() -> dict:
    with db() as conn:
        q = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
        return {
            "total": q("SELECT COUNT(*) FROM users"),
            "active": q("SELECT COUNT(*) FROM users WHERE stopped = 0"),
            "offers": q("SELECT COUNT(*) FROM users WHERE offer_sent_at IS NOT NULL"),
            "reminders": q("SELECT COUNT(*) FROM users WHERE reminder_sent_at IS NOT NULL"),
            "followups": q("SELECT COUNT(*) FROM users WHERE followup_sent_at IS NOT NULL"),
            "paid": q("SELECT COUNT(*) FROM users WHERE paid = 1"),
            "clickers": q("SELECT COUNT(DISTINCT user_id) FROM buy_clicks"),
            "clicks": q("SELECT COUNT(*) FROM buy_clicks"),
        }


def record_click(user_id: int, source: str) -> bool:
    """Записывает нажатие «Купить». Возвращает True, если человек нажал впервые."""
    with db() as conn:
        first = conn.execute("SELECT 1 FROM buy_clicks WHERE user_id = ? LIMIT 1", (user_id,)).fetchone() is None
        conn.execute("INSERT INTO buy_clicks VALUES (?, ?, ?)", (user_id, source, time.time()))
    return first


# ---------- вспомогательное ----------
def is_quiet_time(now: datetime | None = None) -> bool:
    if QUIET_START == QUIET_END:
        return False
    hour = (now or datetime.now(TIMEZONE)).hour
    if QUIET_START < QUIET_END:
        return QUIET_START <= hour < QUIET_END
    return hour >= QUIET_START or hour < QUIET_END  # через полночь, например 22–9



def stripe_url(user_id: int) -> str:
    """Ссылка Stripe с id пользователя — в Stripe будет видно, кто из бота оплатил."""
    sep = "&" if "?" in STRIPE_PAYMENT_LINK else "?"
    return f"{STRIPE_PAYMENT_LINK}{sep}client_reference_id=tg{user_id}"


def click_token(user_id: int) -> str:
    return hmac.new(BOT_TOKEN.encode(), f"buy:{user_id}".encode(), hashlib.sha256).hexdigest()[:12]


def payment_url(user_id: int, source: str = "offer") -> str:
    """Через адрес бота (считаем нажатие и перенаправляем в Stripe) или напрямую в Stripe."""
    if PUBLIC_URL:
        return f"{PUBLIC_URL}/buy/{user_id}/{click_token(user_id)}?src={source}"
    return stripe_url(user_id)


def buy_keyboard(user_id: int, source: str = "offer") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=TEXTS["buy_button"], url=payment_url(user_id, source))]]
    )


def user_label(first_name: str | None, username: str | None, user_id: int) -> str:
    name = first_name or "Без имени"
    at = f" @{username}" if username else ""
    return f"{name}{at} (id {user_id})"


async def notify_admin(bot: Bot, text: str) -> None:
    if not ADMIN_CHAT_ID:
        return
    try:
        await bot.send_message(ADMIN_CHAT_ID, text, parse_mode=None)
    except Exception:  # уведомление админу не должно ломать работу бота
        log.exception("Не удалось отправить уведомление администратору")


async def send_offer(bot: Bot, user_id: int) -> None:
    await bot.send_message(user_id, TEXTS["offer"], reply_markup=buy_keyboard(user_id))


# ---------- обработчики ----------
dp = Dispatcher()


@dp.message(CommandStart())
async def on_start(message: Message, command: CommandObject, bot: Bot) -> None:
    user = message.from_user
    source = command.args  # t.me/ВашБот?start=site -> "site"
    is_new = register_user(user.id, user.first_name, user.username, source)

    await message.answer(TEXTS["welcome"].format(name=user.first_name or ""))

    if TRIAL_FILE.is_file():
        await message.answer_document(FSInputFile(TRIAL_FILE), caption=TEXTS["trial_caption"])
    else:
        log.warning("Пробный файл не найден: %s", TRIAL_FILE)
        await message.answer(TEXTS["trial_missing"])

    if is_new:
        src = f", источник: {source}" if source else ""
        await notify_admin(bot, f"🆕 Новый подписчик: {user_label(user.first_name, user.username, user.id)}{src}")


@dp.message(Command("stop"))
async def on_stop(message: Message) -> None:
    stop_user(message.from_user.id)
    await message.answer(TEXTS["stopped"])


@dp.message(Command("help"))
async def on_help(message: Message) -> None:
    await message.answer(TEXTS["help"])


@dp.message(Command("buy"))
async def on_buy(message: Message) -> None:
    await message.answer(TEXTS["offer"], reply_markup=buy_keyboard(message.from_user.id, "buy"))


@dp.message(Command("stats"), F.from_user.id == ADMIN_CHAT_ID)
async def on_stats(message: Message) -> None:
    s = stats()
    conv = f"{s['paid'] / s['offers'] * 100:.0f}%" if s["offers"] else "—"
    await message.answer(
        f"Подписчиков всего: {s['total']}\nАктивных: {s['active']}\nПолучили предложение: {s['offers']}\n"
        f"Получили напоминание: {s['reminders']}\nПолучили «Что помешало?»: {s['followups']}\nОтмечены как купившие: {s['paid']}\n"
        f"Нажали «Купить»: {s['clickers']} чел. ({s['clicks']} нажатий)"
        f"{'' if PUBLIC_URL else ' — счётчик выключен, нет PUBLIC_URL'}\n"
        f"Конверсия (купили / получили предложение): {conv}\n"
        f"{feedback_summary()}"
        f"Предложение через {OFFER_DELAY_MINUTES:g} мин, напоминание через {REMINDER_DELAY_HOURS:g} ч, "
        f"«Что помешало?» ещё через {FOLLOWUP_DELAY_HOURS:g} ч, "
        f"тихие часы {QUIET_START}:00–{QUIET_END}:00",
        parse_mode=None,
    )


@dp.message(Command("reset"), F.from_user.id == ADMIN_CHAT_ID)
async def on_reset(message: Message) -> None:
    """Только для админа: сбросить себя, чтобы заново пройти сценарий как новый клиент."""
    with db() as conn:
        conn.execute("DELETE FROM users WHERE user_id = ?", (message.from_user.id,))
    await message.answer(
        f"Сброшено. Нажмите /start — предложение придёт через {OFFER_DELAY_MINUTES:g} мин.",
        parse_mode=None,
    )


@dp.message(Command("paid"), F.from_user.id == ADMIN_CHAT_ID)
async def on_paid(message: Message, command: CommandObject, bot: Bot) -> None:
    """Только для админа: /paid 123456789 (или tg123456789 из Stripe) — отметить покупку.
    Клиент получит благодарность, и напоминание ему уже не придёт."""
    m = re.fullmatch(r"\s*(?:tg)?(\d+)\s*", command.args or "")
    if not m:
        await message.answer("Напишите так: /paid 123456789 (ID из Stripe, можно с tg)", parse_mode=None)
        return
    uid = int(m.group(1))
    if not mark_paid(uid):
        await message.answer(f"Подписчик с id {uid} не найден.", parse_mode=None)
        return
    try:
        await bot.send_message(uid, TEXTS["paid_thanks"])
        await message.answer(f"✅ id {uid} отмечен как купивший, благодарность отправлена.", parse_mode=None)
    except (TelegramForbiddenError, TelegramBadRequest) as e:
        await message.answer(f"Отмечен как купивший, но сообщение не дошло: {e}", parse_mode=None)


def fmt_time(ts: float | None) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, TIMEZONE).strftime("%d.%m %H:%M")


@dp.message(Command("status"), F.from_user.id == ADMIN_CHAT_ID)
async def on_status(message: Message, command: CommandObject) -> None:
    """Только для админа: /status — ваша запись, /status 123456789 — запись клиента."""
    m = re.fullmatch(r"\s*(?:tg)?(\d+)\s*", command.args or "")
    uid = int(m.group(1)) if m else message.from_user.id
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (uid,)).fetchone()
    if row is None:
        await message.answer(f"id {uid} нет в базе (не нажимал /start или был сброшен).", parse_mode=None)
        return
    with db() as conn:
        clicks = conn.execute("SELECT COUNT(*) FROM buy_clicks WHERE user_id = ?", (uid,)).fetchone()[0]
    if row["offer_sent_at"]:
        reminder_plan = fmt_time(row["offer_sent_at"] + REMINDER_DELAY_HOURS * 3600)
    else:
        reminder_plan = "после предложения"
    await message.answer(
        f"{user_label(row['first_name'], row['username'], uid)}\n"
        f"Старт: {fmt_time(row['started_at'])}\n"
        f"Предложение: запланировано {fmt_time(row['offer_due_at'])}, отправлено {fmt_time(row['offer_sent_at'])}\n"
        f"Напоминание: запланировано {reminder_plan}, отправлено {fmt_time(row['reminder_sent_at'])}\n"
        f"«Что помешало?»: отправлено {fmt_time(row['followup_sent_at'])}\n"
        f"Нажимал «Купить»: {clicks} раз\n"
        f"Купил: {'да' if row['paid'] else 'нет'} · Отписался: {'да' if row['stopped'] else 'нет'}\n"
        f"Тихие часы {QUIET_START}:00–{QUIET_END}:00 (сейчас {'тихо' if is_quiet_time() else 'можно отправлять'})\n"
        f"Время по Германии.",
        parse_mode=None,
    )


REPLY_ID_RE = re.compile(r"\(id (\d+)\)")


# ---------- «Что помешало?» ----------
FEEDBACK_REASONS = {
    "price": "💶 Цена",
    "time": "⏰ Нет времени",
    "level": "🤔 Не уверен(а) в уровне",
    "other": "✍️ Другое",
}


def followup_keyboard(user_id: int) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=label, callback_data=f"why:{key}")] for key, label in FEEDBACK_REASONS.items()]
    rows.append([InlineKeyboardButton(text=TEXTS["buy_button"], url=payment_url(user_id, "followup"))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def feedback_summary() -> str:
    with db() as conn:
        rows = conn.execute("SELECT reason, COUNT(DISTINCT user_id) n FROM feedback GROUP BY reason").fetchall()
    if not rows:
        return ""
    parts = [f"{FEEDBACK_REASONS.get(r['reason'], r['reason'])} — {r['n']}" for r in rows]
    return "Что помешало: " + ", ".join(parts) + "\n"


@dp.callback_query(F.data.startswith("why:"))
async def on_feedback(call: CallbackQuery, bot: Bot) -> None:
    reason = call.data.split(":", 1)[1]
    if reason not in FEEDBACK_REASONS:
        await call.answer()
        return
    user = call.from_user
    with db() as conn:
        conn.execute("INSERT INTO feedback VALUES (?, ?, ?)", (user.id, reason, time.time()))
    await call.answer("Спасибо!")
    await call.message.answer(TEXTS[f"why_{reason}"], reply_markup=buy_keyboard(user.id, f"why_{reason}"))
    await notify_admin(
        bot, f"📝 {user_label(user.first_name, user.username, user.id)} ответил(а) «Что помешало?»: {FEEDBACK_REASONS[reason]}"
    )


# ---------- рассылка (только для админа) ----------
# Шаги: /broadcast → админ присылает сообщение (текст, фото, видео) → предпросмотр
# с кнопками «Отправить с кнопкой Купить» / «Без кнопки» / «Отмена».
BROADCAST: dict = {"awaiting": False, "message_id": None}


def broadcast_recipients() -> list[int]:
    with db() as conn:
        rows = conn.execute(
            "SELECT user_id FROM users WHERE stopped = 0 AND paid = 0 AND user_id != ?", (ADMIN_CHAT_ID,)
        ).fetchall()
    return [r["user_id"] for r in rows]


@dp.message(Command("broadcast"), F.from_user.id == ADMIN_CHAT_ID)
async def on_broadcast(message: Message) -> None:
    BROADCAST.update(awaiting=True, message_id=None)
    await message.answer(
        f"Рассылку получат {len(broadcast_recipients())} чел. (кто не отписался и не отмечен как купивший).\n\n"
        "Пришлите следующим сообщением то, что нужно разослать: текст, фото или видео с подписью.\n"
        "Передумали — /cancel",
        parse_mode=None,
    )


@dp.message(Command("cancel"), F.from_user.id == ADMIN_CHAT_ID)
async def on_cancel(message: Message) -> None:
    BROADCAST.update(awaiting=False, message_id=None)
    await message.answer("Рассылка отменена.", parse_mode=None)


@dp.message(F.from_user.id == ADMIN_CHAT_ID, lambda m: BROADCAST["awaiting"])
async def on_broadcast_content(message: Message, bot: Bot) -> None:
    BROADCAST.update(awaiting=False, message_id=message.message_id)
    n = len(broadcast_recipients())
    await message.answer("👇 Так увидят сообщение (с кнопкой «Купить», если её выбрать):", parse_mode=None)
    await bot.copy_message(message.chat.id, message.chat.id, message.message_id, reply_markup=buy_keyboard(message.from_user.id, "broadcast"))
    await message.answer(
        f"Отправить {n} чел.?",
        parse_mode=None,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Отправить с кнопкой «Купить»", callback_data="bc:button")],
            [InlineKeyboardButton(text="✅ Отправить без кнопки", callback_data="bc:plain")],
            [InlineKeyboardButton(text="✖️ Отмена", callback_data="bc:cancel")],
        ]),
    )


@dp.callback_query(F.data.startswith("bc:"), F.from_user.id == ADMIN_CHAT_ID)
async def on_broadcast_confirm(call: CallbackQuery, bot: Bot) -> None:
    action = call.data.split(":", 1)[1]
    msg_id = BROADCAST["message_id"]
    BROADCAST.update(awaiting=False, message_id=None)
    await call.message.edit_reply_markup(reply_markup=None)
    if action == "cancel" or msg_id is None:
        await call.answer("Отменено")
        await call.message.answer("Рассылка отменена.", parse_mode=None)
        return
    await call.answer("Отправляю…")
    sent = blocked = failed = 0
    for uid in broadcast_recipients():
        try:
            markup = buy_keyboard(uid, "broadcast") if action == "button" else None
            await bot.copy_message(uid, ADMIN_CHAT_ID, msg_id, reply_markup=markup)
            sent += 1
        except TelegramForbiddenError:  # заблокировал бота
            stop_user(uid)
            blocked += 1
        except Exception:
            log.exception("Ошибка рассылки %s", uid)
            failed += 1
        await asyncio.sleep(0.05)
    await call.message.answer(
        f"Рассылка готова ✅\nДоставлено: {sent}\nЗаблокировали бота: {blocked}\nОшибки: {failed}",
        parse_mode=None,
    )


@dp.message(F.from_user.id == ADMIN_CHAT_ID, F.reply_to_message)
async def on_admin_reply(message: Message, bot: Bot) -> None:
    """Админ отвечает (Reply) на пересланный вопрос — ответ уходит клиенту."""
    m = REPLY_ID_RE.search(message.reply_to_message.text or "")
    if not m:
        await message.answer("Не нашла id клиента в сообщении, на которое вы ответили.", parse_mode=None)
        return
    try:
        await bot.copy_message(int(m.group(1)), message.chat.id, message.message_id)
        await message.answer("✅ Отправлено", parse_mode=None)
    except (TelegramForbiddenError, TelegramBadRequest) as e:
        await message.answer(f"Не удалось отправить: {e}", parse_mode=None)


@dp.message()
async def on_any_message(message: Message, bot: Bot) -> None:
    """Вопрос клиента пересылается администратору."""
    user = message.from_user
    if ADMIN_CHAT_ID and user.id != ADMIN_CHAT_ID:
        body = message.text or message.caption or "[вложение без текста]"
        await notify_admin(
            bot,
            f"💬 Вопрос от {user_label(user.first_name, user.username, user.id)}:\n\n{body}\n\n"
            "Чтобы ответить — нажмите «Ответить» (Reply) на это сообщение.",
        )
    await message.answer(TEXTS["question_received"])


# ---------- отложенная отправка предложения ----------
async def offer_scheduler(bot: Bot) -> None:
    while True:
        if is_quiet_time():
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
            continue
        for row in due_offers():
            uid = row["user_id"]
            try:
                await send_offer(bot, uid)
                mark_offer_sent(uid)
            except TelegramForbiddenError:  # пользователь заблокировал бота
                stop_user(uid)
            except Exception:
                log.exception("Ошибка при отправке предложения %s", uid)
            await asyncio.sleep(0.05)  # бережём лимиты Telegram
        for row in due_followups():
            uid = row["user_id"]
            try:
                await bot.send_message(uid, TEXTS["followup"], reply_markup=followup_keyboard(uid))
                mark_followup_sent(uid)
            except TelegramForbiddenError:
                stop_user(uid)
            except Exception:
                log.exception("Ошибка при отправке «Что помешало?» %s", uid)
            await asyncio.sleep(0.05)
        for row in due_reminders():
            uid = row["user_id"]
            try:
                await bot.send_message(uid, TEXTS["reminder"], reply_markup=buy_keyboard(uid, "reminder"))
                mark_reminder_sent(uid)
            except TelegramForbiddenError:
                stop_user(uid)
            except Exception:
                log.exception("Ошибка при отправке напоминания %s", uid)
            await asyncio.sleep(0.05)
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)


# ---------- веб-адрес для кнопки «Купить» ----------
async def handle_buy(request: web.Request) -> web.Response:
    try:
        uid = int(request.match_info["uid"])
    except ValueError:
        raise web.HTTPNotFound()
    if not hmac.compare_digest(request.match_info["token"], click_token(uid)):
        raise web.HTTPNotFound()
    source = request.query.get("src", "")[:20]
    try:
        first = record_click(uid, source)
        if first:
            with db() as conn:
                row = conn.execute("SELECT first_name, username FROM users WHERE user_id = ?", (uid,)).fetchone()
            name = user_label(row["first_name"], row["username"], uid) if row else f"id {uid}"
            await notify_admin(request.app["bot"], f"🛒 {name} нажал(а) «Купить» ({source or 'кнопка'})")
    except Exception:  # счётчик не должен мешать оплате
        log.exception("Не удалось записать нажатие %s", uid)
    raise web.HTTPFound(stripe_url(uid))


async def handle_health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


async def start_web(bot: Bot) -> None:
    app = web.Application()
    app["bot"] = bot
    app.router.add_get("/", handle_health)
    app.router.add_get("/buy/{uid}/{token}", handle_buy)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("Веб-адрес для кнопки «Купить»: %s (порт %s)", PUBLIC_URL or "не задан, ссылка ведёт прямо в Stripe", PORT)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    missing = [n for n, v in (("BOT_TOKEN", BOT_TOKEN), ("STRIPE_PAYMENT_LINK", STRIPE_PAYMENT_LINK)) if not v]
    if missing:
        raise SystemExit(f"Не заданы переменные окружения: {', '.join(missing)}")

    init_db()
    log.info(
        "База: %s, подписчиков: %s. Предложение через %g мин, напоминание через %g ч, тихие часы %s–%s",
        DB_PATH, stats()["total"], OFFER_DELAY_MINUTES, REMINDER_DELAY_HOURS, QUIET_START, QUIET_END,
    )
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    asyncio.create_task(offer_scheduler(bot))
    await start_web(bot)
    log.info("Бот запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
