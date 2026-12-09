"""Telegram-бот German Genie: приветствие + бесплатный пробный файл,
через час — предложение купить курс (оплата по ссылке Stripe),
через сутки — напоминание тем, кто не купил.

Тексты сообщений лежат в texts.toml — их можно менять без правки кода.
Настройки задаются переменными окружения (см. .env.example).
"""

import asyncio
import logging
import os
import re
import sqlite3
import time
import tomllib
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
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
# Тихие часы: с QUIET_START до QUIET_END бот не присылает предложения и напоминания
# (они уйдут утром). Одинаковые значения — тихие часы выключены.
QUIET_START = int(os.getenv("QUIET_START", "22"))
QUIET_END = int(os.getenv("QUIET_END", "9"))
TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Europe/Berlin"))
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
        if "paid" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN paid INTEGER DEFAULT 0")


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
            "paid": q("SELECT COUNT(*) FROM users WHERE paid = 1"),
        }


# ---------- вспомогательное ----------
def is_quiet_time(now: datetime | None = None) -> bool:
    if QUIET_START == QUIET_END:
        return False
    hour = (now or datetime.now(TIMEZONE)).hour
    if QUIET_START < QUIET_END:
        return QUIET_START <= hour < QUIET_END
    return hour >= QUIET_START or hour < QUIET_END  # через полночь, например 22–9



def payment_url(user_id: int) -> str:
    """Ссылка Stripe с id пользователя — в Stripe будет видно, кто из бота оплатил."""
    sep = "&" if "?" in STRIPE_PAYMENT_LINK else "?"
    return f"{STRIPE_PAYMENT_LINK}{sep}client_reference_id=tg{user_id}"


def buy_keyboard(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=TEXTS["buy_button"], url=payment_url(user_id))]]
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
    await message.answer(TEXTS["offer"], reply_markup=buy_keyboard(message.from_user.id))


@dp.message(Command("stats"), F.from_user.id == ADMIN_CHAT_ID)
async def on_stats(message: Message) -> None:
    s = stats()
    conv = f"{s['paid'] / s['offers'] * 100:.0f}%" if s["offers"] else "—"
    await message.answer(
        f"Подписчиков всего: {s['total']}\nАктивных: {s['active']}\nПолучили предложение: {s['offers']}\n"
        f"Получили напоминание: {s['reminders']}\nОтмечены как купившие: {s['paid']}\n"
        f"Конверсия (купили / получили предложение): {conv}\n"
        f"Предложение через {OFFER_DELAY_MINUTES:g} мин, напоминание через {REMINDER_DELAY_HOURS:g} ч, "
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
    if row["offer_sent_at"]:
        reminder_plan = fmt_time(row["offer_sent_at"] + REMINDER_DELAY_HOURS * 3600)
    else:
        reminder_plan = "после предложения"
    await message.answer(
        f"{user_label(row['first_name'], row['username'], uid)}\n"
        f"Старт: {fmt_time(row['started_at'])}\n"
        f"Предложение: запланировано {fmt_time(row['offer_due_at'])}, отправлено {fmt_time(row['offer_sent_at'])}\n"
        f"Напоминание: запланировано {reminder_plan}, отправлено {fmt_time(row['reminder_sent_at'])}\n"
        f"Купил: {'да' if row['paid'] else 'нет'} · Отписался: {'да' if row['stopped'] else 'нет'}\n"
        f"Тихие часы {QUIET_START}:00–{QUIET_END}:00 (сейчас {'тихо' if is_quiet_time() else 'можно отправлять'})\n"
        f"Время по Германии.",
        parse_mode=None,
    )


REPLY_ID_RE = re.compile(r"\(id (\d+)\)")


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
        for row in due_reminders():
            uid = row["user_id"]
            try:
                await bot.send_message(uid, TEXTS["reminder"], reply_markup=buy_keyboard(uid))
                mark_reminder_sent(uid)
            except TelegramForbiddenError:
                stop_user(uid)
            except Exception:
                log.exception("Ошибка при отправке напоминания %s", uid)
            await asyncio.sleep(0.05)
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)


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
    log.info("Бот запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
