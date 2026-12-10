"""Діалоги з людиною: введення адреси, кнопки «Адреси» й «Налаштування», команди."""
from types import SimpleNamespace

import bot
from conftest import add_user, day_times, run


class Chat:
    """Імітує одну людину в приватному чаті."""

    def __init__(self, tg, chat_id=2):
        self.tg, self.chat_id = tg, chat_id
        self.ctx = SimpleNamespace(bot=tg, user_data={}, args=[])
        self.replies: list[str] = []
        self.edits: list[str] = []

    def _update(self, text=None, data=None):
        chat = SimpleNamespace(id=self.chat_id, type="private")
        user = SimpleNamespace(id=self.chat_id)

        async def reply_text(t, **kw):
            self.replies.append(t)
            self.last_kb = kw.get("reply_markup")

        async def answer(*a, **kw):
            pass

        async def edit_message_text(t, **kw):
            self.edits.append(t)
            self.last_kb = kw.get("reply_markup")

        msg = SimpleNamespace(text=text, reply_text=reply_text, chat=chat) if text is not None else None
        q = SimpleNamespace(data=data, answer=answer, edit_message_text=edit_message_text, message=msg) \
            if data is not None else None
        return SimpleNamespace(message=msg, callback_query=q, effective_chat=chat, effective_user=user)

    def say(self, handler, text):
        return run(handler(self._update(text=text), self.ctx))

    def tap(self, handler, data):
        return run(handler(self._update(data=data), self.ctx))


def test_full_address_registration(clock, site, tg):
    site.days["4.1"] = {"2026-12-10": day_times(off=[("14:00", "18:00")])}
    c = Chat(tg)
    assert c.say(bot.start, "/start") == bot.CITY
    assert c.say(bot.got_city, "терно") == bot.CITY
    assert "Тернопіль (Тернопільська)" in str(c.last_kb.to_dict())
    assert c.tap(bot.picked_city, "city:0") == bot.STREET
    assert c.say(bot.got_street, "вул. бандери") == bot.STREET
    assert c.tap(bot.picked_street, "street:0") == bot.HOUSE
    assert c.say(bot.got_house, "84") == bot.ConversationHandler.END
    texts = tg.texts(2)
    assert "Адресу додано" in texts[0] and "Черга <b>4.1</b>" in texts[0]
    assert "Зараз світло є" in texts[-1]  # одразу показали графік
    assert [s["grp"] for s in bot.db.subs(2)] == ["4.1"]


def test_house_not_in_schedule(clock, site, tg):
    c = Chat(tg)
    c.say(bot.start, "/start")
    c.say(bot.got_city, "Тернопіль")
    c.tap(bot.picked_city, "city:0")
    c.say(bot.got_street, "Бандери")
    c.tap(bot.picked_street, "street:0")
    c.ctx.user_data["found_houses"] = [{"buildingName": "9", "chergGpv": "Не входить у ГПВ"}]
    assert c.tap(bot.picked_house, "house:0") == bot.HOUSE
    assert "не входить у графік" in tg.texts(2)[-1]
    assert not bot.db.subs(2)


def test_unknown_city(clock, site, tg):
    c = Chat(tg)
    c.say(bot.start, "/start")
    assert c.say(bot.got_city, "Львів") == bot.CITY
    assert "Нічого не знайдено" in c.replies[-1]


def test_delete_address_via_buttons(clock, site, tg):
    sub = add_user(2)
    c = Chat(tg)
    c.tap(bot.on_button, f"del:{sub['id']}")
    assert "Видалити адресу?" in c.edits[-1]
    c.tap(bot.on_button, f"delok:{sub['id']}")
    assert not bot.db.subs(2) and "У вас ще немає адрес" in c.edits[-1]


def test_settings_buttons(clock, site, tg):
    add_user(2)
    c = Chat(tg)
    c.tap(bot.on_button, "set:r:15")
    c.tap(bot.on_button, "set:n:9")
    c.tap(bot.on_button, "set:s:0")
    c.tap(bot.on_button, "set:r:999")  # чуже значення ігнорується
    assert bot.db.settings(2) == {"wake": 9, "remind_min": 15, "summary": False}


def test_mute_unmute_and_schedule_button(clock, site, tg):
    add_user(2)
    site.days["4.1"] = {"2026-12-10": day_times(off=[("14:00", "18:00")])}
    c = Chat(tg)
    c.say(bot.mute, "🔕 Вимкнути")
    assert not bot.db.is_active(2)
    c.say(bot.unmute, "🔔 Увімкнути")
    assert bot.db.is_active(2)
    run(bot.show_schedule(c._update(text="📅 Графік"), c.ctx))
    assert "Черга <b>4.1</b>" in tg.texts(2)[-1]


def test_stats_only_for_owner(clock, site, tg):
    from conftest import ADMIN
    stranger = Chat(tg, 2)
    stranger.say(bot.stats_cmd, "/stats")
    assert not stranger.replies
    owner = Chat(tg, ADMIN)
    owner.say(bot.stats_cmd, "/stats")
    assert "Статистика бота" in owner.replies[-1]
