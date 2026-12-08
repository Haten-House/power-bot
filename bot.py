"""Telegram-бот: сповіщення про відключення світла за графіком Тернопільобленерго.

Запуск:  python bot.py   (токен бота — у файлі .env, див. README)
"""
import asyncio
import html
import logging
import os
import re
import warnings
from collections import defaultdict
from datetime import datetime, timedelta

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, ReplyKeyboardMarkup,
                      Update)
from telegram.constants import ParseMode
from telegram.error import Forbidden, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          ConversationHandler, MessageHandler, filters)
from telegram.warnings import PTBUserWarning

from db import DB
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

db = DB(DB_PATH)
api = ToeApi()

BTN_SCHEDULE = "📅 Графік"
BTN_ADDRESS = "🏠 Змінити адресу"
BTN_MUTE = "🔕 Вимкнути сповіщення"
BTN_UNMUTE = "🔔 Увімкнути сповіщення"

CITY, STREET, HOUSE = range(3)
MAX_BUTTONS = 24


def main_kb(active: bool = True) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[BTN_SCHEDULE], [BTN_ADDRESS, BTN_MUTE if active else BTN_UNMUTE]],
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
async def safe_send(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str,
                    photos: list | None = None) -> None:
    """Текст + 0, 1 або кілька картинок (кілька — одним альбомом)."""
    photos = photos or []
    try:
        if len(photos) == 1 and len(text) <= 1024:
            await ctx.bot.send_photo(chat_id, photos[0], caption=text, parse_mode=ParseMode.HTML)
            return
        if len(photos) == 1:
            await ctx.bot.send_photo(chat_id, photos[0])
        elif photos:
            await ctx.bot.send_media_group(chat_id, [InputMediaPhoto(p) for p in photos[:10]])
        await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)
    except Forbidden:
        log.info("Користувач %s заблокував бота — вимикаю", chat_id)
        db.set_active(chat_id, False)
    except TelegramError as e:
        log.warning("Не вдалося надіслати %s: %s", chat_id, e)


async def send_schedule(ctx: ContextTypes.DEFAULT_TYPE, user, header: str = "") -> None:
    key = db.addr_key(user["city_id"], user["street_id"], user["building"], user["grp"])
    days = db.get_days(key)
    now = datetime.now(TZ)
    text = (header + "\n\n" if header else "") + schedule_text(days, user["address"], user["grp"], now)
    pngs = await asyncio.to_thread(render_days, days, user["grp"], now, db.get_created(key))
    await safe_send(ctx, user["chat_id"], text, pngs)


async def refresh_addr(city_id: int, street_id: int, building: str, grp: str) -> list:
    """Тягне графік із сайту, зберігає. Повертає [(day, 'new'|'changed')] — що змінилося."""
    key = db.addr_key(city_id, street_id, building, grp)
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
    user = db.get_user(update.effective_chat.id)
    if user and update.message.text.startswith("/start"):
        await update.message.reply_text(
            f"Ви вже підписані на адресу:\n📍 {user['address']} (черга {user['grp']})\n\n"
            f"Щоб змінити — натисніть «{BTN_ADDRESS}».",
            reply_markup=main_kb(bool(user["active"])),
        )
        return ConversationHandler.END
    await update.message.reply_text(
        "👋 Я повідомлятиму за "
        f"{REMIND_BEFORE_MIN} хв до вимкнення і до увімкнення світла за графіком "
        "Тернопільобленерго, а також про будь-які зміни в графіку.\n\n"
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
    db.save_user(chat_id, city["id"], street["id"], building, grp, address)
    ctx.user_data.clear()
    await ctx.bot.send_message(
        chat_id,
        f"✅ Готово! Адресу збережено:\n📍 {html.escape(address)}\n⚡ Черга <b>{html.escape(grp)}</b>\n\n"
        f"Я перевіряю графік кожні {CHECK_INTERVAL_MIN} хв і нагадаю за {REMIND_BEFORE_MIN} хв "
        "до вимкнення та увімкнення.",
        parse_mode=ParseMode.HTML, reply_markup=main_kb(True),
    )
    try:
        await refresh_addr(city["id"], street["id"], building, grp)
    except ToeApiError as e:
        log.warning("first schedule fetch: %s", e)
    await send_schedule(ctx, db.get_user(chat_id))
    return ConversationHandler.END


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data.clear()
    user = db.get_user(update.effective_chat.id)
    await update.message.reply_text("Скасовано.", reply_markup=main_kb(bool(user["active"])) if user else None)
    return ConversationHandler.END


# ---------- кнопки меню ----------
async def show_schedule(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    user = db.get_user(update.effective_chat.id)
    if not user:
        await update.message.reply_text("Спершу вкажіть адресу: /start")
        return
    try:
        await refresh_addr(user["city_id"], user["street_id"], user["building"], user["grp"])
    except ToeApiError as e:
        log.warning("manual refresh: %s", e)
    await send_schedule(ctx, user)


async def mute(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if db.get_user(update.effective_chat.id):
        db.set_active(update.effective_chat.id, False)
    await update.message.reply_text("🔕 Сповіщення вимкнено.", reply_markup=main_kb(False))


async def unmute(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not db.get_user(update.effective_chat.id):
        await update.message.reply_text("Спершу вкажіть адресу: /start")
        return
    db.set_active(update.effective_chat.id, True)
    await update.message.reply_text("🔔 Сповіщення увімкнено.", reply_markup=main_kb(True))


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "/start — вказати адресу\n/grafik — графік на сьогодні й завтра\n"
        "/address — змінити адресу\n/stop — вимкнути сповіщення\n/resume — увімкнути знову"
    )


# ---------- фонові завдання ----------
def users_by_addr() -> dict:
    groups = defaultdict(list)
    for u in db.active_users():
        groups[db.addr_key(u["city_id"], u["street_id"], u["building"], u["grp"])].append(u)
    return groups


async def poll_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Раз на CHECK_INTERVAL_MIN хв перевіряє, чи не змінився графік."""
    now = datetime.now(TZ)
    db.cleanup(str(now.date() - timedelta(days=1)))
    for key, users in users_by_addr().items():
        u0 = users[0]
        try:
            changes = await refresh_addr(u0["city_id"], u0["street_id"], u0["building"], u0["grp"])
        except ToeApiError as e:
            log.warning("poll %s: %s", key, e)
            continue
        if changes:
            header = "\n".join(
                ("📢 <b>Опубліковано графік на " if kind == "new" else "🔄 <b>Змінився графік на ")
                + html.escape(day_title(day, now.date())) + "</b>"
                for day, kind in changes
            )
            log.info("Зміни для %s: %s", key, changes)
            for u in users:
                await send_schedule(ctx, u, header)
        await asyncio.sleep(1)  # не навантажуємо сайт обленерго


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
            u0 = users[0]
            addr = f"📍 {html.escape(u0['address'])} (черга {html.escape(u0['grp'])})"
            # «10» перед відключенням = світло можуть вимкнути вже тоді
            early = next((a for a, b in maybes if b == st), None)
            late = next((b for a, b in maybes if a == en), None)
            warn_at = early or st
            if now < warn_at <= now + lead:
                mins = max(1, round((warn_at - now).total_seconds() / 60))
                d = str(st.date())
                day_total = sum(minutes_between(a, b) for a, b in intervals({d: days.get(d, {})}, OFF))
                text = (f"⚠️ <b>Через {mins} хв вимкнуть світло</b>\n\n"
                        f"🔴 Світла не буде <b>{fmt_range(st, en)}</b>\n")
                if early or late:
                    text += f"🟡 Можливо {fmt_range(early or st, late or en)}\n"
                text += (f"⏱ Тривалість: <b>{dur}</b>\n"
                         f"📊 Загалом за {st.strftime('%d.%m')}: {fmt_dur(day_total)} без світла\n\n{addr}")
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
                await remind(ctx, users, f"on|{en.isoformat()}", str(st.date()), text + f"\n\n{addr}")


async def remind(ctx, users, key: str, day: str, text: str) -> None:
    for u in users:
        if not db.was_sent(u["chat_id"], key):
            db.mark_sent(u["chat_id"], key, day)
            await safe_send(ctx, u["chat_id"], text)


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("Помилка обробки", exc_info=ctx.error)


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
    menu = filters.Text([BTN_SCHEDULE, BTN_ADDRESS, BTN_MUTE, BTN_UNMUTE])
    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start),
                      CommandHandler("address", start_new),
                      MessageHandler(filters.Text([BTN_ADDRESS]), start_new)],
        states={
            CITY: [MessageHandler(text & ~menu, got_city),
                   CallbackQueryHandler(picked_city, pattern=r"^city:\d+$")],
            STREET: [MessageHandler(text & ~menu, got_street),
                     CallbackQueryHandler(picked_street, pattern=r"^street:\d+$")],
            HOUSE: [MessageHandler(text & ~menu, got_house),
                    CallbackQueryHandler(picked_house, pattern=r"^house:\d+$")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
        name="address",
        persistent=persistence is not None,
    )
    app.add_handler(conv)
    app.add_handler(CommandHandler("grafik", show_schedule))
    app.add_handler(MessageHandler(filters.Text([BTN_SCHEDULE]), show_schedule))
    app.add_handler(CommandHandler("stop", mute))
    app.add_handler(MessageHandler(filters.Text([BTN_MUTE]), mute))
    app.add_handler(CommandHandler("resume", unmute))
    app.add_handler(MessageHandler(filters.Text([BTN_UNMUTE]), unmute))
    app.add_handler(CommandHandler("help", help_cmd))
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
    """Змінити адресу (той самий діалог, але без перевірки «вже підписані»)."""
    ctx.user_data.clear()
    await update.message.reply_text("🏙 Напишіть назву вашого населеного пункту:")
    return CITY


if __name__ == "__main__":
    main()
