"""Розбір графіка (48 півгодинних слотів на добу), тексти повідомлень і картинка."""
import hashlib
import html
import io
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Kyiv")

ON, OFF, MAYBE = "0", "1", "10"
SLOT_KEYS = [f"{h:02d}:{m:02d}" for h in range(24) for m in (0, 30)]
WEEKDAYS = ["понеділок", "вівторок", "середа", "четвер", "пʼятниця", "субота", "неділя"]


def norm_slots(times: dict) -> list:
    """{'00:00': '1', ...} -> список із 48 статусів."""
    out = []
    for k in SLOT_KEYS:
        v = times.get(k)
        if v is None:  # інколи ключі бувають без нуля попереду
            h, m = k.split(":")
            v = times.get(f"{int(h)}:{m}")
        out.append(ON if v is None else str(v).strip())
    return out


def times_hash(times: dict) -> str:
    return hashlib.sha1(json.dumps(norm_slots(times)).encode()).hexdigest()


def day_start(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(tzinfo=TZ)


def intervals(days: dict, status: str = OFF) -> list:
    """days = {'YYYY-MM-DD': times}. Суміжні слоти зливаються, навіть через північ."""
    res = []
    for day in sorted(days):
        base = day_start(day)
        for i, s in enumerate(norm_slots(days[day])):
            if s != status:
                continue
            st = base + timedelta(minutes=30 * i)
            en = st + timedelta(minutes=30)
            if res and res[-1][1] == st:
                res[-1] = (res[-1][0], en)
            else:
                res.append((st, en))
    return res


def fmt_dur(minutes: int) -> str:
    h, m = divmod(int(minutes), 60)
    if h and m:
        return f"{h} год {m} хв"
    if h:
        return f"{h} год"
    return f"{m} хв"


def minutes_between(a: datetime, b: datetime) -> int:
    return int((b - a).total_seconds() // 60)


def fmt_range(st: datetime, en: datetime) -> str:
    """'з 14:00 до 18:00'; північ показуємо як 24:00; перехід через добу позначаємо."""
    s = st.strftime("%H:%M")
    if en.hour == 0 and en.minute == 0 and en.date() == st.date() + timedelta(days=1):
        e = "24:00"
    else:
        e = en.strftime("%H:%M")
        if en.date() != st.date():
            e += f" ({en.strftime('%d.%m')})"
    return f"з {s} до {e}"


def day_title(day: str, today: date) -> str:
    d = date.fromisoformat(day)
    if d == today:
        word = "сьогодні"
    elif d == today + timedelta(days=1):
        word = "завтра"
    else:
        word = WEEKDAYS[d.weekday()]
    return f"{word}, {d.strftime('%d.%m')}"


def day_text(day: str, times: dict, today: date) -> str:
    offs = intervals({day: times}, OFF)
    maybes = intervals({day: times}, MAYBE)
    total = sum(minutes_between(a, b) for a, b in offs)
    lines = [f"📅 <b>{html.escape(day_title(day, today))}</b>"]
    if not offs and not maybes:
        lines.append("🟢 Відключень не заплановано")
        return "\n".join(lines)
    for a, b in offs:
        lines.append(f"🔴 {fmt_range(a, b)} — {fmt_dur(minutes_between(a, b))}")
    for a, b in maybes:
        lines.append(f"🟡 можливо {fmt_range(a, b)} — {fmt_dur(minutes_between(a, b))}")
    lines.append(f"⏱ Загалом без світла: <b>{fmt_dur(total)}</b>")
    return "\n".join(lines)


def _at(t: datetime, now: datetime) -> str:
    """'о 16:30', 'завтра о 02:00' або 'о 02:00 (10.12)'."""
    hm = t.strftime("%H:%M")
    if t.date() == now.date():
        return f"о {hm}"
    if t.date() == now.date() + timedelta(days=1):
        return f"завтра о {hm}"
    return f"о {hm} ({t.strftime('%d.%m')})"


def _left(t: datetime, now: datetime) -> str:
    mins = max(1, -(-int((t - now).total_seconds()) // 60))  # округлення вгору
    return fmt_dur(mins)


def status_text(days: dict, now: datetime) -> str:
    """Чи є зараз світло і скільки лишилося до вимкнення / увімкнення."""
    offs = intervals(days, OFF)
    maybes = intervals(days, MAYBE)
    cur = next(((a, b) for a, b in offs if a <= now < b), None)
    if cur:
        a, b = cur
        line = f"🔴 <b>Зараз світла немає</b>\n💡 Увімкнуть через <b>{_left(b, now)}</b> ({_at(b, now)})"
        late = next((y for x, y in maybes if x == b), None)
        if late:
            line += f"\n🟡 можливо лише {_at(late, now)}"
        return line
    line = "🟢 <b>Зараз світло є</b>"
    if any(x <= now < y for x, y in maybes):
        line += " (але зараз можливе відключення)"
    nxt = next(((a, b) for a, b in offs if a > now), None)
    if not nxt:
        return line + "\n✅ Відключень за графіком більше немає"
    a, b = nxt
    if b.hour == 0 and b.minute == 0 and b.date() == a.date() + timedelta(days=1):
        till = "24:00"
    else:
        till = b.strftime("%H:%M") + (" наступного дня" if b.date() != a.date() else "")
    line += f"\n⚠️ Вимкнуть через <b>{_left(a, now)}</b> ({_at(a, now)}), до {till}"
    early = next((x for x, y in maybes if y == a and x > now), None)
    if early:
        line += f"\n🟡 можливо вже {_at(early, now)}"
    return line


def schedule_text(days: dict, address: str, group: str, now: datetime) -> str:
    today = now.date()
    head = f"⚡ Черга <b>{html.escape(group)}</b>"
    parts = [f"📍 {html.escape(address)}\n{head}" if address else head]
    shown = [d for d in sorted(days) if date.fromisoformat(d) >= today]
    if not shown:
        parts.append("ℹ️ На сайті обленерго поки немає графіка для вашої черги.")
        return "\n\n".join(parts)
    parts.append(status_text(days, now))
    totals = []
    for d in shown:
        total = sum(minutes_between(a, b) for a, b in intervals({d: days[d]}, OFF))
        totals.append(f"⏱ Без світла {day_title(d, today).split(',')[0]}: <b>{fmt_dur(total) if total else '0 год'}</b>")
    if str(today + timedelta(days=1)) not in days:
        totals.append("<i>Графік на завтра ще не опубліковано.</i>")
    parts.append("\n".join(totals))
    return "\n\n".join(parts)


# ---------- картинка у стилі сайту poweron.toe.com.ua ----------
_NAVY = (32, 22, 82)
_GRAY = (179, 179, 179)
_BORDER = (138, 138, 138)
_YELLOW = (255, 224, 27)
_TEXT = (17, 17, 17)
_MUTED = (130, 130, 130)
# блискавка в одиничному квадраті
_BOLT = [(0.58, 0.0), (0.12, 0.58), (0.44, 0.58), (0.30, 1.0), (0.88, 0.38), (0.56, 0.38), (0.76, 0.0)]


def _font(bold: bool, size: int):
    import os

    from PIL import ImageFont

    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    try:
        import matplotlib

        return ImageFont.truetype(os.path.join(matplotlib.get_data_path(), "fonts", "ttf", name), size)
    except Exception:
        for path in (f"/usr/share/fonts/truetype/dejavu/{name}", "C:/Windows/Fonts/arialbd.ttf"
                     if bold else "C:/Windows/Fonts/arial.ttf"):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
        return ImageFont.load_default()


def _bolt(draw, cx: float, cy: float, h: float, color) -> None:
    w = h * 0.7
    pts = [(cx - w / 2 + x * w, cy - h / 2 + y * h) for x, y in _BOLT]
    draw.polygon(pts, fill=color)


def _center_text(draw, cx: float, y: float, text: str, font, fill) -> None:
    w = draw.textlength(text, font=font)
    draw.text((cx - w / 2, y), text, font=font, fill=fill)


def _fmt_created(created: str) -> str:
    """'2026-12-08T11:45:12Z' -> '08.12.2026 11:45:12' (як показує сайт)."""
    if len(created) < 19:
        return ""
    d, t = created[:10], created[11:19]
    return f"{d[8:10]}.{d[5:7]}.{d[:4]} {t}"


def render_day(day: str, times: dict, group: str, created: str = "") -> bytes:
    """Одна картка: сітка 4×6 по годинах, як на сайті обленерго."""
    from PIL import Image, ImageDraw

    k = 2  # малюємо вдвічі більше і зменшуємо — для згладжування
    W, pad = 820 * k, 40 * k
    cols, cell_w, cell_h = 4, 160 * k, 78 * k
    gap_x = (W - 2 * pad - cols * cell_w) // (cols - 1)
    label_h, row_h = 82 * k, 200 * k
    top = 190 * k
    H = top + 6 * row_h + 20 * k

    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    f_title, f_sub, f_time = _font(True, 40 * k), _font(False, 24 * k), _font(False, 31 * k)

    dd = date.fromisoformat(day)
    d.text((pad, 34 * k), f"{dd.strftime('%d.%m.%Y')}   Черга {group}", font=f_title, fill=_TEXT)
    sub = _fmt_created(created)
    if sub:
        d.text((pad, 92 * k), f"Інформація станом на: {sub}", font=f_sub, fill=_MUTED)
    offs = intervals({day: times}, OFF)
    maybes = intervals({day: times}, MAYBE)
    total = sum(minutes_between(a, b) for a, b in offs)
    summary = f"Без світла: {fmt_dur(total)}" if total else "Відключень не заплановано"
    if maybes:
        summary += f"  (+ можливо {fmt_dur(sum(minutes_between(a, b) for a, b in maybes))})"
    d.text((pad, (130 if sub else 92) * k), summary, font=f_sub, fill=_NAVY if total else (40, 140, 60))

    slots = norm_slots(times)
    color = {ON: (255, 255, 255), OFF: _NAVY, MAYBE: _GRAY}
    for h in range(24):
        r, c = divmod(h, cols)
        x = pad + c * (cell_w + gap_x)
        y = top + r * row_h
        cx = x + cell_w / 2
        _center_text(d, cx, y, f"{h:02d} : 00", f_time, _TEXT)
        _center_text(d, cx, y + 38 * k, "23 : 59" if h == 23 else f"{h + 1:02d} : 00", f_time, _TEXT)
        by = y + label_h
        a, b = slots[2 * h], slots[2 * h + 1]
        half = cell_w // 2
        d.rectangle([x, by, x + half, by + cell_h], fill=color.get(a, _GRAY))
        d.rectangle([x + half, by, x + cell_w, by + cell_h], fill=color.get(b, _GRAY))
        d.rectangle([x, by, x + cell_w, by + cell_h], outline=_BORDER, width=2 * k)
        cy = by + cell_h / 2
        if a == b == ON:
            _bolt(d, cx, cy, 50 * k, _YELLOW)
        elif a == b == OFF:
            _bolt(d, cx, cy, 50 * k, _GRAY)
            d.line([(cx - 15 * k, cy - 20 * k), (cx + 15 * k, cy + 20 * k)], fill=_NAVY, width=7 * k)
            d.line([(cx - 15 * k, cy - 20 * k), (cx + 15 * k, cy + 20 * k)], fill=_GRAY, width=3 * k)

    img = img.resize((W // k, H // k), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_days(days: dict, group: str, now: datetime, created: dict | None = None) -> list:
    """Картинки на сьогодні й завтра (лише ті дні, що опубліковані)."""
    created = created or {}
    today = now.date()
    shown = [d for d in sorted(days) if date.fromisoformat(d) >= today]
    return [render_day(d, days[d], group, created.get(d, "")) for d in shown]
