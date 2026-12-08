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


def schedule_text(days: dict, address: str, group: str, now: datetime) -> str:
    today = now.date()
    parts = [f"📍 {html.escape(address)}\n⚡ Черга <b>{html.escape(group)}</b>"]
    shown = [d for d in sorted(days) if date.fromisoformat(d) >= today]
    if not shown:
        parts.append("ℹ️ На сайті обленерго поки немає графіка для вашої черги.")
    for d in shown:
        parts.append(day_text(d, days[d], today))
    if shown and str(today + timedelta(days=1)) not in days:
        parts.append("<i>Графік на завтра ще не опубліковано.</i>")
    return "\n\n".join(parts)


def render_png(days: dict, address: str, group: str, now: datetime) -> bytes:
    """Картинка: смужка доби на кожен день (зелене/червоне/жовте)."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Patch

    today = now.date()
    shown = [d for d in sorted(days) if date.fromisoformat(d) >= today] or [str(today)]
    colors = {ON: "#3fb950", OFF: "#e5534b", MAYBE: "#e3b341"}

    fig, axes = plt.subplots(len(shown), 1, figsize=(10, 1.55 * len(shown) + 1.0), squeeze=False)
    fig.suptitle(f"{address}  •  черга {group}", fontsize=12, fontweight="bold", y=0.99)
    for ax, d in zip(axes[:, 0], shown):
        slots = norm_slots(days.get(d, {}))
        for i, s in enumerate(slots):
            ax.barh(0, 0.5, left=i * 0.5, height=0.8, color=colors.get(s, "#8b949e"),
                    edgecolor="white", linewidth=0.6)
        if date.fromisoformat(d) == today:
            x = now.hour + now.minute / 60
            ax.axvline(x, color="black", linewidth=2)
        total = sum(minutes_between(a, b) for a, b in intervals({d: days.get(d, {})}, OFF))
        ax.set_title(f"{day_title(d, today)}   —   без світла {fmt_dur(total) if total else '0 год'}",
                     fontsize=11, loc="left")
        ax.set_xlim(0, 24)
        ax.set_ylim(-0.5, 0.5)
        ax.set_yticks([])
        ax.set_xticks(range(0, 25, 2))
        ax.set_xticklabels([f"{h:02d}" for h in range(0, 25, 2)], fontsize=9)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
    fig.legend(
        handles=[Patch(color=colors[ON], label="світло є"),
                 Patch(color=colors[OFF], label="відключення"),
                 Patch(color=colors[MAYBE], label="можливе")],
        loc="lower center", ncol=3, frameon=False, fontsize=9,
    )
    fig.tight_layout(rect=(0, 0.07, 1, 0.95))
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=130)
    plt.close(fig)
    return buf.getvalue()
