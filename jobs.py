"""Фонові завдання: перевірка сайту, розсилка змін графіка, нагадування, ранкове зведення."""
import asyncio
import html
import json
from collections import defaultdict
from datetime import datetime, timedelta

from telegram.ext import ContextTypes

from schedule import (MAYBE, OFF, TZ, day_title, fmt_dur, fmt_range, intervals, minutes_between,
                      render_days)
from toe_api import ToeApiError

from common import REMIND_SLACK_MIN, _SEND_GAP, alert_admin, api, db, log, quiet_for, safe_send
from views import (PLANNED_EVERY_MIN, REMIND_CHOICES, SITE_DOWN_ALERT_MIN, _ev_range, events_lines,
                   refresh_addr, send_schedule, short_label, site_down_note, sub_events, update_live_counter)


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
        u0 = next((u for u in users if u["city_id"]), users[0])  # справжня адреса, якщо є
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
            block = [f"📍 <b>{html.escape(short_label(sub))}</b> (черга {html.escape(sub['grp'])})"
                     if sub["city_id"] else f"⚡ <b>Черга {html.escape(sub['grp'])}</b>"]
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
            addr = (f"📍 {html.escape(u['address'])} (черга {html.escape(u['grp'])})" if u["city_id"]
                    else f"⚡ Черга {html.escape(u['grp'])}")
            # хвилини рахуємо в момент відправки — при великій розсилці вони різні для різних людей
            mins = max(1, round((at - datetime.now(TZ)).total_seconds() / 60)) if at else 0
            await safe_send(ctx, u["chat_id"], f"{text.replace('{MINS}', str(mins))}\n\n{addr}",
                            silent=silent or quiet_for(u["chat_id"]))
