"""Що бачить людина: графік для адреси, екрани «Адреси» й «Налаштування», планові/аварійні відключення."""
import asyncio
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta
from urllib.parse import quote

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from db import MAX_ADDRESSES
from schedule import TZ, render_days, schedule_text, times_hash
from toe_api import ToeApiError

from common import NIGHT_FROM, NIGHT_TO, api, db, kb_for, log, norm_house, safe_send


async def send_schedule(ctx: ContextTypes.DEFAULT_TYPE, sub, header: str = "",
                        photos: list | None = None, silent: bool = False) -> list:
    """Графік для адреси. photos — уже готові картинки (щоб не малювати їх для кожного заново)."""
    key = db.key_of(sub)
    days = db.get_days(key)
    now = datetime.now(TZ)
    text = (header + "\n\n" if header else "") + schedule_text(days, sub["address"] if sub["city_id"] else "", sub["grp"], now)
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
    """Коротка назва адреси для кнопки: 'Тернопіль, Степана Бандери 84' (або 'Черга 4.1' без адреси)."""
    if not sub["city_id"]:
        return f"Черга {sub['grp']}"
    city, _, rest = sub["address"].partition(", ")
    street = rest.rsplit(", буд.", 1)[0]
    street = re.sub(r"^(вул|просп|пров|бул|бульв|пл|наб)\.\s*", "", street)
    return f"{city}, {street} {sub['building']}"[:48]


async def refresh_addr(city_id: int, street_id: int, building: str, grp: str) -> list:
    """Тягне графік із сайту, зберігає. Повертає [(day, 'new'|'changed')] — що змінилося."""
    key = db.group_key(grp)
    if not city_id:  # черга без адреси — сайт однаково просить адресу, беремо будь-яку відому
        ref = db.ref_address(grp)
        if not ref:
            raise ToeApiError(f"немає жодної адреси, щоб запитати графік черги {grp}")
        city_id, street_id, building = ref
        fresh = await api.schedule(city_id, street_id, building, grp)
    else:
        fresh = await api.schedule(city_id, street_id, building, grp)
        ref = json.dumps([city_id, street_id, building], ensure_ascii=False)
        if db.meta_get("ref|" + grp) != ref:
            db.meta_set("ref|" + grp, ref)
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


# ---------- кнопки меню ----------
async def show_one(ctx: ContextTypes.DEFAULT_TYPE, sub) -> None:
    await ensure_addr(sub)
    await send_schedule(ctx, sub)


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
