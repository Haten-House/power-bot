"""Клієнт неофіційного API сайту poweron.toe.com.ua (Тернопільобленерго)."""
import asyncio
import base64
import logging
from datetime import datetime, timedelta
from typing import Any, Optional

import aiohttp

from schedule import TZ

log = logging.getLogger(__name__)

API = "https://api-poweron.toe.com.ua/api"
SITE = "https://poweron.toe.com.ua"


class ToeApiError(Exception):
    pass


def _members(data: Any) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        m = data.get("hydra:member")
        if isinstance(m, list):
            return m
    return []


def not_in_schedule(cherg: Any) -> bool:
    return not cherg or "не входить" in str(cherg).lower()


def resolve_group(building: dict, groups: list) -> Optional[str]:
    """Черга з підчергою (напр. '4.1'), як це робить сайт."""
    cherg = building.get("chergGpv")
    if not_in_schedule(cherg):
        return None
    cherg = str(cherg).strip()
    if groups:
        for g in groups:
            gc = str(g.get("chergGpv", "")).strip()
            if gc == cherg or gc.startswith(cherg + "."):
                return gc
        return str(groups[0].get("chergGpv", cherg)).strip()
    return cherg


class ToeApi:
    def __init__(self) -> None:
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=25),
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
                    "Accept": "application/ld+json, application/json",
                    "Origin": SITE,
                    "Referer": SITE + "/",
                },
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _get(self, path: str, params: dict, headers: Optional[dict] = None) -> Any:
        session = await self._get_session()
        params = {k: str(v) for k, v in params.items()}
        last_err: Exception = ToeApiError("unknown")
        for attempt in range(3):
            try:
                async with session.get(API + path, params=params, headers=headers) as r:
                    if r.status == 200:
                        return await r.json(content_type=None)
                    text = await r.text()
                    last_err = ToeApiError(f"HTTP {r.status} {path}: {text[:200]}")
                    if r.status < 500:
                        break
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                last_err = ToeApiError(f"{type(e).__name__} {path}: {e}")
            await asyncio.sleep(2 * (attempt + 1))
        raise last_err

    # ---------- пошук адреси ----------
    async def search_cities(self, name: str) -> list:
        return _members(await self._get("/pw_cities", {"pagination": "false", "name": name}))

    async def streets(self, city_id: int) -> list:
        return _members(await self._get("/pw_streets", {"pagination": "false", "city.id": city_id}))

    async def buildings(self, city_id: int, street_id: int) -> list:
        data = await self._get(
            "/pw-accounts/building-names", {"cityId": city_id, "streetId": street_id}
        )
        b = data.get("buildingNames") if isinstance(data, dict) else None
        return b if isinstance(b, list) else []

    async def building_groups(self, city_id: int, street_id: int, building: str) -> list:
        try:
            data = await self._get(
                "/pw-accounts/building-groups",
                {"cityId": city_id, "streetId": street_id, "buildingNames": building},
            )
        except ToeApiError:
            return []
        g = data.get("buildingGroups") if isinstance(data, dict) else None
        return g if isinstance(g, list) else []

    # ---------- графік ----------
    async def schedule(self, city_id: int, street_id: int, building: str, group: str) -> dict:
        """Повертає {'YYYY-MM-DD': {'times': {...}, 'created': str}} для черги."""
        now = datetime.now(TZ)
        raw = f"{city_id}/{street_id}/{building}"
        params = {
            "before": (now + timedelta(days=1)).strftime("%Y-%m-%dT23:59:59+00:00"),
            "after": (now - timedelta(days=1)).strftime("%Y-%m-%dT12:00:00+00:00"),
            "group[]": group,
            "time": raw.replace("/", ""),
        }
        headers = {"X-debug-key": base64.b64encode(raw.encode()).decode()}
        members = _members(await self._get("/a_gpv_g", params, headers))

        best: dict = {}
        for m in members:
            if not isinstance(m, dict):
                continue
            day = str(m.get("dateGraph") or "")[:10]
            if len(day) != 10:
                continue
            key = (str(m.get("dateCreate") or ""), int(m.get("id") or 0))
            if day not in best or key > best[day][0]:
                best[day] = (key, m)

        result = {}
        for day, (_, m) in best.items():
            data_json = m.get("dataJson")
            if not isinstance(data_json, dict):
                continue
            gd = data_json.get(group)
            if not isinstance(gd, dict):
                gd = next(
                    (v for k, v in data_json.items() if str(k).strip() == group and isinstance(v, dict)),
                    None,
                )
            if not gd or not isinstance(gd.get("times"), dict):
                continue
            result[day] = {"times": gd["times"], "created": str(m.get("dateCreate") or "")}
        return result

    # ---------- планові роботи та аварійні відключення ----------
    @staticmethod
    def _event(m: dict, kind: str) -> Optional[dict]:
        """Подія (планові роботи / аварія) у спрощеному вигляді. Час на сайті — київський,
        хоча позначений як +00:00 (так само, як «станом на» у графіку), тому беремо його як є."""
        try:
            start = str(m.get("dateEvent") or "")[:16]
            end = str(m.get("datePlanIn") or "")[:16]
            if len(start) < 16:
                return None
            return {
                "id": f"{kind}:{m.get('id')}",
                "kind": kind,
                "city_id": int((m.get("city") or {}).get("id") or 0),
                "street_id": int((m.get("street") or {}).get("id") or 0),
                "buildings": str(m.get("buildingNames") or ""),
                "start": start,
                "end": end if len(end) == 16 else "",
                "comment": str(m.get("koment") or "").strip(),
            }
        except (TypeError, ValueError, AttributeError):
            return None

    async def planned(self, city_id: int, street_id: int, days: int = 7) -> list:
        """Планові роботи на вулиці на найближчі days днів."""
        today = datetime.now(TZ).date()
        data = await self._get("/pw_accident_planeds", {
            "page": 1, "city.id": city_id, "street.id": street_id,
            "datePlanIn[after]": str(today), "datePlanIn[before]": str(today + timedelta(days=days)),
        })
        return [e for e in (self._event(m, "plan") for m in _members(data)) if e]

    async def accidents(self, max_pages: int = 5) -> list:
        """Аварійні відключення по всій області за сьогодні (зазвичай їх небагато)."""
        today = str(datetime.now(TZ).date())
        out = []
        for page in range(1, max_pages + 1):
            data = await self._get("/pw_accident_histories", {"page": page, "dateFilter": today})
            items = _members(data)
            out += [e for e in (self._event(m, "acc") for m in items) if e]
            total = data.get("hydra:totalItems", 0) if isinstance(data, dict) else 0
            if not items or len(out) >= total:
                break
        return out
