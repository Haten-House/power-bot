"""Telegram-бот: сповіщення про відключення світла за графіком Тернопільобленерго.

Запуск:  python bot.py   (токен бота — у файлі .env, див. README)
"""
import asyncio
import html
import logging
import os
import re
import time
import warnings
from collections import defaultdict
from datetime import datetime, timedelta
from urllib.parse import quote

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, ReplyKeyboardMarkup,
                      Update)
from telegram.constants import ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          ConversationHandler, MessageHandler, filters)
from telegram.warnings import PTBUserWarning

from db import DB, MAX_ADDRESSES
from schedule import (MAYBE, OFF, TZ, day_title, fmt_dur, fmt_range, intervals, minutes_between,
                      render_days, schedule_text, times_hash)
from toe_api import ToeApi, ToeApiError, not_in_schedule, resolve_group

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
# написи кнопок із попередньої версії (у старих чатах вони ще можуть бути)
OLD_ADDRESS, OLD_MUTE, OLD_UNMUTE = "🏠 Змінити адресу", "🔕 Вимкнути сповіщення", "🔔 Увімкнути сповіщення"

CITY, STREET, HOUSE = range(3)
MAX_BUTTONS = 24


def main_kb(active: bool = True) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[BTN_SCHEDULE, BTN_ADDRESS, BTN_MUTE if active else BTN_UNMUTE]],
        resize_keyboard=True,
    )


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
    global _last_send
    wait = _last_send + _SEND_GAP - time.monotonic()
    if wait > 0:
        await asyncio.sleep(wait)
    _last_send = time.monotonic()


def is_night(now: datetime | None = None) -> bool:
    h = (now or datetime.now(TZ)).hour
    return h >= NIGHT_FROM or h < NIGHT_TO


def quiet_for(chat_id: int) -> bool:
    """Чи слати фонове сповіщення цій людині беззвучно (ніч + увімкнений нічний режим)."""
    return is_night() and db.night_mode(chat_id)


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
        except TelegramError as e:
            log.warning("Не вдалося надіслати %s: %s", chat_id, e)
            return []
    return []


async def send_schedule(ctx: ContextTypes.DEFAULT_TYPE, sub, header: str = "",
                        photos: list | None = None, silent: bool = False) -> list:
    """Графік для адреси. photos — уже готові картинки (щоб не малювати їх для кожного заново)."""
    key = db.key_of(sub)
    days = db.get_days(key)
    now = datetime.now(TZ)
    text = (header + "\n\n" if header else "") + schedule_text(days, sub["address"], sub["grp"], now)
    if photos is None:
        photos = await asyncio.to_thread(render_days, days, sub["grp"], now, db.get_created(key))
    return await safe_send(ctx, sub["chat_id"], text, photos, main_kb(db.is_active(sub["chat_id"])), silent)


def short_label(sub) -> str:
    """Коротка назва адреси для кнопки: 'Тернопіль, Степана Бандери 84'."""
    city, _, rest = sub["address"].partition(", ")
    street = rest.rsplit(", буд.", 1)[0]
    street = re.sub(r"^(вул|просп|пров|бул|бульв|пл|наб)\.\s*", "", street)
    return f"{city}, {street} {sub['building']}"[:48]


async def refresh_addr(city_id: int, street_id: int, building: str, grp: str) -> list:
    """Тягне графік із сайту, зберігає. Повертає [(day, 'new'|'changed')] — що змінилося."""
    key = db.group_key(grp)
    fresh = await api.schedule(city_id, street_id, building, grp)
    first = not db.has_addr(key)
    old = db.get_hashes(key)
    today = str(datetime.now(TZ).date())
    changes = []
    for day, v in sorted(fresh.items()):
        if day < today:
            continue
        h = times_hash(v["times"])
        db.put_day(key, day, h, v["times"], v.get("created", ""))
        if old.get(day) != h:
            if not first:
                changes.append((day, "new" if day not in old else "changed"))
    db.mark_addr(key)
    return changes


# ---------- реєстрація адреси ----------
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id
    source = re.sub(r"[^A-Za-z0-9_-]", "", ctx.args[0]) if getattr(ctx, "args", None) else ""
    if db.register(chat_id, str(datetime.now(TZ).date()), source):
        await update_live_counter(ctx.bot)
    if db.subs(chat_id):
        await update.message.reply_text(
            "👋 Ваші адреси збережено. Графік — кнопка «📅 Графік», "
            "додати або видалити адресу — «🏠 Адреси».",
            reply_markup=main_kb(db.is_active(chat_id)),
        )
        return ConversationHandler.END
    await update.message.reply_text(
        "👋 Я повідомлятиму за "
        f"{REMIND_BEFORE_MIN} хв до вимкнення і до увімкнення світла за графіком "
        "Тернопільобленерго, а також про будь-які зміни в графіку. "
        f"Можна додати до {MAX_ADDRESSES} адрес.\n\n"
        "🏙 Напишіть назву вашого населеного пункту (напр. <b>Тернопіль</b>):",
        parse_mode=ParseMode.HTML,
    )
    return CITY


async def got_city(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.message.text.strip()
    try:
        found = await api.search_cities(q)
        if not found and q[:1].islower():
            found = await api.search_cities(q[:1].upper() + q[1:])
    except ToeApiError as e:
        log.warning("search_cities: %s", e)
        await update.message.reply_text("⚠️ Сайт обленерго не відповідає. Спробуйте ще раз за хвилину.")
        return CITY
    nq = norm(q)
    found.sort(key=lambda c: (norm(c.get("name", "")) != nq,
                              not norm(c.get("name", "")).startswith(nq), c.get("name", "")))
    if not found:
        await update.message.reply_text("Нічого не знайдено 🤔 Перевірте назву й напишіть ще раз:")
        return CITY
    found = found[:MAX_BUTTONS]
    ctx.user_data["cities"] = found
    await update.message.reply_text(
        "Оберіть населений пункт:",
        reply_markup=keyboard([(i, c.get("name", "?") + otg_name(c)) for i, c in enumerate(found)],
                              "city", 1),
    )
    return CITY


async def picked_city(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    city = ctx.user_data.get("cities", [])[int(q.data.split(":")[1])]
    try:
        streets = await api.streets(city["id"])
    except (ToeApiError, KeyError) as e:
        log.warning("streets: %s", e)
        await q.edit_message_text("⚠️ Сайт обленерго не відповідає. Напишіть назву населеного пункту ще раз:")
        return CITY
    if not streets:
        await q.edit_message_text("Для цього населеного пункту в базі обленерго немає вулиць. "
                                  "Напишіть іншу назву:")
        return CITY
    ctx.user_data.update(city=city, streets=streets)
    await q.edit_message_text(f"🏙 {city.get('name')}{otg_name(city)}\n\n"
                              "🛣 Напишіть назву вулиці (можна частину, напр. <b>Шевч</b>):",
                              parse_mode=ParseMode.HTML)
    return STREET


async def got_street(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    toks = tokens(update.message.text)
    streets = ctx.user_data.get("streets", [])
    found = [s for s in streets if all(t in norm(s.get("name", "")) for t in toks)]
    if not found:
        await update.message.reply_text("Такої вулиці не знайдено. Спробуйте коротше або інакше:")
        return STREET
    j = " ".join(toks)
    found.sort(key=lambda s: (not norm(s.get("name", "")).startswith(j), s.get("name", "")))
    if len(found) > MAX_BUTTONS:
        await update.message.reply_text(f"Знайдено {len(found)} вулиць — уточніть назву:")
        return STREET
    ctx.user_data["found_streets"] = found
    await update.message.reply_text(
        "Оберіть вулицю:",
        reply_markup=keyboard([(i, s.get("name", "?")) for i, s in enumerate(found)], "street", 1),
    )
    return STREET


async def picked_street(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    street = ctx.user_data.get("found_streets", [])[int(q.data.split(":")[1])]
    city = ctx.user_data["city"]
    try:
        houses = await api.buildings(city["id"], street["id"])
    except ToeApiError as e:
        log.warning("buildings: %s", e)
        await q.edit_message_text("⚠️ Сайт обленерго не відповідає. Напишіть назву вулиці ще раз:")
        return STREET
    if not houses:
        await q.edit_message_text("Для цієї вулиці немає будинків у базі обленерго. "
                                  "Напишіть іншу вулицю:")
        return STREET
    ctx.user_data.update(street=street, houses=houses)
    await q.edit_message_text(f"🛣 {street.get('name')}\n\n🏠 Напишіть номер будинку (напр. <b>12</b> або <b>2а</b>):",
                              parse_mode=ParseMode.HTML)
    return HOUSE


async def got_house(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    typed = norm_house(update.message.text)
    houses = ctx.user_data.get("houses", [])
    exact = [h for h in houses if norm_house(h.get("buildingName", "")) == typed]
    if len(exact) == 1:
        return await finish(update, ctx, exact[0])
    found = exact or [h for h in houses if norm_house(h.get("buildingName", "")).startswith(typed)]
    if not found:
        await update.message.reply_text("Такого будинку немає в базі обленерго для цієї вулиці. "
                                        "Перевірте номер і напишіть ще раз:")
        return HOUSE
    found = found[:MAX_BUTTONS * 2]
    ctx.user_data["found_houses"] = found
    await update.message.reply_text(
        "Оберіть будинок:",
        reply_markup=keyboard([(i, h.get("buildingName", "?")) for i, h in enumerate(found)], "house", 4),
    )
    return HOUSE


async def picked_house(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    house = ctx.user_data.get("found_houses", [])[int(q.data.split(":")[1])]
    await q.edit_message_text(f"🏠 буд. {house.get('buildingName')}")
    return await finish(update, ctx, house)


async def finish(update: Update, ctx: ContextTypes.DEFAULT_TYPE, house: dict) -> int:
    chat_id = update.effective_chat.id
    city, street = ctx.user_data["city"], ctx.user_data["street"]
    building = str(house.get("buildingName", "")).strip()
    if not_in_schedule(house.get("chergGpv")):
        await ctx.bot.send_message(chat_id, "ℹ️ За даними обленерго цей будинок не входить у графік "
                                            "погодинних відключень. Напишіть інший номер будинку "
                                            "або /cancel.")
        return HOUSE
    groups = await api.building_groups(city["id"], street["id"], building)
    grp = resolve_group(house, groups)
    address = f"{city.get('name')}, {street.get('name')}, буд. {building}"
    sub_id, why = db.add_sub(chat_id, city["id"], street["id"], building, grp, address)
    ctx.user_data.clear()
    active = db.is_active(chat_id)
    if why == "limit":
        await ctx.bot.send_message(chat_id, f"⚠️ Можна зберегти не більше {MAX_ADDRESSES} адрес. "
                                            "Видаліть зайву в «🏠 Адреси».", reply_markup=main_kb(active))
        return ConversationHandler.END
    if why == "dup":
        await ctx.bot.send_message(chat_id, "ℹ️ Ця адреса вже є у вашому списку.", reply_markup=main_kb(active))
    else:
        await ctx.bot.send_message(
            chat_id,
            f"✅ Адресу додано:\n📍 {html.escape(address)}\n⚡ Черга <b>{html.escape(grp)}</b>\n\n"
            f"Нагадаю за {REMIND_BEFORE_MIN} хв до вимкнення та увімкнення і повідомлю, "
            "якщо графік зміниться.",
            parse_mode=ParseMode.HTML, reply_markup=main_kb(active),
        )
    sub = db.sub(chat_id, sub_id)
    try:
        await refresh_addr(sub["city_id"], sub["street_id"], sub["building"], sub["grp"])
    except ToeApiError as e:
        log.warning("first schedule fetch: %s", e)
    await send_schedule(ctx, sub)
    return ConversationHandler.END


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data.clear()
    await update.message.reply_text("Скасовано.", reply_markup=main_kb(db.is_active(update.effective_chat.id)))
    return ConversationHandler.END


async def cancel_to_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Натиснули кнопку меню посеред введення адреси — виходимо з діалогу й виконуємо її."""
    ctx.user_data.clear()
    t = update.message.text
    if t == BTN_SCHEDULE:
        await show_schedule(update, ctx)
    elif t in (BTN_ADDRESS, OLD_ADDRESS):
        await show_addresses(update, ctx)
    elif t in (BTN_MUTE, OLD_MUTE):
        await mute(update, ctx)
    else:
        await unmute(update, ctx)
    return ConversationHandler.END


# ---------- кнопки меню ----------
async def show_one(ctx: ContextTypes.DEFAULT_TYPE, sub) -> None:
    try:
        await refresh_addr(sub["city_id"], sub["street_id"], sub["building"], sub["grp"])
    except ToeApiError as e:
        log.warning("manual refresh: %s", e)
    await send_schedule(ctx, sub)


async def show_schedule(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    subs = db.subs(update.effective_chat.id)
    if not subs:
        await update.message.reply_text("Спершу додайте адресу: /start")
        return
    if len(subs) == 1:
        await show_one(ctx, subs[0])
        return
    rows = [[InlineKeyboardButton(f"📍 {short_label(s)}", callback_data=f"show:{s['id']}")] for s in subs]
    rows.append([InlineKeyboardButton("📋 Усі адреси", callback_data="show:all")])
    await update.message.reply_text("Графік для якої адреси?", reply_markup=InlineKeyboardMarkup(rows))


SHARE_TEXT = ("⚡ Графік відключень світла Тернопільщини: картинка графіка, скільки лишилося до вимкнення, "
              "нагадування за 30 хв і сповіщення про зміни. Безкоштовно 👇")


def share_button(bot_username: str) -> InlineKeyboardButton:
    link = f"https://t.me/{bot_username}?start=share"
    return InlineKeyboardButton("📤 Поділитися ботом",
                                url=f"https://t.me/share/url?url={quote(link)}&text={quote(SHARE_TEXT)}")


def addresses_view(chat_id: int, bot_username: str = "") -> tuple[str, InlineKeyboardMarkup]:
    subs = db.subs(chat_id)
    if subs:
        text = "🏠 <b>Ваші адреси</b>\nНатисніть на адресу, щоб побачити графік, або 🗑, щоб видалити."
    else:
        text = "🏠 У вас ще немає адрес."
    rows = [[InlineKeyboardButton(f"📍 {short_label(s)}", callback_data=f"show:{s['id']}"),
             InlineKeyboardButton("🗑", callback_data=f"del:{s['id']}")] for s in subs]
    if len(subs) < MAX_ADDRESSES:
        rows.append([InlineKeyboardButton("➕ Додати адресу", callback_data="add")])
    night = db.night_mode(chat_id)
    rows.append([InlineKeyboardButton(
        f"🌙 Нічний режим: {'увімкнено' if night else 'вимкнено'}", callback_data="night")])
    if bot_username:
        rows.append([share_button(bot_username)])
    return text, InlineKeyboardMarkup(rows)


async def show_addresses(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    text, kb = addresses_view(update.effective_chat.id, ctx.bot.username)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Inline-кнопки: show:<id>|all, del:<id>, delok:<id>, delno, night."""
    q = update.callback_query
    chat_id = update.effective_chat.id
    action, _, arg = q.data.partition(":")
    if action == "night":
        on = not db.night_mode(chat_id)
        db.set_night_mode(chat_id, on)
        await q.answer(NIGHT_ON_TEXT if on else NIGHT_OFF_TEXT, show_alert=True)
        text, kb = addresses_view(chat_id, ctx.bot.username)
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    if action == "show":
        subs = db.subs(chat_id) if arg == "all" else [s for s in [db.sub(chat_id, int(arg))] if s]
        if not subs:
            await q.answer("Цієї адреси вже немає", show_alert=True)
            return
        await q.answer("Завантажую графік…")
        for sub in subs:
            await show_one(ctx, sub)
        return
    if action == "del":
        sub = db.sub(chat_id, int(arg))
        await q.answer()
        if not sub:
            return
        await q.edit_message_text(
            f"Видалити адресу?\n📍 {html.escape(sub['address'])}", parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Так, видалити", callback_data=f"delok:{arg}"),
                                                InlineKeyboardButton("↩️ Ні", callback_data="delno")]]),
        )
        return
    if action == "delok":
        db.delete_sub(chat_id, int(arg))
        await q.answer("Адресу видалено")
    else:
        await q.answer()
    text, kb = addresses_view(chat_id, ctx.bot.username)
    await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


NIGHT_ON_TEXT = (f"🌙 Нічний режим увімкнено: з {NIGHT_FROM}:00 до {NIGHT_TO:02d}:00 сповіщення "
                 "приходитимуть беззвучно.")
NIGHT_OFF_TEXT = "🔔 Нічний режим вимкнено: сповіщення приходитимуть зі звуком і вночі."


async def night_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    on = not db.night_mode(chat_id)
    db.set_night_mode(chat_id, on)
    await update.message.reply_text(NIGHT_ON_TEXT if on else NIGHT_OFF_TEXT,
                                    reply_markup=main_kb(db.is_active(chat_id)))


async def mute(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    db.set_active(update.effective_chat.id, False)
    await update.message.reply_text("🔕 Сповіщення вимкнено. Графік можна дивитися як і раніше.",
                                    reply_markup=main_kb(False))


async def unmute(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    db.set_active(update.effective_chat.id, True)
    await update.message.reply_text("🔔 Сповіщення увімкнено.", reply_markup=main_kb(True))


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "/start — почати\n/grafik — графік\n/address — мої адреси\n/share — поділитися ботом\n"
        "/night — нічний режим (беззвучно з 22:00 до 07:00)\n"
        "/stop — вимкнути сповіщення\n/resume — увімкнути знову\n/cancel — скасувати введення адреси"
    )


async def share_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Розкажіть про бота друзям, сусідам чи в чаті будинку — натисніть кнопку й оберіть, кому надіслати 👇",
        reply_markup=InlineKeyboardMarkup([[share_button(ctx.bot.username)]]),
    )


async def update_live_counter(bot) -> None:
    """Закріплене повідомлення з кількістю користувачів — лише в чаті власника бота."""
    admin = db.meta_get("admin")
    if not admin:
        return
    now = datetime.now(TZ)
    st = db.stats(str(now.date()), str(now.date() - timedelta(days=7)))
    text = (f"📊 Користувачів: <b>{st['users']}</b> · з адресою: <b>{st['with_addr']}</b> · "
            f"нових сьогодні: <b>+{st['today']}</b>\n"
            f"<i>Оновлюється автоматично · станом на {now.strftime('%d.%m %H:%M')} · докладніше: /stats</i>")
    key = text.split("\n")[0]
    if key == db.meta_get("live_key"):
        return
    msg_id = db.meta_get("live_msg")
    try:
        if msg_id:
            try:
                await bot.edit_message_text(text, chat_id=int(admin), message_id=int(msg_id),
                                            parse_mode=ParseMode.HTML)
                db.meta_set("live_key", key)
                return
            except TelegramError as e:
                if "not modified" in str(e).lower():
                    db.meta_set("live_key", key)
                    return
                log.info("Лічильник: створюю нове повідомлення (%s)", e)
        m = await bot.send_message(int(admin), text, parse_mode=ParseMode.HTML, disable_notification=True)
        await bot.pin_chat_message(int(admin), m.message_id, disable_notification=True)
        db.meta_set("live_msg", str(m.message_id))
        db.meta_set("live_key", key)
    except Exception as e:  # лічильник не повинен ламати основні команди
        log.warning("Лічильник користувачів: %s", e)


async def stats_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Статистика — лише для власника бота."""
    chat_id = update.effective_chat.id
    if not db.is_admin(chat_id):
        return
    db.meta_set("live_key", "")  # заодно оновити/відновити закріплений лічильник
    await update_live_counter(ctx.bot)
    today = datetime.now(TZ).date()
    st = db.stats(str(today), str(today - timedelta(days=7)))
    lines = [
        "📊 <b>Статистика бота</b>",
        f"👥 Користувачів: <b>{st['users']}</b>",
        f"🆕 Нових сьогодні: <b>{st['today']}</b>, за тиждень: <b>{st['week']}</b>",
        f"🏠 Додали адресу: <b>{st['with_addr']}</b> (адрес загалом: {st['addresses']})",
        f"🔔 Зі сповіщеннями: <b>{st['active']}</b>",
    ]
    if st["sources"]:
        lines.append("\n🔗 <b>Звідки прийшли:</b>")
        lines += [f"• {html.escape(r['src'])} — {r['n']}" for r in st["sources"]]
    if st["cities"]:
        lines.append("\n🏙 <b>Міста:</b>")
        lines += [f"• {html.escape(r['city'] or '?')} — {r['n']}" for r in st["cities"]]
    lines.append(f"\n<i>Посилання з міткою: t.me/{ctx.bot.username}?start=назва "
                 "(латиницею, напр. osbb, fb) — тоді тут буде видно, звідки прийшли люди.</i>")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


# ---------- фонові завдання ----------
def users_by_addr() -> dict:
    """Активні адреси, згруповані по черзі (графік у всіх адрес однієї черги однаковий)."""
    groups = defaultdict(list)
    for s in db.active_subs():
        groups[db.key_of(s)].append(s)
    return groups


async def poll_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Раз на CHECK_INTERVAL_MIN хв перевіряє, чи не змінився графік."""
    now = datetime.now(TZ)
    db.cleanup(str(now.date() - timedelta(days=1)))
    ok = failed = 0
    last_err = ""
    for key, users in users_by_addr().items():
        u0 = users[0]
        try:
            changes = await refresh_addr(u0["city_id"], u0["street_id"], u0["building"], u0["grp"])
            ok += 1
        except ToeApiError as e:
            log.warning("poll %s: %s", key, e)
            failed += 1
            last_err = str(e)
            continue
        if changes:
            header = "\n".join(
                ("📢 <b>Опубліковано графік на " if kind == "new" else "🔄 <b>Змінився графік на ")
                + html.escape(day_title(day, now.date())) + "</b>"
                for day, kind in changes
            )
            log.info("Зміни для %s: %s — розсилаю %s користувачам", key, changes, len(users))
            # одна картинка на чергу: малюємо раз, завантажуємо раз, далі шлемо за file_id
            photos = await asyncio.to_thread(render_days, db.get_days(key), users[0]["grp"],
                                             datetime.now(TZ), db.get_created(key))
            for u in users:
                ids = await send_schedule(ctx, u, header, photos, silent=quiet_for(u["chat_id"]))
                if ids and len(ids) == len(photos) and photos and isinstance(photos[0], bytes):
                    photos = ids
        await asyncio.sleep(1)  # не навантажуємо сайт обленерго
    await site_health(ctx.bot, ok, failed, last_err)
    await update_live_counter(ctx.bot)


# ---------- сповіщення власнику про збої ----------
SITE_DOWN_ALERT_MIN = 30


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


async def site_health(bot, ok: int, failed: int, last_err: str) -> None:
    """Сайт обленерго не відповідає довше SITE_DOWN_ALERT_MIN хв — попередити; ожив — сказати."""
    if not ok and not failed:
        return
    now = datetime.now(TZ)
    down_since = db.meta_get("site_down_since")
    if failed and not ok:
        if not down_since:
            db.meta_set("site_down_since", now.isoformat())
            return
        since = datetime.fromisoformat(down_since)
        if now - since >= timedelta(minutes=SITE_DOWN_ALERT_MIN) and not db.meta_get("site_down_alerted"):
            db.meta_set("site_down_alerted", "1")
            await alert_admin(bot, f"⚠️ <b>Сайт обленерго не відповідає</b> з {since.strftime('%H:%M')} "
                                   f"({fmt_dur(minutes_between(since, now))}).\n"
                                   "Користувачі бачать останній збережений графік.\n"
                                   f"<code>{html.escape(last_err[:200])}</code>")
    elif ok:
        if db.meta_get("site_down_alerted"):
            since = datetime.fromisoformat(down_since) if down_since else now
            await alert_admin(bot, f"✅ Сайт обленерго знову відповідає (не працював "
                                   f"{fmt_dur(minutes_between(since, now))}).")
        if down_since:
            db.meta_set("site_down_since", "")
            db.meta_set("site_down_alerted", "")


async def remind_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Щохвилини: чи не настав час нагадати про вимкнення/увімкнення."""
    now = datetime.now(TZ)
    lead = timedelta(minutes=REMIND_BEFORE_MIN + REMIND_SLACK_MIN)
    for key, users in users_by_addr().items():
        days = db.get_days(key)
        offs = intervals(days, OFF)
        maybes = intervals(days, MAYBE)
        for idx, (st, en) in enumerate(offs):
            dur = fmt_dur(minutes_between(st, en))
            # «10» перед відключенням = світло можуть вимкнути вже тоді
            early = next((a for a, b in maybes if b == st), None)
            late = next((b for a, b in maybes if a == en), None)
            warn_at = early or st
            if now < warn_at <= now + lead:
                mins = max(1, round((warn_at - now).total_seconds() / 60))
                d = str(st.date())
                day_total = sum(minutes_between(a, b) for a, b in intervals({d: days.get(d, {})}, OFF))
                verb = "можуть вимкнути" if early else "вимкнуть"
                text = (f"⚠️ <b>Через {mins} хв {verb} світло</b>\n\n"
                        f"🔴 Світла не буде <b>{fmt_range(st, en)}</b>\n")
                if early or late:
                    text += f"🟡 Можливо {fmt_range(early or st, late or en)}\n"
                text += (f"⏱ Тривалість: <b>{dur}</b>\n"
                         f"📊 Загалом за {st.strftime('%d.%m')}: {fmt_dur(day_total)} без світла")
                await remind(ctx, users, f"off|{st.isoformat()}", str(st.date()), text)
            if now < en <= now + lead:
                mins = max(1, round((en - now).total_seconds() / 60))
                text = (f"💡 <b>Через {mins} хв увімкнуть світло</b> (о {en.strftime('%H:%M')})\n\n"
                        f"🔴 Не було світла {fmt_range(st, en)} — {dur}\n")
                if idx + 1 < len(offs):
                    ns, ne = offs[idx + 1]
                    text += (f"➡️ Наступне відключення: <b>{fmt_range(ns, ne)}</b> "
                             f"({fmt_dur(minutes_between(ns, ne))})")
                    if ns.date() != en.date():
                        text += f", {ns.strftime('%d.%m')}"
                elif str(en.date()) not in days:
                    text += "ℹ️ Графік на наступну добу ще не опубліковано"
                else:
                    text += "✅ Більше відключень за графіком немає"
                await remind(ctx, users, f"on|{en.isoformat()}", str(st.date()), text)


async def remind(ctx, users, key: str, day: str, text: str) -> None:
    for u in users:
        k = f"{u['id']}|{key}"
        if not db.was_sent(u["chat_id"], k):
            db.mark_sent(u["chat_id"], k, day)
            addr = f"📍 {html.escape(u['address'])} (черга {html.escape(u['grp'])})"
            await safe_send(ctx, u["chat_id"], f"{text}\n\n{addr}", silent=quiet_for(u["chat_id"]))


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("Помилка обробки", exc_info=ctx.error)
    err = ctx.error
    await alert_admin(ctx.bot, "⚠️ <b>Помилка в боті</b> під час відповіді користувачу:\n"
                               f"<code>{html.escape(type(err).__name__ + ': ' + str(err))[:300]}</code>",
                      key="err_handler", every_min=60)


async def post_shutdown(app: Application) -> None:
    await api.close()


def build_app(persistence=None) -> Application:
    """Створює бота з усіма обробниками (без фонових завдань)."""
    if not BOT_TOKEN:
        raise SystemExit("Вкажіть BOT_TOKEN у файлі .env або в GitHub Secrets (див. README).")
    builder = Application.builder().token(BOT_TOKEN).post_shutdown(post_shutdown)
    if persistence is not None:
        builder = builder.persistence(persistence)
    app = builder.build()

    text = filters.TEXT & ~filters.COMMAND
    menu = filters.Text([BTN_SCHEDULE, BTN_ADDRESS, BTN_MUTE, BTN_UNMUTE, OLD_ADDRESS, OLD_MUTE, OLD_UNMUTE])
    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start),
                      CallbackQueryHandler(start_new, pattern=r"^add$")],
        states={
            CITY: [MessageHandler(text & ~menu, got_city),
                   CallbackQueryHandler(picked_city, pattern=r"^city:\d+$")],
            STREET: [MessageHandler(text & ~menu, got_street),
                     CallbackQueryHandler(picked_street, pattern=r"^street:\d+$")],
            HOUSE: [MessageHandler(text & ~menu, got_house),
                    CallbackQueryHandler(picked_house, pattern=r"^house:\d+$")],
        },
        fallbacks=[CommandHandler("cancel", cancel),
                   MessageHandler(menu, cancel_to_menu)],
        allow_reentry=True,
        name="address",
        persistent=persistence is not None,
    )
    app.add_handler(conv)
    app.add_handler(CommandHandler("grafik", show_schedule))
    app.add_handler(MessageHandler(filters.Text([BTN_SCHEDULE]), show_schedule))
    app.add_handler(CommandHandler("address", show_addresses))
    app.add_handler(MessageHandler(filters.Text([BTN_ADDRESS, OLD_ADDRESS]), show_addresses))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^(show:(\d+|all)|del:\d+|delok:\d+|delno|night)$"))
    app.add_handler(CommandHandler("stop", mute))
    app.add_handler(MessageHandler(filters.Text([BTN_MUTE, OLD_MUTE]), mute))
    app.add_handler(CommandHandler("resume", unmute))
    app.add_handler(MessageHandler(filters.Text([BTN_UNMUTE, OLD_UNMUTE]), unmute))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("share", share_cmd))
    app.add_handler(CommandHandler("night", night_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    """Звичайний режим: бот працює постійно (на ПК або сервері)."""
    app = build_app()
    app.job_queue.run_repeating(poll_job, interval=CHECK_INTERVAL_MIN * 60, first=15)
    app.job_queue.run_repeating(remind_job, interval=60, first=30)
    log.info("Бот запущено: перевірка графіка кожні %s хв, нагадування за %s хв",
             CHECK_INTERVAL_MIN, REMIND_BEFORE_MIN)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


async def start_new(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Додати нову адресу (з inline-кнопки «➕ Додати адресу»)."""
    ctx.user_data.clear()
    chat_id = update.effective_chat.id
    if update.callback_query:
        await update.callback_query.answer()
    if len(db.subs(chat_id)) >= MAX_ADDRESSES:
        await ctx.bot.send_message(chat_id, f"⚠️ Можна зберегти не більше {MAX_ADDRESSES} адрес. "
                                            "Спершу видаліть зайву.")
        return ConversationHandler.END
    await ctx.bot.send_message(chat_id, "🏙 Напишіть назву населеного пункту нової адреси "
                                        "(або /cancel):")
    return CITY


if __name__ == "__main__":
    main()
