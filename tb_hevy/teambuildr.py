"""TeamBuildr API client with monthly overview discovery and local caching."""

from __future__ import annotations

import calendar
import json
import os
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from curl_cffi import requests as creq

from tb_hevy.auth import (
    STORE,
    TEAMBUILDR_LOGIN_URL,
    load_teambuildr_token,
    prompt_browser_login,
)

TB_API = "https://api.teambuildr.com"
DEFAULT_CACHE_DIR = STORE / "tb-cache"


@dataclass
class TeambuildrClient:
    session: creq.Session
    access_token: str
    account_code: int
    cache_dir: Path = DEFAULT_CACHE_DIR

    @classmethod
    def from_browser(
        cls,
        *,
        browser: str = "auto",
        interactive_login: bool = True,
        account_code: int | None = None,
        cache_dir: Path = DEFAULT_CACHE_DIR,
    ) -> TeambuildrClient:
        session = creq.Session(impersonate="chrome131")
        for attempt in range(2):
            token = load_teambuildr_token(browser=browser)
            if token:
                try:
                    code = account_code
                    if code is None:
                        env_acct = os.environ.get("TEAMBUILDR_ACCOUNT_CODE")
                        code = int(env_acct) if env_acct else cls._discover_account_code(session, token)
                    return cls(
                        session=session,
                        access_token=token,
                        account_code=code,
                        cache_dir=cache_dir,
                    )
                except RuntimeError:
                    if attempt == 0 and interactive_login and prompt_browser_login("TeamBuildr", TEAMBUILDR_LOGIN_URL):
                        continue
                    raise
            if attempt == 0 and interactive_login and prompt_browser_login("TeamBuildr", TEAMBUILDR_LOGIN_URL):
                continue
            break
        raise RuntimeError(
            f"TeamBuildr session missing or expired. Sign in at {TEAMBUILDR_LOGIN_URL} and retry."
        )

    @staticmethod
    def _build_headers(access_token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {access_token}",
            "Platform": "Webapp",
            "AppVersion": "3.0.0",
            "Origin": "https://app-v3.teambuildr.com",
            "Referer": "https://app-v3.teambuildr.com/",
            "Content-Type": "application/json",
        }

    @classmethod
    def _discover_account_code(cls, session: creq.Session, access_token: str) -> int:
        r = session.get(f"{TB_API}/me", headers=cls._build_headers(access_token), timeout=20)
        if r.status_code in (401, 403):
            raise RuntimeError(
                "TeamBuildr session expired or forbidden. "
                "Sign in at https://app-v3.teambuildr.com/workouts and retry."
            )
        r.raise_for_status()
        me = r.json()
        code = me.get("accountCode")
        if code is None:
            raise RuntimeError(
                "Could not discover TeamBuildr accountCode from /me. "
                "Set TEAMBUILDR_ACCOUNT_CODE env var."
            )
        return int(code)

    def _headers(self) -> dict[str, str]:
        return self._build_headers(self.access_token)

    def fetch_overview(self, start: date, end: date) -> list[dict]:
        """Fetch daily completion summary across [start, end] (chunked by month)."""
        results: list[dict] = []
        y, m = start.year, start.month
        while (y, m) <= (end.year, end.month):
            last_day = calendar.monthrange(y, m)[1]
            chunk_start = max(start, date(y, m, 1))
            chunk_end = min(end, date(y, m, last_day))
            r = self.session.get(
                f"{TB_API}/me/accounts/{self.account_code}/workouts/overview",
                headers=self._headers(),
                params={
                    "dateRangeStart": chunk_start.isoformat(),
                    "dateRangeEnd": chunk_end.isoformat(),
                },
                timeout=30,
            )
            if r.status_code in (401, 403):
                raise RuntimeError(
                    "TeamBuildr session expired or forbidden. "
                    "Sign in at https://app-v3.teambuildr.com/workouts and retry."
                )
            r.raise_for_status()
            results.extend(r.json())
            m += 1
            if m > 12:
                m = 1
                y += 1
        return results

    def active_assignment_dates(self, start: date, end: date) -> list[str]:
        """Return ISO dates in [start, end] that have at least one completed item."""
        overview = self.fetch_overview(start, end)
        return sorted(
            d["date"]
            for d in overview
            if (d.get("completedItems") or 0) > 0 and d.get("date")
        )

    def fetch_workout(self, iso_date: str, *, refresh: bool = False) -> dict:
        cache_path = self.cache_dir / f"tb-workout-{iso_date}.json"
        if not refresh and cache_path.is_file():
            return json.loads(cache_path.read_text())
        url = (
            f"{TB_API}/me/accounts/{self.account_code}/workouts/{iso_date}"
            "?organizeBySession=true"
        )
        r = self.session.get(url, headers=self._headers(), timeout=60)
        if r.status_code in (401, 403):
            raise RuntimeError(
                f"TeamBuildr auth failed ({r.status_code}) for {iso_date}. "
                "Sign in at https://app-v3.teambuildr.com/workouts and retry."
            )
        r.raise_for_status()
        data = r.json()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(data, indent=2) + "\n")
        return data

    def load_cached_workout(self, iso_date: str) -> dict | None:
        cache_path = self.cache_dir / f"tb-workout-{iso_date}.json"
        if cache_path.is_file():
            return json.loads(cache_path.read_text())
        return None


def prior_week_monday_sunday(today: date) -> tuple[date, date]:
    """Calendar week Mon–Sun immediately before the week containing ``today``."""
    this_monday = today - timedelta(days=today.weekday())
    last_sunday = this_monday - timedelta(days=1)
    last_monday = last_sunday - timedelta(days=6)
    return last_monday, last_sunday
