"""Зберігання користувачів, їхніх адрес, графіків і надісланих нагадувань (SQLite)."""
import json
import sqlite3
from typing import Optional

MAX_ADDRESSES = 5


class DB:
    def __init__(self, path: str) -> None:
        self.c = sqlite3.connect(path, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                chat_id INTEGER PRIMARY KEY,
                active  INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS subs (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id   INTEGER NOT NULL,
                city_id   INTEGER NOT NULL,
                street_id INTEGER NOT NULL,
                building  TEXT    NOT NULL,
                grp       TEXT    NOT NULL,
                address   TEXT    NOT NULL
            );
            CREATE TABLE IF NOT EXISTS schedules (
                addr_key  TEXT NOT NULL,
                day       TEXT NOT NULL,
                hash      TEXT NOT NULL,
                times     TEXT NOT NULL,
                created   TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (addr_key, day)
            );
            CREATE TABLE IF NOT EXISTS addrs (
                addr_key TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS meta (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sent (
                chat_id INTEGER NOT NULL,
                key     TEXT    NOT NULL,
                day     TEXT    NOT NULL,
                PRIMARY KEY (chat_id, key)
            );
            """
        )
        self._migrate()
        self.c.commit()

    def _migrate(self) -> None:
        """Перенесення з попередніх версій бота."""
        cols = [r[1] for r in self.c.execute("PRAGMA table_info(schedules)")]
        if "created" not in cols:
            self.c.execute("ALTER TABLE schedules ADD COLUMN created TEXT NOT NULL DEFAULT ''")
        # колись була одна адреса на користувача в таблиці users
        old = self.c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
        if old:
            for u in self.c.execute("SELECT * FROM users").fetchall():
                self.c.execute("INSERT OR IGNORE INTO accounts(chat_id, active) VALUES(?,?)",
                               (u["chat_id"], u["active"]))
                self.c.execute(
                    "INSERT INTO subs(chat_id, city_id, street_id, building, grp, address) VALUES(?,?,?,?,?,?)",
                    (u["chat_id"], u["city_id"], u["street_id"], u["building"], u["grp"], u["address"]),
                )
            self.c.execute("DROP TABLE users")
        cols = [r[1] for r in self.c.execute("PRAGMA table_info(accounts)")]
        if "joined" not in cols:
            self.c.execute("ALTER TABLE accounts ADD COLUMN joined TEXT NOT NULL DEFAULT ''")
            self.c.execute("ALTER TABLE accounts ADD COLUMN source TEXT NOT NULL DEFAULT ''")
        if "night" not in [r[1] for r in self.c.execute("PRAGMA table_info(accounts)")]:
            self.c.execute("ALTER TABLE accounts ADD COLUMN night INTEGER NOT NULL DEFAULT 1")
        # власник бота — найперший користувач (той, хто його створив і запустив першим)
        if not self.c.execute("SELECT 1 FROM meta WHERE key='admin'").fetchone():
            first = self.c.execute("SELECT chat_id FROM accounts ORDER BY rowid LIMIT 1").fetchone()
            if first:
                self.c.execute("INSERT INTO meta(key, value) VALUES('admin', ?)", (str(first["chat_id"]),))

    @staticmethod
    def addr_key(city_id: int, street_id: int, building: str, grp: str) -> str:
        return f"{city_id}|{street_id}|{building}|{grp}"

    @staticmethod
    def group_key(grp: str) -> str:
        """Графік однаковий для всіх адрес однієї черги, тож зберігаємо й перевіряємо його по черзі."""
        return f"grp|{grp}"

    @staticmethod
    def key_of(sub) -> str:
        return DB.group_key(sub["grp"])

    # ---------- користувачі та адреси ----------
    def register(self, chat_id: int, today: str, source: str = "") -> bool:
        """Запам'ятати нового користувача (дата приходу й звідки). True — якщо він новий."""
        new = self.c.execute("SELECT 1 FROM accounts WHERE chat_id=?", (chat_id,)).fetchone() is None
        if new:
            self.c.execute("INSERT INTO accounts(chat_id, active, joined, source) VALUES(?,1,?,?)",
                           (chat_id, today, source[:32]))
        if not self.c.execute("SELECT 1 FROM meta WHERE key='admin'").fetchone():
            self.c.execute("INSERT INTO meta(key, value) VALUES('admin', ?)", (str(chat_id),))
        self.c.commit()
        return new

    def meta_get(self, key: str, default: str = "") -> str:
        r = self.c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def meta_set(self, key: str, value: str) -> None:
        self.c.execute("INSERT INTO meta(key, value) VALUES(?,?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        self.c.commit()

    def is_admin(self, chat_id: int) -> bool:
        r = self.c.execute("SELECT value FROM meta WHERE key='admin'").fetchone()
        return bool(r) and r["value"] == str(chat_id)

    def stats(self, today: str, week_ago: str) -> dict:
        one = lambda q, *a: self.c.execute(q, a).fetchone()[0]  # noqa: E731
        return {
            "users": one("SELECT COUNT(*) FROM accounts"),
            "with_addr": one("SELECT COUNT(DISTINCT chat_id) FROM subs"),
            "active": one("SELECT COUNT(DISTINCT s.chat_id) FROM subs s JOIN accounts a "
                          "ON a.chat_id = s.chat_id WHERE a.active = 1"),
            "addresses": one("SELECT COUNT(*) FROM subs"),
            "today": one("SELECT COUNT(*) FROM accounts WHERE joined = ?", today),
            "week": one("SELECT COUNT(*) FROM accounts WHERE joined >= ?", week_ago),
            "sources": self.c.execute(
                "SELECT CASE WHEN source = '' THEN 'напряму' ELSE source END AS src, COUNT(*) AS n "
                "FROM accounts GROUP BY src ORDER BY n DESC LIMIT 10").fetchall(),
            "cities": self.c.execute(
                "SELECT substr(address, 1, instr(address, ',') - 1) AS city, COUNT(*) AS n "
                "FROM subs GROUP BY city ORDER BY n DESC LIMIT 10").fetchall(),
        }

    def is_active(self, chat_id: int) -> bool:
        r = self.c.execute("SELECT active FROM accounts WHERE chat_id=?", (chat_id,)).fetchone()
        return bool(r["active"]) if r else True

    def set_active(self, chat_id: int, active: bool) -> None:
        self.c.execute("INSERT INTO accounts(chat_id, active) VALUES(?,?) "
                       "ON CONFLICT(chat_id) DO UPDATE SET active=excluded.active", (chat_id, int(active)))
        self.c.commit()

    def night_mode(self, chat_id: int) -> bool:
        """Нічний режим (беззвучні сповіщення вночі). За замовчуванням увімкнений."""
        r = self.c.execute("SELECT night FROM accounts WHERE chat_id=?", (chat_id,)).fetchone()
        return bool(r["night"]) if r else True

    def set_night_mode(self, chat_id: int, on: bool) -> None:
        self.c.execute("INSERT INTO accounts(chat_id, active, night) VALUES(?,1,?) "
                       "ON CONFLICT(chat_id) DO UPDATE SET night=excluded.night", (chat_id, int(on)))
        self.c.commit()

    def subs(self, chat_id: int) -> list:
        return self.c.execute("SELECT * FROM subs WHERE chat_id=? ORDER BY id", (chat_id,)).fetchall()

    def sub(self, chat_id: int, sub_id: int) -> Optional[sqlite3.Row]:
        return self.c.execute("SELECT * FROM subs WHERE chat_id=? AND id=?", (chat_id, sub_id)).fetchone()

    def add_sub(self, chat_id: int, city_id: int, street_id: int, building: str, grp: str,
                address: str) -> tuple[Optional[int], str]:
        """Повертає (id, '') або (id наявної/None, причина відмови)."""
        dup = self.c.execute(
            "SELECT id FROM subs WHERE chat_id=? AND city_id=? AND street_id=? AND building=?",
            (chat_id, city_id, street_id, building),
        ).fetchone()
        if dup:
            return dup["id"], "dup"
        if len(self.subs(chat_id)) >= MAX_ADDRESSES:
            return None, "limit"
        self.c.execute("INSERT OR IGNORE INTO accounts(chat_id, active) VALUES(?,1)", (chat_id,))
        cur = self.c.execute(
            "INSERT INTO subs(chat_id, city_id, street_id, building, grp, address) VALUES(?,?,?,?,?,?)",
            (chat_id, city_id, street_id, building, grp, address),
        )
        self.c.commit()
        return cur.lastrowid, ""

    def delete_sub(self, chat_id: int, sub_id: int) -> None:
        self.c.execute("DELETE FROM subs WHERE chat_id=? AND id=?", (chat_id, sub_id))
        self.c.commit()

    def active_subs(self) -> list:
        return self.c.execute(
            "SELECT s.* FROM subs s LEFT JOIN accounts a ON a.chat_id = s.chat_id "
            "WHERE COALESCE(a.active, 1) = 1 ORDER BY s.id"
        ).fetchall()

    # ---------- графіки ----------
    def get_days(self, addr_key: str) -> dict:
        rows = self.c.execute(
            "SELECT day, times FROM schedules WHERE addr_key=?", (addr_key,)
        ).fetchall()
        return {r["day"]: json.loads(r["times"]) for r in rows}

    def get_hashes(self, addr_key: str) -> dict:
        rows = self.c.execute(
            "SELECT day, hash FROM schedules WHERE addr_key=?", (addr_key,)
        ).fetchall()
        return {r["day"]: r["hash"] for r in rows}

    def get_created(self, addr_key: str) -> dict:
        rows = self.c.execute(
            "SELECT day, created FROM schedules WHERE addr_key=?", (addr_key,)
        ).fetchall()
        return {r["day"]: r["created"] for r in rows}

    def has_addr(self, addr_key: str) -> bool:
        """Чи вже був хоча б один успішний запит графіка для цієї адреси."""
        return self.c.execute(
            "SELECT 1 FROM addrs WHERE addr_key=?", (addr_key,)
        ).fetchone() is not None

    def mark_addr(self, addr_key: str) -> None:
        self.c.execute("INSERT OR IGNORE INTO addrs(addr_key) VALUES(?)", (addr_key,))
        self.c.commit()

    def put_day(self, addr_key: str, day: str, h: str, times: dict, created: str = "") -> None:
        self.c.execute(
            "INSERT INTO schedules(addr_key, day, hash, times, created) VALUES(?,?,?,?,?) "
            "ON CONFLICT(addr_key, day) DO UPDATE SET hash=excluded.hash, times=excluded.times, "
            "created=excluded.created",
            (addr_key, day, h, json.dumps(times, ensure_ascii=False), created),
        )
        self.c.commit()

    # ---------- нагадування ----------
    def was_sent(self, chat_id: int, key: str) -> bool:
        return self.c.execute(
            "SELECT 1 FROM sent WHERE chat_id=? AND key=?", (chat_id, key)
        ).fetchone() is not None

    def mark_sent(self, chat_id: int, key: str, day: str) -> None:
        self.c.execute("INSERT OR IGNORE INTO sent(chat_id, key, day) VALUES(?,?,?)",
                       (chat_id, key, day))
        self.c.commit()

    def cleanup(self, before_day: str) -> None:
        self.c.execute("DELETE FROM schedules WHERE day < ?", (before_day,))
        self.c.execute("DELETE FROM sent WHERE day < ?", (before_day,))
        self.c.commit()
