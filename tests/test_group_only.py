"""Черга без адреси: людина не хоче вводити адресу й одразу обирає свою чергу."""
import bot
from conftest import add_user, day_times, run
from test_handlers import Chat

TODAY = "2026-12-10"


def add_group_only(chat_id: int, grp: str = "4.1"):
    bot.db.register(chat_id, "2026-12-10")
    sid, why = bot.db.add_sub(chat_id, 0, 0, "", grp, bot.GROUP_ONLY_ADDRESS)
    assert not why
    return bot.db.sub(chat_id, sid)


def test_pick_group_instead_of_address(clock, site, tg):
    site.days["4.1"] = {TODAY: day_times(off=[("14:00", "18:00")])}
    add_user(5, grp="4.1")  # хтось уже ввів адресу цієї черги — через неї бот і бере графік із сайту
    c = Chat(tg)
    assert c.say(bot.start, "/start") == bot.CITY
    assert "bygrp" in str(c.last_kb.to_dict())
    assert c.tap(bot.pick_group, "bygrp") == bot.CITY
    kb = str(c.last_kb.to_dict())
    assert "grp:1.1" in kb and "grp:6.2" in kb and "byaddr" in kb
    assert c.tap(bot.picked_group, "grp:4.1") == bot.ConversationHandler.END
    subs = bot.db.subs(2)
    assert len(subs) == 1 and subs[0]["grp"] == "4.1" and subs[0]["city_id"] == 0
    texts = tg.texts(2)
    assert "Додано чергу <b>4.1</b>" in texts[0]
    assert "Зараз світло є" in texts[-1] and bot.GROUP_ONLY_ADDRESS not in texts[-1]


def test_unknown_group_is_rejected(clock, site, tg):
    c = Chat(tg)
    c.say(bot.start, "/start")
    assert c.tap(bot.picked_group, "grp:99.9") == bot.CITY
    assert not bot.db.subs(2)


def test_back_to_address(clock, site, tg):
    c = Chat(tg)
    c.say(bot.start, "/start")
    c.tap(bot.pick_group, "bygrp")
    assert c.tap(bot.back_to_address, "byaddr") == bot.CITY
    assert "населеного пункту" in c.edits[-1]
    assert c.say(bot.got_city, "Тернопіль") == bot.CITY  # далі звичайне введення адреси


def test_same_group_twice_is_dup_but_other_group_ok(clock, site, tg):
    add_group_only(2, "4.1")
    assert bot.db.add_sub(2, 0, 0, "", "4.1", bot.GROUP_ONLY_ADDRESS)[1] == "dup"
    assert bot.db.add_sub(2, 0, 0, "", "2.2", bot.GROUP_ONLY_ADDRESS)[1] == ""


def test_group_only_uses_known_address_for_site(clock, site, ctx, tg, monkeypatch):
    calls = []
    real = site.schedule

    async def spy(city_id, street_id, building, group):
        calls.append((city_id, street_id, building, group))
        return await real(city_id, street_id, building, group)

    monkeypatch.setattr(site, "schedule", spy)
    site.days["4.1"] = {TODAY: day_times(off=[("14:00", "16:00")])}
    real_sub = add_user(5, grp="4.1")
    add_group_only(2, "4.1")
    run(bot.poll_job(ctx))
    assert calls == [(1, 20, "84", "4.1")]
    # людина з адресою видалила її — бот пам'ятає адресу, через яку брав графік черги
    bot.db.delete_sub(5, real_sub["id"])
    calls.clear()
    run(bot.poll_job(ctx))
    assert calls == [(1, 20, "84", "4.1")]


def test_group_only_without_any_address_does_not_crash(clock, site, ctx, tg):
    add_group_only(2, "4.1")
    run(bot.poll_job(ctx))  # жодної адреси в базі — запитати сайт нема як, але бот не падає
    run(bot.show_schedule(Chat(tg)._update(text="📅 Графік"), ctx))
    assert "Черга <b>4.1</b>" in tg.texts(2)[-1]


def test_group_only_reminders_and_morning(clock, site, ctx, tg):
    add_user(5, grp="4.1")
    add_group_only(2, "4.1")
    site.days["4.1"] = {TODAY: day_times(off=[("14:00", "16:00")])}
    run(bot.poll_job(ctx))
    clock.set(2026, 12, 10, 13, 30)
    run(bot.remind_job(ctx))
    t = tg.texts(2)[-1]
    assert "Через 30 хв вимкнуть світло" in t and "⚡ Черга 4.1" in t and "📍" not in t
    tg.sent.clear()
    clock.set(2026, 12, 10, 7, 10)
    run(bot.morning_job(ctx))
    m = tg.texts(2)[-1]
    assert "Доброго ранку" in m and "<b>Черга 4.1</b>" in m


def test_group_only_skips_planned_events(clock, site, ctx, tg, monkeypatch):
    streets = []

    async def planned(city_id, street_id, days=7):
        streets.append((city_id, street_id))
        return []

    monkeypatch.setattr(site, "planned", planned)
    add_group_only(2, "4.1")
    run(bot.events_job(ctx))
    assert streets == []  # без адреси вулиці немає — сайт про планові роботи не питаємо


def test_addresses_view_shows_group_label():
    add_group_only(2, "3.2")
    text, kb = bot.addresses_view(2)
    assert "Черга 3.2" in str(kb.to_dict())


def test_address_not_found_offers_group(clock, site, tg):
    """Адресу не знайдено в базі обленерго — бот каже про це й пропонує обрати чергу."""
    site.days["4.1"] = {TODAY: day_times()}
    add_user(5, grp="4.1")
    c = Chat(tg)
    c.say(bot.start, "/start")
    assert c.say(bot.got_city, "Львів") == bot.CITY
    assert "Нічого не знайдено" in c.replies[-1] and "bygrp" in str(c.last_kb.to_dict())
    c.say(bot.got_city, "Тернопіль")
    c.tap(bot.picked_city, "city:0")
    assert c.say(bot.got_street, "Неіснуюча") == bot.STREET
    assert "вулиці не знайдено" in c.replies[-1] and "bygrp" in str(c.last_kb.to_dict())
    c.say(bot.got_street, "Бандери")
    c.tap(bot.picked_street, "street:0")
    assert c.say(bot.got_house, "777") == bot.HOUSE
    assert "Такого будинку немає" in c.replies[-1] and "bygrp" in str(c.last_kb.to_dict())
    # людина натискає кнопку просто з кроку «будинок» і обирає чергу
    c.tap(bot.pick_group, "bygrp")
    assert c.tap(bot.picked_group, "grp:4.1") == bot.ConversationHandler.END
    assert [(s["grp"], s["city_id"]) for s in bot.db.subs(2)] == [("4.1", 0)]


def test_group_buttons_work_on_every_address_step():
    app = bot.build_app()
    conv = next(h for g in app.handlers.values() for h in g if isinstance(h, bot.ConversationHandler)
                and h.name == "address")
    for state in (bot.CITY, bot.STREET, bot.HOUSE):
        patterns = [getattr(h, "pattern", None) for h in conv.states[state]]
        assert any(p and p.match("bygrp") for p in patterns)
        assert any(p and p.match("grp:4.1") for p in patterns)
