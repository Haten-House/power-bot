"""Режим GitHub Actions (run_once.py): перевірки на старті."""
import bot
import run_once
from conftest import ADMIN, run


def test_gap_alert(clock, tg):
    bot.db.meta_set("heartbeat", "2026-12-10T11:00:00+02:00")
    run(run_once.startup_checks(tg))  # годину не працював — власник має дізнатися
    assert "Бот не працював" in tg.texts(ADMIN)[0]


def test_no_alert_after_short_pause(clock, tg):
    bot.db.meta_set("heartbeat", "2026-12-10T11:58:00+02:00")
    run(run_once.startup_checks(tg))
    assert not tg.texts(ADMIN)


def test_guarded_reports_error(tg):
    async def boom():
        raise ValueError("щось зламалось")

    run(run_once.guarded(boom(), "poll_job", tg))
    assert "щось зламалось" in tg.texts(ADMIN)[0]
