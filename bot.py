"""Telegram-бот: сповіщення про відключення світла за графіком Тернопільобленерго.

Запуск:  python bot.py   (токен бота — у файлі .env, див. README)
"""
import asyncio
import html
import json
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
from telegram.error import ChatMigrated, Forbidden, RetryAfter, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, ChatMemberHandler, CommandHandler, ContextTypes,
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


async def send_schedule(ctx: ContextTypes.DEFAULT_TYPE, sub, header: str = "",
                        photos: list | None = None, silent: bool = False) -> list:
    """Графік для адреси. photos — уже готові картинки (щоб не малювати їх для кожного заново)."""
    key = db.key_of(sub)
    days = db.get_days(key)
    now = datetime.now(TZ)
    text = (header + "\n\n" if header else "") + schedule_text(days, sub["address"], sub["grp"], now)
    extra = events_lines(sub, now)
    if extra:
        text += "\n\n" + "\n".join(extra)
    note = site_down_note(now)
    if note:
        text += "\n\n" + note
    ck = None
    if photos is None:
        # одна й та сама картинка для всіх людей цієї черги — малюємо раз, далі шлемо file_id
        ck = (key, str(now.date()), tuple(sorted(db.get_hashes(key).items())))
        photos = PHOTO_CACHE.get(ck)
        if photos is None:
            photos = await asyncio.to_thread(render_days, days, sub["grp"], now, db.get_created(key))
        else:
            ck = None
    ids = await safe_send(ctx, sub["chat_id"], text, photos, kb_for(sub["chat_id"]), silent)
    if ck and photos and len(ids) == len(photos):
        if len(PHOTO_CACHE) > 500:
            PHOTO_CACHE.clear()
        PHOTO_CACHE[ck] = ids
    return ids


PHOTO_CACHE: dict = {}
_ADDR_LOCKS: dict = defaultdict(asyncio.Lock)


async def ensure_addr(sub) -> None:
    """Графік черги беремо з бази (його кожні 10 хв оновлює перевірка сайту). На сайт ідемо лише тоді,
    коли цієї черги ще немає в базі — так тисячі натискань «Графік» не навантажують сайт обленерго,
    а зміни графіка завжди помічає й розсилає саме фонова перевірка."""
    key = db.key_of(sub)
    if db.has_addr(key):
        return
    async with _ADDR_LOCKS[key]:
        if db.has_addr(key):
            return
        try:
            await refresh_addr(sub["city_id"], sub["street_id"], sub["building"], sub["grp"])
        except ToeApiError as e:
            log.warning("first schedule fetch: %s", e)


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
    ctx.user_data.clear()
    source = re.sub(r"[^A-Za-z0-9_-]", "", ctx.args[0]) if getattr(ctx, "args", None) else ""
    gm = re.fullmatch(r"g(\d{5,20})", source)
    if gm:  # прийшли з кнопки «Налаштувати адресу» у групі
        if db.register(chat_id, str(datetime.now(TZ).date()), "group"):
            await update_live_counter(ctx.bot)
        await group_panel(ctx, chat_id, update.effective_user.id, -int(gm.group(1)))
        return ConversationHandler.END
    if db.register(chat_id, str(datetime.now(TZ).date()), source):
        await update_live_counter(ctx.bot)
    if db.subs(chat_id):
        await update.message.reply_text(
            "👋 Ваші адреси збережено. Графік — кнопка «📅 Графік», "
            "додати або видалити адресу — «🏠 Адреси», налаштування — «⚙️».",
            reply_markup=kb_for(chat_id),
        )
        return ConversationHandler.END
    await update.message.reply_text(
        "👋 Я повідомлятиму перед вимкненням і увімкненням світла за графіком "
        "Тернопільобленерго, про зміни в графіку, а також про планові й аварійні відключення "
        f"саме на вашому будинку. Можна додати до {MAX_ADDRESSES} адрес.\n\n"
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
    target = ctx.user_data.get("target") or chat_id  # адреса для групи — від її адміністратора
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
    sub_id, why = db.add_sub(target, city["id"], street["id"], building, grp, address)
    ctx.user_data.clear()
    if target != chat_id:
        return await finish_group(ctx, chat_id, target, sub_id, why, address, grp)
    active = db.is_active(chat_id)
    kb = kb_for(chat_id, active)
    if why == "limit":
        await ctx.bot.send_message(chat_id, f"⚠️ Можна зберегти не більше {MAX_ADDRESSES} адрес. "
                                            "Видаліть зайву в «🏠 Адреси».", reply_markup=kb)
        return ConversationHandler.END
    if why == "dup":
        await ctx.bot.send_message(chat_id, "ℹ️ Ця адреса вже є у вашому списку.", reply_markup=kb)
    else:
        await ctx.bot.send_message(
            chat_id,
            f"✅ Адресу додано:\n📍 {html.escape(address)}\n⚡ Черга <b>{html.escape(grp)}</b>\n\n"
            f"Нагадаю за {db.settings(chat_id)['remind_min']} хв до вимкнення та увімкнення, повідомлю, "
            "якщо графік зміниться, і про планові чи аварійні відключення саме на вашому будинку.\n"
            "Час нагадувань і тиху ніч можна змінити кнопкою ⚙️ внизу.",
            parse_mode=ParseMode.HTML, reply_markup=kb,
        )
    sub = db.sub(chat_id, sub_id)
    await ensure_addr(sub)
    await send_schedule(ctx, sub)
    return ConversationHandler.END


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data.clear()
    await update.message.reply_text("Скасовано.", reply_markup=kb_for(update.effective_chat.id))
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
    elif t == BTN_BROADCAST:
        await update.message.reply_text("Натисніть «📢 Оголошення» ще раз.", reply_markup=kb_for(update.effective_chat.id))
    elif t in SETTINGS_TEXTS:
        await settings_cmd(update, ctx)
    else:
        await unmute(update, ctx)
    return ConversationHandler.END


# ---------- кнопки меню ----------
async def show_one(ctx: ContextTypes.DEFAULT_TYPE, sub) -> None:
    await ensure_addr(sub)
    await send_schedule(ctx, sub)


async def show_schedule(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    subs = db.subs(update.effective_chat.id)
    if not subs and update.effective_chat.id < 0:
        await group_menu(update, ctx)
        return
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
    rows.append([InlineKeyboardButton("⚙️ Налаштування", callback_data="set")])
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
    if action in ("night", "set"):  # «night» — кнопка зі старих повідомлень
        await on_settings(q, chat_id, arg, ctx)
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


REMIND_CHOICES = (15, 30, 60)
WAKE_CHOICES = (7, 8, 9)


def settings_view(chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
    st = db.settings(chat_id)
    wake, rm, summ = st["wake"], st["remind_min"], st["summary"]
    quiet = f"з {NIGHT_FROM}:00 до {wake:02d}:00 сповіщення приходять без звуку" if wake else \
        "сповіщення приходять зі звуком і вночі"
    text = (
        "⚙️ <b>Налаштування</b>\n\n"
        f"🔔 <b>Нагадування</b> про вимкнення й увімкнення — за <b>{rm} хв</b>.\n"
        f"🌙 <b>Тиха ніч</b>: {quiet}.\n"
        f"☀️ <b>Ранкове зведення</b> — графік на день о "
        f"{(wake or NIGHT_TO):02d}:00, завжди без звуку: <b>{'увімкнено' if summ else 'вимкнено'}</b>."
    )
    mark = lambda ok: " ✓" if ok else ""  # noqa: E731
    rows = [
        [InlineKeyboardButton(f"🔔 {m} хв{mark(m == rm)}", callback_data=f"set:r:{m}") for m in REMIND_CHOICES],
        [InlineKeyboardButton(f"🌙 до {h:02d}:00{mark(h == wake)}", callback_data=f"set:n:{h}")
         for h in WAKE_CHOICES] + [InlineKeyboardButton(f"🔊 вимк.{mark(wake == 0)}", callback_data="set:n:0")],
        [InlineKeyboardButton(f"☀️ Ранкове зведення: {'увімкнено ✓' if summ else 'вимкнено'}",
                              callback_data=f"set:s:{0 if summ else 1}")],
        [InlineKeyboardButton("↩️ Назад до адрес", callback_data="set:back")],
    ]
    return text, InlineKeyboardMarkup(rows)


async def on_settings(q, chat_id: int, arg: str, ctx) -> None:
    """set — відкрити; set:r:<хв>, set:n:<година|0>, set:s:<0|1> — змінити; set:back — назад."""
    what, _, val = arg.partition(":")
    if what == "back":
        await q.answer()
        text, kb = addresses_view(chat_id, ctx.bot.username)
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    field = {"r": "remind_min", "n": "night", "s": "summary"}.get(what)
    allowed = {"r": REMIND_CHOICES, "n": (0,) + WAKE_CHOICES, "s": (0, 1)}.get(what, ())
    if field and val.isdigit() and int(val) in allowed:
        db.set_setting(chat_id, field, int(val))
        await q.answer("Збережено ✓")
    else:
        await q.answer()
    text, kb = settings_view(chat_id)
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except TelegramError as e:
        if "not modified" not in str(e).lower():
            raise


async def settings_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    text, kb = settings_view(update.effective_chat.id)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def mute(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    db.set_active(update.effective_chat.id, False)
    await update.message.reply_text("🔕 Сповіщення вимкнено. Графік можна дивитися як і раніше.",
                                    reply_markup=kb_for(update.effective_chat.id, False))


async def unmute(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    db.set_active(update.effective_chat.id, True)
    await update.message.reply_text("🔔 Сповіщення увімкнено.", reply_markup=kb_for(update.effective_chat.id, True))


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "/start — почати\n/grafik — графік\n/address — мої адреси\n/share — поділитися ботом\n"
        "/settings — налаштування: час нагадувань, тиха ніч, ранкове зведення\n"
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
        f"👥 Груп і каналів з адресою: <b>{st['groups']}</b>",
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
    urgent = []
    # 1) спершу швидко перевіряємо всі черги (≈12 запитів), розсилка — потім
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
            item = queue_broadcast(key, changes, now)
            if item["urgent"]:
                urgent.append(item)
        await asyncio.sleep(1)  # не навантажуємо сайт обленерго
    # 2) термінове (зміни на сьогодні / найближчі години) — одразу, решта (графік на завтра) — у фоні
    for item in urgent:
        await deliver_broadcast(ctx, item)
    start_backlog(ctx)
    await site_health(ctx.bot, ok, failed, last_err)
    try:
        await events_job(ctx)
    except Exception as e:  # планові/аварійні — додаткова функція, не повинна ламати основну
        log.warning("events_job: %s", e)
    await update_live_counter(ctx.bot)


# ---------- розсилка змін графіка: спершу термінове ----------
URGENT_HOURS = 6       # зміна, що зачіпає найближчі 6 год (або сьогоднішній день), — термінова
_URGENT_ACTIVE = [0]   # поки йде термінова розсилка чи нагадування, фонова розсилка чекає
_BACKLOG: dict = {"task": None}


def queue_broadcast(key: str, changes: list, now: datetime) -> dict:
    """Записує розсилку в базу (щоб вона не загубилася, навіть якщо бот перезапуститься посередині)."""
    days = db.get_days(key)
    hashes = db.get_hashes(key)
    soon = now + timedelta(hours=URGENT_HOURS)
    urgent = any(day <= str(now.date()) or any(st < soon for st, _ in intervals({day: days.get(day, {})}, OFF))
                 for day, _ in changes)
    item = {
        "key": key,
        "sig": key + "|" + ",".join(f"{d}:{hashes.get(d, '')}" for d, _ in changes),
        "day": max(d for d, _ in changes),
        "urgent": urgent,
        "header": "\n".join(
            ("📢 <b>Опубліковано графік на " if kind == "new" else "🔄 <b>Змінився графік на ")
            + html.escape(day_title(day, now.date())) + "</b>"
            for day, kind in changes),
    }
    db.meta_set("bcast:" + item["sig"], json.dumps(item, ensure_ascii=False))
    log.info("Зміни для %s: %s (%s)", key, changes, "терміново" if urgent else "у фоні")
    return item


async def deliver_broadcast(ctx, item: dict) -> None:
    """Розсилає зміну всім людям черги. Кому вже надіслано — пропускає (можна безпечно продовжити)."""
    key, sk = item["key"], "chg|" + item["sig"]
    users = users_by_addr().get(key, [])
    photos = None
    if item["urgent"]:
        _URGENT_ACTIVE[0] += 1
    try:
        for u in users:
            if not item["urgent"]:
                while _URGENT_ACTIVE[0]:
                    await asyncio.sleep(0.5)
            if db.was_sent(u["chat_id"], sk):
                continue
            db.mark_sent(u["chat_id"], sk, item["day"])
            if photos is None:  # одна картинка на чергу: малюємо раз, далі шлемо за file_id
                photos = await asyncio.to_thread(render_days, db.get_days(key), u["grp"],
                                                 datetime.now(TZ), db.get_created(key))
            try:
                ids = await send_schedule(ctx, u, item["header"], photos, silent=quiet_for(u["chat_id"]))
            except asyncio.CancelledError:  # перезапуск посеред відправки — цій людині надішле наступний запуск
                db.c.execute("DELETE FROM sent WHERE chat_id=? AND key=?", (u["chat_id"], sk))
                db.c.commit()
                raise
            if ids and photos and len(ids) == len(photos) and isinstance(photos[0], bytes):
                photos = ids
    finally:
        if item["urgent"]:
            _URGENT_ACTIVE[0] -= 1
    db.c.execute("DELETE FROM meta WHERE key=?", ("bcast:" + item["sig"],))
    db.c.commit()


async def _backlog(ctx) -> None:
    while True:
        rows = db.c.execute("SELECT key, value FROM meta WHERE key LIKE 'bcast:%' ORDER BY rowid").fetchall()
        if not rows:
            return
        for r in rows:
            try:
                item = json.loads(r["value"])
            except ValueError:
                item = None
            if not item or item.get("day", "") < str(datetime.now(TZ).date()):
                db.c.execute("DELETE FROM meta WHERE key=?", (r["key"],))  # застаріле
                db.c.commit()
                continue
            item["urgent"] = False
            await deliver_broadcast(ctx, item)


def start_backlog(ctx) -> None:
    """Фонова розсилка (графік на завтра тощо). Продовжується і після перезапуску бота."""
    t = _BACKLOG["task"]
    if t is not None and not t.done():
        return
    if not db.c.execute("SELECT 1 FROM meta WHERE key LIKE 'bcast:%' LIMIT 1").fetchone():
        return
    _BACKLOG["task"] = asyncio.create_task(_backlog(ctx))


def stop_backlog() -> None:
    """Перед перезапуском: фонові розсилки не чекаємо — наступний запуск продовжить їх з того ж місця."""
    for t in (_BACKLOG["task"], _MORNING["task"]):
        if t is not None and not t.done():
            t.cancel()


# ---------- планові роботи та аварійні відключення ----------
PLANNED_EVERY_MIN = 60
EVENT_ICON = {"plan": "🛠", "acc": "🚨"}


def _ev_dt(v: str):
    return datetime.fromisoformat(v).replace(tzinfo=TZ) if v else None


def _ev_range(e, now: datetime) -> str:
    st, en = _ev_dt(e["start"]), _ev_dt(e["end"])
    day = "сьогодні" if st.date() == now.date() else "завтра" if st.date() == now.date() + timedelta(days=1) \
        else f"{WEEKDAYS_SHORT[st.weekday()]} {st.strftime('%d.%m')}"
    if not en:
        return f"{day} з {st.strftime('%H:%M')}"
    end = en.strftime("%H:%M") + ("" if en.date() == st.date() else f" ({en.strftime('%d.%m')})")
    return f"{day} з {st.strftime('%H:%M')} до {end}"


WEEKDAYS_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]


def sub_events(sub, now: datetime) -> list:
    """Планові роботи й аварії саме для будинку цієї адреси, які ще не закінчились."""
    mine = norm_house(sub["building"])
    out = []
    for e in db.street_events(sub["city_id"], sub["street_id"]):
        if mine not in {norm_house(b) for b in e["buildings"].split(",") if b.strip()}:
            continue
        end = _ev_dt(e["end"]) or (_ev_dt(e["start"]) + timedelta(hours=12))
        if end > now:
            out.append(e)
    return out


def events_lines(sub, now: datetime) -> list:
    lines = []
    for e in sub_events(sub, now):
        name = "Планові роботи" if e["kind"] == "plan" else "Аварійне відключення"
        lines.append(f"{EVENT_ICON[e['kind']]} <b>{name}</b>: {_ev_range(e, now)}")
    return lines


async def events_job(ctx) -> None:
    """Оновлює планові роботи (раз на годину) й аварії (щоразу) і повідомляє лише тих, кого це стосується."""
    now = datetime.now(TZ)
    streets = {(r["city_id"], r["street_id"]) for r in db.active_streets()}
    if not streets:
        return
    last = db.meta_get("planned_at")
    if not last or now - datetime.fromisoformat(last) >= timedelta(minutes=PLANNED_EVERY_MIN):
        for city_id, street_id in sorted(streets):
            try:
                db.put_events(await api.planned(city_id, street_id))
            except ToeApiError as e:
                log.warning("planned %s/%s: %s", city_id, street_id, e)
            await asyncio.sleep(0.5)
        db.meta_set("planned_at", now.isoformat())
    try:
        # «Застосування ГПВ» — це звичайні погодинні відключення, про них бот і так повідомляє
        db.put_events([e for e in await api.accidents()
                       if (e["city_id"], e["street_id"]) in streets and "гпв" not in e["comment"].lower()])
    except ToeApiError as e:
        log.warning("accidents: %s", e)
    for sub in db.active_subs():
        for e in sub_events(sub, now):
            k = f"{sub['id']}|{e['id']}|{e['start']}|{e['end']}"
            if db.was_sent(sub["chat_id"], k):
                continue
            db.mark_sent(sub["chat_id"], k, (e["end"] or e["start"])[:10])
            if e["kind"] == "plan":
                head = "🛠 <b>Планові роботи за вашою адресою</b>"
            else:
                head = "🚨 <b>Аварійне відключення за вашою адресою</b>"
            text = f"{head}\n\n⏱ {_ev_range(e, now).capitalize()}"
            if e["kind"] == "acc" and e["end"]:
                text += " (орієнтовно)"
            if e["comment"]:
                text += f"\n📝 {html.escape(e['comment'][:200])}"
            text += f"\n\n📍 {html.escape(sub['address'])}"
            await safe_send(ctx, sub["chat_id"], text, silent=quiet_for(sub["chat_id"]))


# ---------- ранкове зведення ----------
async def morning_job(ctx) -> None:
    """О годині пробудження (або о 07:00) — графік на сьогодні по всіх адресах, завжди без звуку."""
    now = datetime.now(TZ)
    if now.hour >= 12:
        return
    today = str(now.date())
    for acc in db.summary_accounts():
        wake = 7 if acc["night"] in (0, 1) else acc["night"]
        # лише в першу годину-дві після пробудження (новим користувачам опівдні «доброго ранку» не шлемо)
        if not wake <= now.hour < wake + 2 or db.was_sent(acc["chat_id"], f"morning|{today}"):
            continue
        while _URGENT_ACTIVE[0]:  # нагадування й термінові зміни — першими
            await asyncio.sleep(0.5)
        if db.was_sent(acc["chat_id"], f"morning|{today}"):
            continue
        db.mark_sent(acc["chat_id"], f"morning|{today}", today)
        parts = [f"☀️ <b>Доброго ранку! Графік на сьогодні, {now.strftime('%d.%m')}</b>"]
        for sub in db.subs(acc["chat_id"]):
            days = db.get_days(db.key_of(sub))
            block = [f"📍 <b>{html.escape(short_label(sub))}</b> (черга {html.escape(sub['grp'])})"]
            if today not in days:
                block.append("ℹ️ Графік на сьогодні ще не опубліковано")
            else:
                offs = intervals({today: days[today]}, OFF)
                if offs:
                    total = sum(minutes_between(a, b) for a, b in offs)
                    spans = ", ".join(fmt_range(a, b)[2:].replace(" до ", "–") for a, b in offs)
                    block.append(f"🔴 {spans}\n⏱ Без світла: <b>{fmt_dur(total)}</b>")
                else:
                    block.append("🟢 Відключень не заплановано")
            block += events_lines(sub, now)
            parts.append("\n".join(block))
        note = site_down_note(now)
        if note:
            parts.append(note)
        try:
            await safe_send(ctx, acc["chat_id"], "\n\n".join(parts), silent=True)
        except asyncio.CancelledError:  # перезапуск — цій людині надішле наступний запуск
            db.c.execute("DELETE FROM sent WHERE chat_id=? AND key=?", (acc["chat_id"], f"morning|{today}"))
            db.c.commit()
            raise


_MORNING: dict = {"task": None}


def start_morning(ctx) -> None:
    """Ранкове зведення — у фоні й з найнижчим пріоритетом, щоб не затримувати нагадування."""
    t = _MORNING["task"]
    if t is None or t.done():
        _MORNING["task"] = asyncio.create_task(morning_job(ctx))


# ---------- оголошення від власника ----------
BC_WAIT, BC_CONFIRM = range(10, 12)
BG_TASKS: set = set()  # фонові розсилки (run_once дочікується їх перед завершенням)


async def bc_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if not db.is_admin(update.effective_chat.id):
        return ConversationHandler.END
    await update.message.reply_text(
        "📢 Надішліть текст оголошення (можна фото з підписом).\n"
        f"Його отримають усі користувачі бота: {len(db.all_chats())}.\n\nСкасувати — /cancel")
    return BC_WAIT


async def bc_got(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id
    ctx.user_data["bc"] = update.message.message_id
    await update.message.reply_text("👇 Так виглядатиме оголошення:")
    await ctx.bot.copy_message(chat_id, chat_id, update.message.message_id)
    n = len(db.all_chats())
    await update.message.reply_text(
        "Надіслати?", reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton(f"✅ Надіслати всім ({n})", callback_data="bc:yes"),
            InlineKeyboardButton("❌ Скасувати", callback_data="bc:no")]]))
    return BC_CONFIRM


async def bc_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    mid = ctx.user_data.pop("bc", None)
    if q.data != "bc:yes" or not mid:
        await q.edit_message_text("Скасовано.")
        return ConversationHandler.END
    await q.edit_message_text("⏳ Розсилаю… Коли закінчу — напишу, скільки людей отримали.")
    task = asyncio.create_task(broadcast(ctx.bot, update.effective_chat.id, mid))
    BG_TASKS.add(task)
    task.add_done_callback(BG_TASKS.discard)
    return ConversationHandler.END


async def broadcast(bot, from_chat: int, message_id: int) -> None:
    ok = fail = 0
    for chat in db.all_chats():
        if chat == from_chat:
            continue
        for _ in range(3):
            try:
                await _throttle()
                await bot.copy_message(chat, from_chat, message_id, disable_notification=quiet_for(chat))
                ok += 1
                break
            except RetryAfter as e:
                ra = e.retry_after
                await asyncio.sleep((ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)) + 1)
            except Forbidden:
                db.set_active(chat, False)
                fail += 1
                break
            except TelegramError as e:
                log.warning("broadcast %s: %s", chat, e)
                fail += 1
                break
    await alert_admin(bot, f"✅ Оголошення надіслано: отримали <b>{ok}</b>"
                           + (f", не вдалося {fail} (заблокували бота тощо)" if fail else "") + ".")


async def bc_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data.pop("bc", None)
    await update.message.reply_text("Скасовано.", reply_markup=kb_for(update.effective_chat.id))
    return ConversationHandler.END


# ---------- сповіщення власнику про збої ----------
SITE_DOWN_ALERT_MIN = 30
SITE_DOWN_NOTE_MIN = 20  # з цього моменту людям у графіку пишемо, що дані можуть бути застарілими


def _hm(t: datetime, now: datetime) -> str:
    return t.strftime("%H:%M") if t.date() == now.date() else t.strftime("%d.%m %H:%M")


def site_down_note(now: datetime) -> str:
    """Рядок для графіка, якщо сайт обленерго давно не відповідає (інакше порожньо)."""
    down_since = db.meta_get("site_down_since")
    if not down_since:
        return ""
    since = datetime.fromisoformat(down_since)
    if now - since < timedelta(minutes=SITE_DOWN_NOTE_MIN):
        return ""
    text = f"⚠️ <i>Сайт обленерго не відповідає з {_hm(since, now)}"
    ok_at = db.meta_get("site_ok_at")
    if ok_at:
        text += f", тож графік показано станом на {_hm(datetime.fromisoformat(ok_at), now)}"
    return text + ". Він міг змінитися.</i>"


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
        db.meta_set("site_ok_at", now.isoformat())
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
    slack = timedelta(minutes=REMIND_SLACK_MIN)
    # налаштування всіх людей одним запитом (а не окремим запитом на кожного)
    leads: dict = {r["chat_id"]: timedelta(minutes=int(r["remind_min"])) + slack
                   for r in db.c.execute("SELECT chat_id, remind_min FROM accounts")}

    def lead_of(u) -> timedelta:
        if u["chat_id"] not in leads:
            leads[u["chat_id"]] = timedelta(minutes=db.settings(u["chat_id"])["remind_min"]) + slack
        return leads[u["chat_id"]]

    # Скільки нагадувань припадає на один момент: якщо їх тисячі, починаємо розсилати раніше,
    # щоб і останній у черзі отримав нагадування не пізніше обраних 15/30/60 хв.
    by_addr = users_by_addr()
    crowd: dict = defaultdict(int)
    for key, users in by_addr.items():
        days = db.get_days(key)
        maybes = intervals(days, MAYBE)
        for st, en in intervals(days, OFF):
            early = next((a for a, b in maybes if b == st), None)
            for at in (early or st, en):
                if now < at <= now + timedelta(hours=3):
                    for u in users:
                        crowd[(at, lead_of(u))] += 1
    lead = timedelta(minutes=max(REMIND_CHOICES)) + slack + \
        timedelta(seconds=max(crowd.values(), default=0) * _SEND_GAP * 1.2)

    def due(users: list, at: datetime) -> list:
        """Ті, кому вже час нагадати: кожен обрав своє «за скільки хвилин»."""
        out = []
        for u in users:
            ahead = lead_of(u) + timedelta(seconds=crowd[(at, lead_of(u))] * _SEND_GAP * 1.2)
            if at <= now + ahead:
                out.append(u)
        return out

    for key, users in by_addr.items():
        days = db.get_days(key)
        offs = intervals(days, OFF)
        maybes = intervals(days, MAYBE)
        for idx, (st, en) in enumerate(offs):
            dur = fmt_dur(minutes_between(st, en))
            # «10» перед відключенням = світло можуть вимкнути вже тоді
            early = next((a for a, b in maybes if b == st), None)
            late = next((b for a, b in maybes if a == en), None)
            warn_at = early or st
            if now < warn_at <= now + lead and due(users, warn_at):
                d = str(st.date())
                day_total = sum(minutes_between(a, b) for a, b in intervals({d: days.get(d, {})}, OFF))
                verb = "можуть вимкнути" if early else "вимкнуть"
                text = (f"⚠️ <b>Через {{MINS}} хв {verb} світло</b>\n\n"
                        f"🔴 Світла не буде <b>{fmt_range(st, en)}</b>\n")
                if early or late:
                    text += f"🟡 Можливо {fmt_range(early or st, late or en)}\n"
                text += (f"⏱ Тривалість: <b>{dur}</b>\n"
                         f"📊 Загалом за {st.strftime('%d.%m')}: {fmt_dur(day_total)} без світла")
                await remind(ctx, due(users, warn_at), f"off|{st.isoformat()}", str(st.date()), text, warn_at)
            if now < en <= now + lead and due(users, en):
                text = (f"💡 <b>Через {{MINS}} хв увімкнуть світло</b> (о {en.strftime('%H:%M')})\n\n"
                        f"🔴 Не було світла {fmt_range(st, en)} — {dur}\n")
                text += next_off_line(offs, idx, en, days)
                await remind(ctx, due(users, en), f"on|{en.isoformat()}", str(st.date()), text, en)
            # момент увімкнення за графіком — коротке тихе повідомлення, щоб останнім у чаті було «світло є»
            if en <= now < en + timedelta(minutes=ON_NOW_WINDOW_MIN):
                text = f"🟢 <b>За графіком світло вже мало з'явитися</b> (о {en.strftime('%H:%M')})"
                if late:
                    text += f"\n🟡 Можливо, увімкнуть пізніше — до {late.strftime('%H:%M')}"
                if idx + 1 < len(offs):  # скільки триматиметься світло до наступного (можливого) вимкнення
                    ns = offs[idx + 1][0]
                    maybe_at = next((a for a, b in maybes if b == ns), None)
                    when = ns.strftime("%H:%M") + ("" if ns.date() == en.date() else f" {ns.strftime('%d.%m')}")
                    text += f"\n💡 Світло буде <b>{fmt_dur(minutes_between(late or en, ns))}</b> — до {when}"
                    if maybe_at:
                        text += f" (можливо, лише до {maybe_at.strftime('%H:%M')})"
                text += "\n" + next_off_line(offs, idx, en, days)
                await remind(ctx, users, f"onnow|{en.isoformat()}", str(en.date()), text, silent=True)
    start_morning(ctx)


ON_NOW_WINDOW_MIN = 10  # якщо бот був вимкнений довше — старе «світло з'явилося» вже не шлемо


def next_off_line(offs: list, idx: int, en: datetime, days: dict) -> str:
    if idx + 1 < len(offs):
        ns, ne = offs[idx + 1]
        line = f"➡️ Наступне відключення: <b>{fmt_range(ns, ne)}</b> ({fmt_dur(minutes_between(ns, ne))})"
        if ns.date() != en.date():
            line += f", {ns.strftime('%d.%m')}"
        return line
    if str(en.date()) not in days:
        return "ℹ️ Графік на наступну добу ще не опубліковано"
    return "✅ Більше відключень за графіком немає"


async def remind(ctx, users, key: str, day: str, text: str, at: datetime | None = None,
                 silent: bool = False) -> None:
    _URGENT_ACTIVE[0] += 1  # нагадування важливіші за фонову розсилку
    try:
        await _remind(ctx, users, key, day, text, at, silent)
    finally:
        _URGENT_ACTIVE[0] -= 1


async def _remind(ctx, users, key: str, day: str, text: str, at: datetime | None = None,
                  silent: bool = False) -> None:
    for u in users:
        k = f"{u['id']}|{key}"
        if not db.was_sent(u["chat_id"], k):
            db.mark_sent(u["chat_id"], k, day)
            addr = f"📍 {html.escape(u['address'])} (черга {html.escape(u['grp'])})"
            # хвилини рахуємо в момент відправки — при великій розсилці вони різні для різних людей
            mins = max(1, round((at - datetime.now(TZ)).total_seconds() / 60)) if at else 0
            await safe_send(ctx, u["chat_id"], f"{text.replace('{MINS}', str(mins))}\n\n{addr}",
                            silent=silent or quiet_for(u["chat_id"]))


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
    menu = filters.Text([BTN_SCHEDULE, BTN_ADDRESS, BTN_MUTE, BTN_UNMUTE, BTN_BROADCAST, *SETTINGS_TEXTS,
                         OLD_ADDRESS, OLD_MUTE, OLD_UNMUTE])
    bc_conv = ConversationHandler(
        entry_points=[MessageHandler(filters.Text([BTN_BROADCAST]), bc_start)],
        states={
            BC_WAIT: [MessageHandler(~filters.COMMAND & ~menu, bc_got)],
            BC_CONFIRM: [CallbackQueryHandler(bc_confirm, pattern=r"^bc:(yes|no)$")],
        },
        fallbacks=[CommandHandler("cancel", bc_cancel), MessageHandler(menu, bc_cancel)],
        allow_reentry=True,
        name="broadcast",
        persistent=persistence is not None,
    )
    app.add_handler(bc_conv)
    # у групах і каналах: бота додали/видалили; команди налаштування ведуть у приватний чат
    app.add_handler(ChatMemberHandler(on_my_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, on_migrate))
    app.add_handler(CommandHandler(["start", "address", "settings", "night", "stop", "resume", "help"],
                                   group_menu, filters=filters.ChatType.GROUPS))
    app.add_handler(CallbackQueryHandler(group_button, pattern=r"^g(del|on|off|panel):-?\d+(:\d+)?$"))
    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start),
                      CallbackQueryHandler(start_new, pattern=r"^add$"),
                      CallbackQueryHandler(group_add, pattern=r"^gadd:-?\d+$")],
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
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^(show:(\d+|all)|del:\d+|delok:\d+|delno|night|set(:[a-z]+(:\d+)?)?)$"))
    app.add_handler(CommandHandler("stop", mute))
    app.add_handler(MessageHandler(filters.Text([BTN_MUTE, OLD_MUTE]), mute))
    app.add_handler(CommandHandler("resume", unmute))
    app.add_handler(MessageHandler(filters.Text([BTN_UNMUTE, OLD_UNMUTE]), unmute))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("share", share_cmd))
    app.add_handler(CommandHandler("night", settings_cmd))
    app.add_handler(CommandHandler("settings", settings_cmd))
    app.add_handler(MessageHandler(filters.Text(SETTINGS_TEXTS), settings_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    """Звичайний режим: бот працює постійно (на ПК або сервері).

    Незавершені діалоги (введення адреси) зберігаються поруч із базою, щоб пережити перезапуск —
    так само, як на GitHub (state/conversations.pickle)."""
    from telegram.ext import PicklePersistence
    state_dir = os.path.dirname(os.path.abspath(DB_PATH))
    app = build_app(PicklePersistence(os.path.join(state_dir, "conversations.pickle")))
    app.job_queue.run_repeating(poll_job, interval=CHECK_INTERVAL_MIN * 60, first=15)
    app.job_queue.run_repeating(remind_job, interval=60, first=30)
    log.info("Бот запущено: перевірка графіка кожні %s хв, нагадування за %s хв",
             CHECK_INTERVAL_MIN, REMIND_BEFORE_MIN)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


# ---------- групи (наприклад, ОСББ) і канали ----------
def group_link(bot_username: str, gid: int) -> str:
    return f"https://t.me/{bot_username}?start=g{-gid}"


def group_setup_kb(bot_username: str, gid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Налаштувати адресу",
                                                       url=group_link(bot_username, gid))]])


async def is_group_admin(bot, gid: int, user_id: int) -> bool:
    try:
        m = await bot.get_chat_member(gid, user_id)
    except TelegramError:
        return False
    return m.status in ("creator", "administrator")


async def on_my_member(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Бота додали в групу/канал (або видалили з неї)."""
    m = update.my_chat_member
    chat = m.chat
    if chat.type == "private":
        return
    old, new = m.old_chat_member.status, m.new_chat_member.status
    if new in ("left", "kicked"):
        db.set_active(chat.id, False)
        return
    if old not in ("left", "kicked"):
        return  # змінилися лише права бота
    db.register(chat.id, str(datetime.now(TZ).date()), "group")
    db.set_active(chat.id, True)
    kb = group_setup_kb(ctx.bot.username, chat.id)
    title = html.escape(chat.title or "")
    adder = m.from_user
    if adder and not adder.is_bot:
        try:
            await ctx.bot.send_message(
                adder.id, f"✅ Мене додано в «{title}».\nВкажіть адресу будинку — і я писатиму туди графік, "
                          "нагадування та зміни 👇", parse_mode=ParseMode.HTML, reply_markup=kb)
        except TelegramError:
            pass  # людина ще не запускала бота — тоді лишається кнопка в самій групі
    if chat.type != "channel":
        await safe_send(ctx, chat.id,
                        "👋 Привіт! Я надсилатиму сюди графік відключень світла Тернопільобленерго, "
                        "нагадування перед вимкненням і увімкненням, зміни графіка, планові й аварійні "
                        "відключення — для адреси вашого будинку.\n\n"
                        "Адміністратор групи: натисніть кнопку, щоб вказати адресу 👇", reply_markup=kb)


async def on_migrate(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if msg and msg.migrate_to_chat_id:
        db.migrate_chat(msg.chat_id, msg.migrate_to_chat_id)


async def group_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Команди налаштування, надіслані в групі: показуємо адресу й кнопку для адміністратора."""
    gid = update.effective_chat.id
    db.register(gid, str(datetime.now(TZ).date()), "group")
    subs = db.subs(gid)
    if subs:
        text = "📍 Адреса цієї групи:\n" + "\n".join(f"• {html.escape(s['address'])}" for s in subs)
        text += "\n\nГрафік — /grafik"
    else:
        text = "📍 Адресу для цієї групи ще не вказано."
    text += "\nЗмінити адресу чи вимкнути сповіщення може адміністратор групи — кнопкою нижче."
    await update.message.reply_text(text, parse_mode=ParseMode.HTML,
                                    reply_markup=group_setup_kb(ctx.bot.username, gid))


def group_panel_view(gid: int, title: str) -> tuple[str, InlineKeyboardMarkup]:
    subs = db.subs(gid)
    active = db.is_active(gid)
    lines = [f"👥 <b>{html.escape(title)}</b>", ""]
    if subs:
        lines.append("Адреса, для якої я пишу в цю групу:")
        lines += [f"📍 {html.escape(s['address'])} (черга {html.escape(s['grp'])})" for s in subs]
        lines += ["", "🔔 Сповіщення в групі: <b>увімкнено</b>" if active else
                  "🔕 Сповіщення в групі: <b>вимкнено</b>"]
    else:
        lines.append("Адресу ще не вказано — додайте адресу будинку, і я почну писати в групу.")
    rows = [[InlineKeyboardButton(f"🗑 {short_label(s)}", callback_data=f"gdel:{gid}:{s['id']}")] for s in subs]
    if len(subs) < MAX_ADDRESSES:
        rows.append([InlineKeyboardButton("➕ Додати адресу будинку", callback_data=f"gadd:{gid}")])
    if subs:
        rows.append([InlineKeyboardButton("🔕 Вимкнути сповіщення" if active else "🔔 Увімкнути сповіщення",
                                          callback_data=f"g{'off' if active else 'on'}:{gid}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _group_title(bot, gid: int) -> str:
    try:
        return (await bot.get_chat(gid)).title or "Група"
    except TelegramError:
        return "Група"


async def group_panel(ctx, chat_id: int, user_id: int, gid: int) -> None:
    """Керування адресою групи — у приватному чаті, лише для адміністраторів групи."""
    if not await is_group_admin(ctx.bot, gid, user_id):
        await ctx.bot.send_message(chat_id, "⛔️ Змінювати налаштування групи може лише її адміністратор "
                                            "(і бот має бути в цій групі).", reply_markup=kb_for(chat_id))
        return
    text, kb = group_panel_view(gid, await _group_title(ctx.bot, gid))
    await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def group_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    parts = q.data.split(":")
    action, gid = parts[0][1:], int(parts[1])
    if not await is_group_admin(ctx.bot, gid, q.from_user.id):
        await q.answer("Лише адміністратор групи може це змінювати", show_alert=True)
        return
    if action == "del":
        db.delete_sub(gid, int(parts[2]))
        await q.answer("Адресу видалено")
    elif action in ("on", "off"):
        db.set_active(gid, action == "on")
        await q.answer("Сповіщення увімкнено" if action == "on" else "Сповіщення вимкнено")
    else:
        await q.answer()
    text, kb = group_panel_view(gid, await _group_title(ctx.bot, gid))
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except TelegramError as e:
        if "not modified" not in str(e).lower():
            raise


async def group_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """«➕ Додати адресу будинку» для групи — далі звичайне введення адреси."""
    q = update.callback_query
    gid = int(q.data.split(":")[1])
    chat_id = update.effective_chat.id
    if not await is_group_admin(ctx.bot, gid, q.from_user.id):
        await q.answer("Лише адміністратор групи може це змінювати", show_alert=True)
        return ConversationHandler.END
    await q.answer()
    if len(db.subs(gid)) >= MAX_ADDRESSES:
        await ctx.bot.send_message(chat_id, f"⚠️ Для групи можна зберегти не більше {MAX_ADDRESSES} адрес.")
        return ConversationHandler.END
    ctx.user_data.clear()
    ctx.user_data["target"] = gid
    await ctx.bot.send_message(chat_id, "🏙 Напишіть населений пункт будинку для групи "
                                        "(напр. <b>Тернопіль</b>) або /cancel:", parse_mode=ParseMode.HTML)
    return CITY


async def finish_group(ctx, chat_id: int, gid: int, sub_id, why: str, address: str, grp: str) -> int:
    kb = kb_for(chat_id)
    if why == "limit":
        await ctx.bot.send_message(chat_id, f"⚠️ Для групи можна зберегти не більше {MAX_ADDRESSES} адрес.",
                                   reply_markup=kb)
        return ConversationHandler.END
    if why == "dup":
        await ctx.bot.send_message(chat_id, "ℹ️ Ця адреса вже є в групі.", reply_markup=kb)
        return ConversationHandler.END
    db.set_active(gid, True)
    await ctx.bot.send_message(
        chat_id, f"✅ Адресу групи збережено:\n📍 {html.escape(address)}\n⚡ Черга <b>{html.escape(grp)}</b>\n\n"
                 "Зараз надішлю туди графік. Далі писатиму в групу нагадування за 30 хв, зміни графіка, "
                 "планові й аварійні відключення (вночі — без звуку).",
        parse_mode=ParseMode.HTML, reply_markup=kb)
    sub = db.sub(gid, sub_id)
    await ensure_addr(sub)
    await send_schedule(ctx, sub, "👋 Тепер я надсилатиму сюди графік відключень і нагадування.")
    text, pkb = group_panel_view(gid, await _group_title(ctx.bot, gid))
    await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, reply_markup=pkb)
    return ConversationHandler.END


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
