"""База даних (db.py): адреси, налаштування, перенесення зі старих версій."""
import sqlite3

from db import DB, MAX_ADDRESSES


def test_add_sub_dup_and_limit(tmp_path):
    d = DB(str(tmp_path / "a.db"))
    sid, why = d.add_sub(1, 1, 2, "84", "4.1", "Тернопіль, вул. А, буд. 84")
    assert sid and why == ""
    assert d.add_sub(1, 1, 2, "84", "4.1", "x") == (sid, "dup")
    for i in range(MAX_ADDRESSES - 1):
        assert d.add_sub(1, 1, 2, str(i), "4.1", "x")[1] == ""
    assert d.add_sub(1, 1, 2, "999", "4.1", "x") == (None, "limit")


def test_first_user_becomes_admin(tmp_path):
    d = DB(str(tmp_path / "a.db"))
    d.register(-500, "2026-12-10")  # група адміном не стає
    d.register(7, "2026-12-10")
    d.register(8, "2026-12-10")
    assert d.is_admin(7) and not d.is_admin(8)


def test_settings_defaults_and_change(tmp_path):
    d = DB(str(tmp_path / "a.db"))
    assert d.settings(5) == {"wake": 7, "remind_min": 30, "summary": True}
    d.set_setting(5, "remind_min", 60)
    d.set_setting(5, "night", 0)
    assert d.settings(5) == {"wake": 0, "remind_min": 60, "summary": True}


def test_migration_from_old_users_table(tmp_path):
    path = str(tmp_path / "old.db")
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE users (chat_id INTEGER PRIMARY KEY, active INTEGER, city_id INTEGER, street_id INTEGER,
                            building TEXT, grp TEXT, address TEXT);
        INSERT INTO users VALUES (42, 1, 1, 2, '84', '4.1', 'Тернопіль, вул. А, буд. 84');
        CREATE TABLE schedules (addr_key TEXT, day TEXT, hash TEXT, times TEXT, PRIMARY KEY (addr_key, day));
    """)
    c.commit()
    c.close()
    d = DB(path)
    assert [s["building"] for s in d.subs(42)] == ["84"]
    assert d.settings(42)["remind_min"] == 30
    assert d.is_admin(42)
    d.put_day("grp|4.1", "2026-12-10", "h", {"00:00": "1"}, "c")
    assert d.get_created("grp|4.1") == {"2026-12-10": "c"}


def test_cleanup_and_migrate_chat(tmp_path):
    d = DB(str(tmp_path / "a.db"))
    d.put_day("grp|1.1", "2026-12-08", "h", {})
    d.put_day("grp|1.1", "2026-12-10", "h", {})
    d.mark_sent(-1, "k", "2026-12-08")
    d.cleanup("2026-12-09")
    assert list(d.get_days("grp|1.1")) == ["2026-12-10"]
    assert not d.was_sent(-1, "k")
    d.add_sub(-1, 1, 2, "84", "1.1", "x")
    d.migrate_chat(-1, -100500)
    assert d.subs(-1) == [] and len(d.subs(-100500)) == 1
