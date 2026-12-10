"""Розбір графіка, тексти й картинка (schedule.py)."""
from conftest import day_times, kyiv
from schedule import (MAYBE, OFF, fmt_dur, fmt_range, intervals, norm_slots, render_days, schedule_text,
                      status_text, times_hash)


def test_norm_slots_keys_without_leading_zero():
    slots = norm_slots({"9:00": "1", "09:30": "1"})
    assert len(slots) == 48
    assert slots[18] == "1" and slots[19] == "1" and slots[20] == "0"


def test_intervals_merge_across_midnight():
    days = {"2026-12-10": day_times(off=[("22:00", "24:00")]),
            "2026-12-11": day_times(off=[("00:00", "02:00")])}
    assert intervals(days, OFF) == [(kyiv(2026, 12, 10, 22), kyiv(2026, 12, 11, 2))]


def test_maybe_slots_separate():
    days = {"2026-12-10": day_times(off=[("14:00", "16:00")], maybe=[("13:30", "14:00")])}
    assert intervals(days, MAYBE) == [(kyiv(2026, 12, 10, 13, 30), kyiv(2026, 12, 10, 14))]


def test_formatting():
    assert fmt_dur(150) == "2 год 30 хв"
    assert fmt_dur(60) == "1 год"
    assert fmt_dur(30) == "30 хв"
    assert fmt_range(kyiv(2026, 12, 10, 20), kyiv(2026, 12, 11, 0)) == "з 20:00 до 24:00"
    assert fmt_range(kyiv(2026, 12, 10, 22), kyiv(2026, 12, 11, 2)) == "з 22:00 до 02:00 (11.12)"


def test_hash_ignores_key_format():
    assert times_hash({"9:00": "1"}) == times_hash({"09:00": "1"})
    assert times_hash({"09:00": "1"}) != times_hash({"09:00": "0"})


def test_status_light_on_and_off():
    days = {"2026-12-10": day_times(off=[("14:00", "18:00")])}
    on = status_text(days, kyiv(2026, 12, 10, 12, 0))
    assert "Зараз світло є" in on and "Вимкнуть через <b>2 год</b>" in on
    off = status_text(days, kyiv(2026, 12, 10, 15, 0))
    assert "Зараз світла немає" in off and "Увімкнуть через <b>3 год</b>" in off


def test_schedule_text_without_data():
    t = schedule_text({}, "Тернопіль, вул. Тест, буд. 1", "4.1", kyiv(2026, 12, 10, 12))
    assert "поки немає графіка" in t


def test_schedule_text_tomorrow_missing():
    days = {"2026-12-10": day_times(off=[("14:00", "18:00")])}
    t = schedule_text(days, "Тернопіль", "4.1", kyiv(2026, 12, 10, 12))
    assert "Без світла сьогодні: <b>4 год</b>" in t
    assert "Графік на завтра ще не опубліковано" in t


def test_render_png():
    days = {"2026-12-10": day_times(off=[("14:00", "18:00")]), "2026-12-11": day_times()}
    pics = render_days(days, "4.1", kyiv(2026, 12, 10, 12), {})
    assert pics and all(p[:8] == b"\x89PNG\r\n\x1a\n" for p in pics)
