"""Розбір відповідей сайту обленерго (toe_api.py) без звернення до інтернету."""
import asyncio

from toe_api import ToeApi, not_in_schedule, resolve_group


def test_resolve_group():
    assert resolve_group({"chergGpv": "4"}, [{"chergGpv": "4.1"}]) == "4.1"
    assert resolve_group({"chergGpv": "4"}, []) == "4"
    assert resolve_group({"chergGpv": "Не входить у ГПВ"}, []) is None
    assert not_in_schedule("") and not_in_schedule(None)


def test_schedule_takes_latest_version(monkeypatch):
    api = ToeApi()
    old = {"dateGraph": "2026-12-10T00:00:00+00:00", "dateCreate": "2026-12-09T20:00:00+00:00", "id": 1,
           "dataJson": {"4.1": {"times": {"00:00": "1"}}}}
    new = {"dateGraph": "2026-12-10T00:00:00+00:00", "dateCreate": "2026-12-10T07:00:00+00:00", "id": 2,
           "dataJson": {"4.1 ": {"times": {"00:00": "0"}}}}
    other = {"dateGraph": "2026-12-11T00:00:00+00:00", "dateCreate": "x", "id": 3,
             "dataJson": {"5.2": {"times": {}}}}  # чужа черга — пропускаємо

    async def fake_get(path, params, headers=None):
        assert path == "/a_gpv_g" and headers["X-debug-key"]
        return {"hydra:member": [new, old, other]}

    monkeypatch.setattr(api, "_get", fake_get)
    res = asyncio.run(api.schedule(1, 2, "84", "4.1"))
    assert res == {"2026-12-10": {"times": {"00:00": "0"}, "created": "2026-12-10T07:00:00+00:00"}}


def test_event_parsing():
    e = ToeApi._event({"id": 5, "dateEvent": "2026-12-10T09:00:00+00:00", "datePlanIn": "2026-12-10T17:00:00+00:00",
                       "city": {"id": 1}, "street": {"id": 2}, "buildingNames": "84,86", "koment": " ремонт "},
                      "plan")
    assert e == {"id": "plan:5", "kind": "plan", "city_id": 1, "street_id": 2, "buildings": "84,86",
                 "start": "2026-12-10T09:00", "end": "2026-12-10T17:00", "comment": "ремонт"}
    assert ToeApi._event({"dateEvent": ""}, "acc") is None
