"""Спільне: налаштування з .env, база, API сайту, нижні кнопки, пошук адрес, надсилання повідомлень."""
import asyncio
import logging
import os
import re
import time
import warnings
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, ReplyKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import ChatMigrated, Forbidden, RetryAfter, TelegramError
from telegram.ext import ContextTypes
from telegram.warnings import PTBUserWarning

from db import DB
from schedule import TZ
from toe_api import ToeApi

warnings.filterwarnings("ignore", category=PTBUserWarning)
logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)


log = logging.getLogger("toe-bot")


# ---------- налаштування з .env ----------
def load_env(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()


BOT_TOKEN = os.environ.get("BOT_TOKEN", "")


CHECK_INTERVAL_MIN = max(5, int(os.environ.get("CHECK_INTERVAL_MIN", "10")))


REMIND_BEFORE_MIN = int(os.environ.get("REMIND_BEFORE_MIN", "30"))


# Запас на паузи між запусками на GitHub: нагадування може прийти трохи раніше, але не пізно
REMIND_SLACK_MIN = int(os.environ.get("REMIND_SLACK_MIN", "0"))


DB_PATH = os.environ.get("DB_PATH", "bot.db")


# Нічний режим: у ці години фонові сповіщення приходять беззвучно
NIGHT_FROM, NIGHT_TO = 22, 7


db = DB(DB_PATH)


api = ToeApi()


BTN_SCHEDULE = "📅 Графік"


BTN_ADDRESS = "🏠 Адреси"


BTN_MUTE = "🔕 Вимкнути"


BTN_UNMUTE = "🔔 Увімкнути"


BTN_BROADCAST = "📢 Оголошення"  # лише у власника бота


BTN_SETTINGS = "⚙️"


SETTINGS_TEXTS = [BTN_SETTINGS, "⚙"]  # деякі клієнти надсилають шестерню без варіатора


# написи кнопок із попередньої версії (у старих чатах вони ще можуть бути)
OLD_ADDRESS, OLD_MUTE, OLD_UNMUTE = "🏠 Змінити адресу", "🔕 Вимкнути сповіщення", "🔔 Увімкнути сповіщення"


CITY, STREET, HOUSE = range(3)


MAX_BUTTONS = 24


def main_kb(active: bool = True, admin: bool = False) -> ReplyKeyboardMarkup:
    rows = [[BTN_SCHEDULE, BTN_ADDRESS, BTN_MUTE if active else BTN_UNMUTE, BTN_SETTINGS]]
    if admin:
        rows.append([BTN_BROADCAST])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def kb_for(chat_id: int, active: bool | None = None) -> ReplyKeyboardMarkup | None:
    """Нижні кнопки для конкретної людини (у власника — ще й «📢 Оголошення»). У групах — без кнопок."""
    if chat_id < 0:
        return None
    return main_kb(db.is_active(chat_id) if active is None else active, db.is_admin(chat_id))


# ---------- нормалізація тексту для пошуку ----------
_LAT2CYR = str.maketrans("abcehikmoptxy", "авсенікмортху")


_STREET_WORDS = {"вул", "вул.", "вулиця", "пров", "пров.", "провулок", "просп", "просп.",
                 "проспект", "бул", "бул.", "бульв", "бульв.", "бульвар", "пл", "пл.", "площа", "м", "м.",
                 "с", "с.", "смт", "смт."}


def norm(s: str) -> str:
    s = str(s).lower().translate(_LAT2CYR)
    s = re.sub(r"[’'`ʼ‘]", "'", s)
    return re.sub(r"\s+", " ", s).strip()


def tokens(s: str) -> list:
    return [t for t in norm(s).replace(",", " ").split() if t not in _STREET_WORDS]


def norm_house(s: str) -> str:
    s = norm(s)
    s = re.sub(r"^(буд\.?|будинок|б\.)\s*", "", s)
    return re.sub(r"[\s\-]", "", s)


def keyboard(items: list, prefix: str, per_row: int) -> InlineKeyboardMarkup:
    rows, row = [], []
    for i, label in items:
        row.append(InlineKeyboardButton(label[:60], callback_data=f"{prefix}:{i}"))
        if len(row) == per_row:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def otg_name(city: dict) -> str:
    otg = city.get("otg")
    if isinstance(otg, dict) and otg.get("name"):
        return f" ({otg['name']})"
    return ""


# ---------- надсилання ----------
# Telegram дозволяє ботам ~30 повідомлень за секунду — розсилаємо трохи повільніше
_SEND_GAP = 0.04


_last_send = 0.0


async def _throttle() -> None:
    """Не більше ~25 повідомлень на секунду (ліміт Telegram). Кожен виклик бронює власний «слот»."""
    global _last_send
    slot = max(time.monotonic(), _last_send + _SEND_GAP)
    _last_send = slot
    wait = slot - time.monotonic()
    if wait > 0:
        await asyncio.sleep(wait)


def is_night(now: datetime | None = None, wake: int = NIGHT_TO) -> bool:
    h = (now or datetime.now(TZ)).hour
    return h >= NIGHT_FROM or h < wake


def quiet_for(chat_id: int) -> bool:
    """Чи слати фонове сповіщення цій людині беззвучно (з 22:00 до обраної години пробудження)."""
    wake = db.settings(chat_id)["wake"]
    return wake > 0 and is_night(wake=wake)


async def _send(ctx, chat_id: int, text: str, photos: list, reply_markup, silent: bool = False) -> list:
    ids = []
    q = {"disable_notification": True} if silent else {}
    await _throttle()
    if len(photos) == 1 and len(text) <= 1024:
        m = await ctx.bot.send_photo(chat_id, photos[0], caption=text, parse_mode=ParseMode.HTML,
                                     reply_markup=reply_markup, **q)
        return [m.photo[-1].file_id] if getattr(m, "photo", None) else []
    if len(photos) == 1:
        m = await ctx.bot.send_photo(chat_id, photos[0], **q)
        ids = [m.photo[-1].file_id] if getattr(m, "photo", None) else []
        await _throttle()
    elif photos:
        ms = await ctx.bot.send_media_group(chat_id, [InputMediaPhoto(p) for p in photos[:10]], **q)
        ids = [m.photo[-1].file_id for m in (ms or []) if getattr(m, "photo", None)]
        await _throttle()
    await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, reply_markup=reply_markup, **q)
    return ids


async def safe_send(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str,
                    photos: list | None = None, reply_markup=None, silent: bool = False) -> list:
    """Текст + 0, 1 або кілька картинок (кілька — одним альбомом). silent — без звуку.

    Картинка — це байти PNG або file_id уже надісланої картинки. Повертає file_id надісланих
    картинок, щоб наступним користувачам не завантажувати ту саму картинку знову.
    """
    photos = photos or []
    for _ in range(3):
        try:
            return await _send(ctx, chat_id, text, photos, reply_markup, silent)
        except RetryAfter as e:
            ra = e.retry_after
            delay = ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)
            log.info("Ліміт Telegram — чекаю %.0f с", delay)
            await asyncio.sleep(delay + 1)
        except Forbidden:
            log.info("Користувач %s заблокував бота — вимикаю", chat_id)
            db.set_active(chat_id, False)
            return []
        except ChatMigrated as e:  # група стала супергрупою — новий id
            db.migrate_chat(chat_id, e.new_chat_id)
            chat_id = e.new_chat_id
        except TelegramError as e:
            log.warning("Не вдалося надіслати %s: %s", chat_id, e)
            return []
    return []


async def alert_admin(bot, text: str, key: str = "", every_min: int = 0) -> None:
    """Повідомлення лише власнику бота. key + every_min — не частіше ніж раз на every_min хвилин."""
    admin = db.meta_get("admin")
    if not admin:
        return
    if key and every_min:
        last = db.meta_get(f"alert_{key}")
        now_ts = time.time()
        if last and now_ts - float(last) < every_min * 60:
            return
        db.meta_set(f"alert_{key}", str(now_ts))
    try:
        await bot.send_message(int(admin), text, parse_mode=ParseMode.HTML)
    except Exception as e:  # сповіщення власнику не повинно ламати бота
        log.warning("alert_admin: %s", e)
