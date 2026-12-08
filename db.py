"""Зберігання користувачів, графіків і вже надісланих нагадувань (SQLite)."""
import json
import sqlite3
from typing import Optional


class DB:
    def __init__(self, path: str) -> None:
        self.c = sqlite3.connect(path, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                chat_id     INTEGER PRIMARY KEY,
                city_id     INTEGER NOT NULL,
                street_id   INTEGER NOT NULL,
                building    TEXT    NOT NULL,
                grp         TEXT    NOT NULL,
                address     TEXT    NOT NULL,
                active      INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS schedules (
                addr_key  TEXT NOT NULL,
                day       TEXT NOT NULL,
                hash      TEXT NOT NULL,
                times     TEXT NOT NULL,
                PRIMARY KEY (addr_key, day)
            );
            CREATE TABLE IF NOT EXISTS addrs (
                addr_key TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS sent (
                chat_id INTEGER NOT NULL,
                key     TEXT    NOT NULL,
                day     TEXT    NOT NULL,
                PRIMARY KEY (chat_id, key)
            );
            """
        )
        cols = [r[1] for r in self.c.execute("PRAGMA table_info(schedules)")]
        if "created" not in cols:  # база з попередньої версії
            self.c.execute("ALTER TABLE schedules ADD COLUMN created TEXT NOT NULL DEFAULT ''")
        self.c.commit()

    @staticmethod
    def addr_key(city_id: int, street_id: int, building: str, grp: str) -> str:
        return f"{city_id}|{street_id}|{building}|{grp}"

    # ---------- users ----------
    def save_user(self, chat_id: int, city_id: int, street_id: int, building: str, grp: str,
                  address: str) -> None:
        self.c.execute(
            "INSERT INTO users(chat_id, city_id, street_id, building, grp, address, active) "
            "VALUES(?,?,?,?,?,?,1) ON CONFLICT(chat_id) DO UPDATE SET city_id=excluded.city_id, "
            "street_id=excluded.street_id, building=excluded.building, grp=excluded.grp, "
            "address=excluded.address, active=1",
            (chat_id, city_id, street_id, building, grp, address),
        )
        self.c.commit()

    def get_user(self, chat_id: int) -> Optional[sqlite3.Row]:
        return self.c.execute("SELECT * FROM users WHERE chat_id=?", (chat_id,)).fetchone()

    def set_active(self, chat_id: int, active: bool) -> None:
        self.c.execute("UPDATE users SET active=? WHERE chat_id=?", (int(active), chat_id))
        self.c.commit()

    def active_users(self) -> list:
        return self.c.execute("SELECT * FROM users WHERE active=1").fetchall()

    # ---------- schedules ----------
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

    # ---------- reminders ----------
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
