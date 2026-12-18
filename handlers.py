"""Обробники повідомлень і кнопок: введення адреси, меню, налаштування, оголошення, групи."""
import asyncio
import html
import re
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import ContextTypes, ConversationHandler

from db import GROUP_ONLY_ADDRESS, MAX_ADDRESSES
from schedule import TZ
from toe_api import ToeApiError, not_in_schedule, resolve_group

from common import (BTN_ADDRESS, BTN_BROADCAST, BTN_MUTE, BTN_SCHEDULE, CITY, HOUSE, MAX_BUTTONS, OLD_ADDRESS,
                    OLD_MUTE, SETTINGS_TEXTS, STREET, _throttle, alert_admin, api, db, kb_for, keyboard, log,
                    norm, norm_house, otg_name, quiet_for, safe_send, tokens)
from views import (REMIND_CHOICES, WAKE_CHOICES, addresses_view, ensure_addr, send_schedule, settings_view,
                   share_button, short_label, show_one, update_live_counter)


# ---------- реєстрація адреси ----------
# Черги Тернопільобленерго (з підчергами). Адресу можна не вводити, а одразу обрати чергу.
GROUPS = tuple(f"{q}.{p}" for q in range(1, 7) for p in (1, 2))


def by_group_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⚡ Знаю свою чергу, без адреси", callback_data="bygrp")]])


# Підказка, коли адресу не вдалося знайти в базі обленерго.
OR_GROUP = "\n\nАбо, якщо знаєте свою чергу, оберіть її без адреси 👇"


def known_groups() -> list:
    extra = {r["grp"] for r in db.c.execute("SELECT DISTINCT grp FROM subs")} - set(GROUPS)
    return list(GROUPS) + sorted(g for g in extra if re.fullmatch(r"\d{1,2}(\.\d{1,2})?", g))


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
        "🏙 Напишіть назву вашого населеного пункту (напр. <b>Тернопіль</b>):\n\n"
        "<i>Не хочете вводити адресу? Якщо знаєте свою чергу, натисніть кнопку нижче.</i>",
        parse_mode=ParseMode.HTML, reply_markup=by_group_kb(),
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
        await update.message.reply_text("Нічого не знайдено 🤔 Перевірте назву й напишіть ще раз." + OR_GROUP,
                                        reply_markup=by_group_kb())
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
                                  "Напишіть іншу назву." + OR_GROUP, reply_markup=by_group_kb())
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
        await update.message.reply_text("Такої вулиці не знайдено. Спробуйте коротше або інакше." + OR_GROUP,
                                        reply_markup=by_group_kb())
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
                                  "Напишіть іншу вулицю." + OR_GROUP, reply_markup=by_group_kb())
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
                                        "Перевірте номер і напишіть ще раз." + OR_GROUP,
                                        reply_markup=by_group_kb())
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
    return await save_sub(ctx, chat_id, target, city["id"], street["id"], building, grp, address)


async def pick_group(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """«⚡ Знаю свою чергу» — показуємо кнопки з чергами замість введення адреси."""
    q = update.callback_query
    await q.answer()
    groups = known_groups()
    rows = [[InlineKeyboardButton(f"⚡ {g}", callback_data=f"grp:{g}") for g in groups[i:i + 4]]
            for i in range(0, len(groups), 4)]
    rows.append([InlineKeyboardButton("↩️ Краще ввести адресу", callback_data="byaddr")])
    await q.edit_message_text(
        "⚡ <b>Оберіть свою чергу</b>\n\n"
        "Свою чергу (напр. 4.1) можна подивитися на сайті poweron.toe.com.ua або спитати в чаті будинку.\n"
        "Без адреси я надсилатиму графік і нагадування для черги, але не знатиму про планові "
        "й аварійні відключення саме на вашому будинку.",
        parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))
    return CITY


async def back_to_address(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    await q.edit_message_text("🏙 Напишіть назву населеного пункту (напр. <b>Тернопіль</b>) або /cancel:",
                              parse_mode=ParseMode.HTML, reply_markup=by_group_kb())
    return CITY


async def picked_group(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    grp = q.data.split(":", 1)[1]
    if grp not in known_groups():
        await q.answer("Такої черги немає", show_alert=True)
        return CITY
    await q.answer()
    await q.edit_message_text(f"⚡ Черга {grp}")
    chat_id = update.effective_chat.id
    target = ctx.user_data.get("target") or chat_id
    return await save_sub(ctx, chat_id, target, 0, 0, "", grp, GROUP_ONLY_ADDRESS)


async def save_sub(ctx, chat_id: int, target: int, city_id: int, street_id: int, building: str, grp: str,
                   address: str) -> int:
    sub_id, why = db.add_sub(target, city_id, street_id, building, grp, address)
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
        await ctx.bot.send_message(chat_id, "ℹ️ Ця адреса вже є у вашому списку." if city_id else
                                   "ℹ️ Ця черга вже є у вашому списку.", reply_markup=kb)
    elif not city_id:
        await ctx.bot.send_message(
            chat_id,
            f"✅ Додано чергу <b>{html.escape(grp)}</b> (без адреси)\n\n"
            f"Нагадаю за {db.settings(chat_id)['remind_min']} хв до вимкнення та увімкнення і повідомлю, "
            "якщо графік зміниться.\n"
            "Про планові й аварійні відключення на конкретному будинку без адреси дізнатися не вийде. "
            "Якщо захочете, адресу можна додати будь-коли в «🏠 Адреси».\n"
            "Час нагадувань і тиху ніч можна змінити кнопкою ⚙️ внизу.",
            parse_mode=ParseMode.HTML, reply_markup=kb,
        )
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


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("Помилка обробки", exc_info=ctx.error)
    err = ctx.error
    await alert_admin(ctx.bot, "⚠️ <b>Помилка в боті</b> під час відповіді користувачу:\n"
                               f"<code>{html.escape(type(err).__name__ + ': ' + str(err))[:300]}</code>",
                      key="err_handler", every_min=60)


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
                                        "(напр. <b>Тернопіль</b>) або /cancel:", parse_mode=ParseMode.HTML,
                               reply_markup=by_group_kb())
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
    where = f"📍 {html.escape(address)}\n" if address != GROUP_ONLY_ADDRESS else ""
    what = "планові й аварійні відключення" if where else "без адреси — без планових і аварійних відключень"
    await ctx.bot.send_message(
        chat_id, f"✅ {'Адресу' if where else 'Чергу'} групи збережено:\n{where}⚡ Черга <b>{html.escape(grp)}</b>\n\n"
                 "Зараз надішлю туди графік. Далі писатиму в групу нагадування за 30 хв, зміни графіка, "
                 f"{what} (вночі — без звуку).",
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
                                        "(або /cancel) чи оберіть лише чергу:", reply_markup=by_group_kb())
    return CITY
