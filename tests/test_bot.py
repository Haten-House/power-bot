"""Поведінка бота (bot.py): перевірка сайту, розсилка змін, нагадування, захист від повторів."""
import bot
from conftest import ADMIN, add_user, day_times, run

TODAY, TOMORROW = "2026-12-10", "2026-12-11"


def test_build_app_registers_handlers():
    app = bot.build_app()
    assert sum(len(h) for h in app.handlers.values()) > 20


def test_main_keyboard():
    add_user(ADMIN)
    add_user(2)
    assert bot.BTN_BROADCAST in str(bot.kb_for(ADMIN).to_dict())
    assert bot.BTN_BROADCAST not in str(bot.kb_for(2).to_dict())
    assert bot.kb_for(-100) is None  # у групах нижніх кнопок немає


def test_first_poll_is_silent_then_change_is_sent(clock, site, ctx, tg):
    add_user(2)
    site.days["4.1"] = {TODAY: day_times(off=[("14:00", "18:00")])}
    run(bot.poll_job(ctx))
    assert not [t for t in tg.texts(2)]  # перший запит лише запам'ятовує графік
    site.days["4.1"] = {TODAY: day_times(off=[("16:00", "20:00")])}
    run(bot.poll_job(ctx))
    texts = tg.texts(2)
    assert len(texts) == 1 and "Змінився графік на сьогодні" in texts[0]
    run(bot.poll_job(ctx))  # без змін — нічого нового
    assert len(tg.texts(2)) == 1


def test_tomorrow_schedule_goes_to_background(clock, site, ctx, tg):
    add_user(2)
    site.days["4.1"] = {TODAY: day_times()}

    async def go():
        await bot.poll_job(ctx)
        site.days["4.1"][TOMORROW] = day_times(off=[("08:00", "12:00")])
        await bot.poll_job(ctx)
        await bot._BACKLOG["task"]

    run(go())
    texts = tg.texts(2)
    assert len(texts) == 1 and "Опубліковано графік на завтра" in texts[0]


def test_reminders_once_and_on_time(clock, site, ctx, tg):
    add_user(2)
    site.days["4.1"] = {TODAY: day_times(off=[("14:00", "16:00"), ("20:00", "22:00")])}
    run(bot.poll_job(ctx))
    clock.set(2026, 12, 10, 13, 20)  # 40 хв до вимкнення — ще рано (за замовчуванням 30 хв)
    run(bot.remind_job(ctx))
    assert not tg.texts(2)
    clock.set(2026, 12, 10, 13, 30)
    run(bot.remind_job(ctx))
    run(bot.remind_job(ctx))
    texts = tg.texts(2)
    assert len(texts) == 1 and "Через 30 хв вимкнуть світло" in texts[0] and "з 14:00 до 16:00" in texts[0]
    clock.set(2026, 12, 10, 15, 30)
    run(bot.remind_job(ctx))
    assert "Через 30 хв увімкнуть світло" in tg.texts(2)[-1]
    clock.set(2026, 12, 10, 16, 2)
    run(bot.remind_job(ctx))
    last = tg.sent[-1]
    assert "світло вже мало з'явитися" in last["text"] and last.get("disable_notification")


def test_custom_remind_minutes(clock, site, ctx, tg):
    add_user(2)
    bot.db.set_setting(2, "remind_min", 15)
    site.days["4.1"] = {TODAY: day_times(off=[("14:00", "16:00")])}
    run(bot.poll_job(ctx))
    clock.set(2026, 12, 10, 13, 30)
    run(bot.remind_job(ctx))
    assert not tg.texts(2)
    clock.set(2026, 12, 10, 13, 45)
    run(bot.remind_job(ctx))
    assert "Через 15 хв" in tg.texts(2)[0]


def test_quiet_night_is_silent(clock, site, ctx, tg):
    add_user(2)
    site.days["4.1"] = {TODAY: day_times(off=[("23:00", "24:00")])}
    run(bot.poll_job(ctx))
    clock.set(2026, 12, 10, 22, 30)
    run(bot.remind_job(ctx))
    assert tg.sent and tg.sent[0].get("disable_notification") is True


def test_muted_user_gets_nothing(clock, site, ctx, tg):
    add_user(2)
    bot.db.set_active(2, False)
    site.days["4.1"] = {TODAY: day_times(off=[("14:00", "16:00")])}
    run(bot.poll_job(ctx))
    clock.set(2026, 12, 10, 13, 30)
    run(bot.remind_job(ctx))
    assert not tg.texts(2)


def test_blocked_user_is_deactivated(clock, site, ctx, tg):
    add_user(2)
    tg.blocked.add(2)
    site.days["4.1"] = {TODAY: day_times(off=[("14:00", "16:00")])}
    run(bot.poll_job(ctx))
    clock.set(2026, 12, 10, 13, 30)
    run(bot.remind_job(ctx))
    assert not bot.db.is_active(2)


def test_site_down_alerts_admin_once(clock, site, ctx, tg):
    add_user(2)
    site.days["4.1"] = {TODAY: day_times()}
    run(bot.poll_job(ctx))
    site.down = True
    for minute in (10, 20, 30, 40, 50):
        clock.set(2026, 12, 10, 12, minute)
        run(bot.poll_job(ctx))
    alerts = [t for t in tg.texts(ADMIN) if "не відповідає" in t]
    assert len(alerts) == 1
    site.down = False
    clock.set(2026, 12, 10, 13, 0)
    run(bot.poll_job(ctx))
    assert "знову відповідає" in tg.texts(ADMIN)[-1]


def test_schedule_button_uses_db_not_site(clock, site, ctx, tg):
    sub = add_user(2)
    site.days["4.1"] = {TODAY: day_times(off=[("14:00", "18:00")])}
    run(bot.poll_job(ctx))
    calls = site.calls
    run(bot.show_one(ctx, sub))
    run(bot.show_one(ctx, sub))
    assert site.calls == calls
    assert "Черга <b>4.1</b>" in tg.texts(2)[-1]
    assert tg.sent[-1].get("photo")  # друга картинка йде вже за file_id із кешу


def test_morning_summary(clock, site, ctx, tg):
    add_user(2)
    site.days["4.1"] = {TODAY: day_times(off=[("14:00", "18:00")])}
    run(bot.poll_job(ctx))
    clock.set(2026, 12, 10, 7, 5)
    run(bot.morning_job(ctx))
    run(bot.morning_job(ctx))
    morning = [t for t in tg.texts(2) if "Доброго ранку" in t]
    assert len(morning) == 1 and "14:00–18:00" in morning[0]


def test_settings_view_marks_choice():
    add_user(2)
    bot.db.set_setting(2, "remind_min", 60)
    text, kb = bot.settings_view(2)
    assert "за <b>60 хв</b>" in text
    assert "🔔 60 хв ✓" in str(kb.to_dict())


def test_addresses_view():
    add_user(2)
    text, kb = bot.addresses_view(2, "toe_grafik_bot")
    data = str(kb.to_dict())
    assert "Ваші адреси" in text and "Степана Бандери 84" in data and "➕ Додати адресу" in data


def test_site_down_note_in_schedule(clock, site, ctx, tg):
    sub = add_user(2)
    site.days["4.1"] = {TODAY: day_times(off=[("14:00", "18:00")])}
    run(bot.poll_job(ctx))  # 12:00 — сайт працює
    site.down = True
    clock.set(2026, 12, 10, 12, 10)
    run(bot.poll_job(ctx))  # 12:10 — перша невдача
    clock.set(2026, 12, 10, 12, 20)
    run(bot.show_one(ctx, sub))
    assert "не відповідає" not in tg.texts(2)[-1]  # 10 хв — ще не страшно, людей не лякаємо
    clock.set(2026, 12, 10, 12, 30)
    run(bot.show_one(ctx, sub))
    assert "Сайт обленерго не відповідає з 12:10, тож графік показано станом на 12:00" in tg.texts(2)[-1]
    site.down = False
    clock.set(2026, 12, 10, 12, 40)
    run(bot.poll_job(ctx))
    run(bot.show_one(ctx, sub))
    assert "не відповідає" not in tg.texts(2)[-1]


def test_site_down_note_in_morning(clock, site, ctx, tg):
    add_user(2)
    site.days["4.1"] = {TODAY: day_times()}
    clock.set(2026, 12, 10, 6, 0)
    run(bot.poll_job(ctx))
    site.down = True
    clock.set(2026, 12, 10, 6, 10)
    run(bot.poll_job(ctx))
    clock.set(2026, 12, 10, 7, 5)
    run(bot.morning_job(ctx))
    assert "Сайт обленерго не відповідає з 06:10" in tg.texts(2)[-1]


def test_server_mode_main(monkeypatch):
    """Режим сервера (Docker): дві фонові задачі й збереження діалогів поруч із базою."""
    from telegram.ext import Application
    seen = {}

    def fake_polling(self, **kw):
        seen["jobs"] = len(self.job_queue.scheduler.get_jobs())
        seen["pickle"] = str(self.persistence.filepath)

    monkeypatch.setattr(Application, "run_polling", fake_polling)
    bot.main()
    assert seen["jobs"] == 2
    assert seen["pickle"].endswith("conversations.pickle")
