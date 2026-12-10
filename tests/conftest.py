"""Спільні заготовки для тестів: тимчасова база, фальшивий Telegram, фальшивий сайт обленерго, «заморожений» час.

Тести не ходять в інтернет і не потребують справжнього токена.
"""
import asyncio
import os
import sys
import tempfile
from datetime import datetime
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
_TMP = tempfile.mkdtemp(prefix="power-bot-tests-")
os.environ["BOT_TOKEN"] = "123456:TEST-TOKEN-not-real"
os.environ["DB_PATH"] = os.path.join(_TMP, "bot.db")
os.chdir(_TMP)  # щоб бот не прочитав чийсь справжній .env

import bot  # noqa: E402
import common  # noqa: E402
import handlers  # noqa: E402
import jobs  # noqa: E402
import run_once  # noqa: E402
import views  # noqa: E402
from schedule import TZ  # noqa: E402

MODULES = [bot, common, views, jobs, handlers, run_once]


def patch_everywhere(monkeypatch, name: str, value) -> None:
    """Підміняє name в усіх модулях бота, де воно є (код розкладено по кількох файлах)."""
    for m in MODULES:
        if hasattr(m, name):
            monkeypatch.setattr(m, name, value)


TABLES = ["accounts", "subs", "schedules", "addrs", "events", "meta", "sent"]
ADMIN = 1000


def kyiv(*a) -> datetime:
    return datetime(*a, tzinfo=TZ)


def day_times(off: list[tuple[str, str]] = (), maybe: list[tuple[str, str]] = ()) -> dict:
    """{'00:00': '0', ...}; off/maybe — проміжки ('14:00', '18:00')."""
    from schedule import SLOT_KEYS
    out = {k: "0" for k in SLOT_KEYS}
    for status, spans in (("1", off), ("10", maybe)):
        for a, b in spans:
            for k in SLOT_KEYS:
                if a <= k < (b if b != "24:00" else "99"):
                    out[k] = status
    return out


class Clock:
    """Підміняє datetime.now() у модулі bot."""

    def __init__(self, monkeypatch):
        self.now = kyiv(2026, 12, 10, 12, 0)
        clock = self

        class FakeDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.now if tz else clock.now.replace(tzinfo=None)

        patch_everywhere(monkeypatch, "datetime", FakeDT)

    def set(self, *a):
        self.now = kyiv(*a)


class FakeTgBot:
    """Записує все, що бот «надіслав» у Telegram."""

    username = "toe_grafik_bot"

    def __init__(self):
        self.sent: list[dict] = []
        self.blocked: set[int] = set()
        self._id = 0

    def _msg(self, photo=False):
        self._id += 1
        ph = [SimpleNamespace(file_id=f"file{self._id}")] if photo else None
        return SimpleNamespace(message_id=self._id, photo=ph)

    def _check(self, chat_id):
        if chat_id in self.blocked:
            from telegram.error import Forbidden
            raise Forbidden("bot was blocked by the user")

    async def send_message(self, chat_id, text, **kw):
        self._check(chat_id)
        self.sent.append({"chat_id": chat_id, "text": text, **kw})
        return self._msg()

    async def send_photo(self, chat_id, photo, caption=None, **kw):
        self._check(chat_id)
        self.sent.append({"chat_id": chat_id, "text": caption or "", "photo": True, **kw})
        return self._msg(photo=True)

    async def send_media_group(self, chat_id, media, **kw):
        self._check(chat_id)
        self.sent.append({"chat_id": chat_id, "text": "", "album": len(media), **kw})
        return [self._msg(photo=True) for _ in media]

    async def edit_message_text(self, text, **kw):
        self.sent.append({"chat_id": kw.get("chat_id"), "text": text, "edit": True})
        return self._msg()

    async def pin_chat_message(self, *a, **kw):
        return True

    def texts(self, chat_id=None) -> list[str]:
        return [m["text"] for m in self.sent if m["text"] and (chat_id is None or m["chat_id"] == chat_id)]


class FakeApi:
    """Сайт обленерго: графік на чергу задається в тесті, можна «покласти» сайт."""

    def __init__(self):
        self.days: dict[str, dict] = {}  # черга -> {день: times}
        self.down = False
        self.calls = 0

    async def schedule(self, city_id, street_id, building, group):
        from toe_api import ToeApiError
        self.calls += 1
        if self.down:
            raise ToeApiError("HTTP 502 /a_gpv_g: Bad Gateway")
        return {d: {"times": t, "created": f"{d}T08:00:00+00:00"} for d, t in self.days.get(group, {}).items()}

    async def search_cities(self, name):
        return [{"id": 1, "name": "Тернопіль", "otg": {"name": "Тернопільська"}}] if "терн" in name.lower() else []

    async def streets(self, city_id):
        return [{"id": 20, "name": "вул. Степана Бандери"}, {"id": 21, "name": "вул. Шевченка"}]

    async def buildings(self, city_id, street_id):
        return [{"buildingName": "84", "chergGpv": "4"}, {"buildingName": "84а", "chergGpv": "4"},
                {"buildingName": "9", "chergGpv": "Не входить"}]

    async def building_groups(self, city_id, street_id, building):
        return [{"chergGpv": "4.1"}]

    async def planned(self, city_id, street_id, days=7):
        return []

    async def accidents(self, max_pages=5):
        return []

    async def close(self):
        pass


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for t in TABLES:
        bot.db.c.execute(f"DELETE FROM {t}")
    bot.db.c.commit()
    bot.PHOTO_CACHE.clear()
    bot._URGENT_ACTIVE[0] = 0
    bot._BACKLOG["task"] = None
    bot._MORNING["task"] = None
    patch_everywhere(monkeypatch, "_SEND_GAP", 0.0)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s, *a: real_sleep(0))  # паузи «щоб не навантажувати сайт»
    bot.db.register(ADMIN, "2026-12-01")  # власник бота — найперший користувач
    yield


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


@pytest.fixture
def tg():
    return FakeTgBot()


@pytest.fixture
def ctx(tg):
    return SimpleNamespace(bot=tg)


@pytest.fixture
def site(monkeypatch):
    s = FakeApi()
    patch_everywhere(monkeypatch, "api", s)
    return s


def add_user(chat_id: int, grp: str = "4.1", building: str = "84", street_id: int = 20, city_id: int = 1,
             address: str | None = None):
    bot.db.register(chat_id, "2026-12-10")
    sid, why = bot.db.add_sub(chat_id, city_id, street_id, building, grp,
                              address or f"Тернопіль, вул. Степана Бандери, буд. {building}")
    assert not why
    return bot.db.sub(chat_id, sid)


def run(coro):
    return asyncio.run(coro)
