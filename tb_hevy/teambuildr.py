"""TeamBuildr API client with monthly overview discovery, recent-window cache freshness, and token refresh."""

from __future__ import annotations

import calendar
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from curl_cffi import requests as creq

from tb_hevy.auth import (
    TEAMBUILDR_LOGIN_URL,
    AuthError,
    inspect_token_expiry,
    load_teambuildr_token_bundle,
    prompt_browser_login,
    redact_secrets,
    save_tb_tokens,
)
from tb_hevy.state import StatePaths, atomic_write_json

TB_API = "https://api.teambuildr.com"
DEFAULT_RECENT_REFRESH_DAYS = 14
TB_EXPIRY_WARN_SECONDS = 3 * 86400


@dataclass
class TeambuildrClient:
    session: creq.Session
    access_token: str
    account_code: int
    paths: StatePaths = field(default_factory=StatePaths.resolve)
    token_bundle: dict[str, Any] = field(default_factory=dict)
    token_source: str = "unknown"
    user_email: str = ""

    @property
    def cache_dir(self) -> Path:
        return self.paths.tb_cache_dir

    @classmethod
    def from_browser(
        cls,
        *,
        paths: StatePaths | None = None,
        browser: str = "auto",
        interactive_login: bool = True,
        account_code: int | None = None,
        allow_refresh: bool = True,
    ) -> TeambuildrClient:
        resolved_paths = paths or StatePaths.resolve()
        session = creq.Session(impersonate="chrome131")

        for attempt in range(2):
            bundle, source = load_teambuildr_token_bundle(
                paths=resolved_paths,
                browser=browser,
            )
            if bundle and bundle.get("access_token"):
                exp = inspect_token_expiry(bundle, warn_within_seconds=TB_EXPIRY_WARN_SECONDS)
                if allow_refresh and bundle.get("refresh_token") and (
                    exp["expired"] or exp["expiring_soon"]
                ):
                    refreshed = cls._try_refresh(session, bundle)
                    if refreshed:
                        bundle = refreshed
                        source = f"refreshed:{resolved_paths.tb_token_file}"
                        save_tb_tokens(resolved_paths, bundle)

                try:
                    me = cls._fetch_me(session, bundle["access_token"])
                    code = account_code
                    if code is None:
                        env_acct = os.environ.get("TEAMBUILDR_ACCOUNT_CODE")
                        code = int(env_acct) if env_acct else int(me["accountCode"])
                    # Persist browser-extracted token bundle into state dir for unattended reuse
                    if source.startswith("browser:"):
                        save_tb_tokens(resolved_paths, bundle)
                    client = cls(
                        session=session,
                        access_token=bundle["access_token"],
                        account_code=code,
                        paths=resolved_paths,
                        token_bundle=bundle,
                        token_source=source,
                        user_email=str(me.get("email") or ""),
                    )
                    client._warn_if_expiring()
                    return client
                except AuthError:
                    # Try OAuth refresh on 401/403 if refresh_token + client credentials are available
                    if allow_refresh and bundle.get("refresh_token"):
                        refreshed = cls._try_refresh(session, bundle)
                        if refreshed:
                            save_tb_tokens(resolved_paths, refreshed)
                            me = cls._fetch_me(session, refreshed["access_token"])
                            code = account_code or int(
                                os.environ.get("TEAMBUILDR_ACCOUNT_CODE") or me["accountCode"]
                            )
                            return cls(
                                session=session,
                                access_token=refreshed["access_token"],
                                account_code=code,
                                paths=resolved_paths,
                                token_bundle=refreshed,
                                token_source=f"refreshed:{resolved_paths.tb_token_file}",
                                user_email=str(me.get("email") or ""),
                            )
                    if (
                        attempt == 0
                        and interactive_login
                        and prompt_browser_login("TeamBuildr", TEAMBUILDR_LOGIN_URL)
                    ):
                        continue
                    raise

            if (
                attempt == 0
                and interactive_login
                and prompt_browser_login("TeamBuildr", TEAMBUILDR_LOGIN_URL)
            ):
                continue
            break

        raise AuthError(
            f"TeamBuildr session missing or expired. Sign in at {TEAMBUILDR_LOGIN_URL}, "
            f"set TEAMBUILDR_ACCESS_TOKEN, or bootstrap {resolved_paths.tb_token_file}."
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
    def _try_refresh(cls, session: creq.Session, bundle: dict[str, Any]) -> dict[str, Any] | None:
        """Refresh TeamBuildr OAuth token via POST /oauth/token if client credentials are provided."""
        refresh_token = bundle.get("refresh_token")
        client_id = os.environ.get("TEAMBUILDR_CLIENT_ID") or bundle.get("client_id")
        client_secret = os.environ.get("TEAMBUILDR_CLIENT_SECRET") or bundle.get("client_secret")
        if not (refresh_token and client_id and client_secret):
            return None
        r = session.post(
            f"{TB_API}/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
            },
            headers={
                "Origin": "https://app-v3.teambuildr.com",
                "Referer": "https://app-v3.teambuildr.com/",
            },
            timeout=20,
        )
        if r.status_code != 200:
            return None
        body = r.json()
        if not isinstance(body, dict) or not body.get("access_token"):
            return None
        updated = dict(bundle)
        updated["access_token"] = body["access_token"]
        if body.get("refresh_token"):
            updated["refresh_token"] = body["refresh_token"]
        if isinstance(body.get("expires_in"), (int, float)):
            exp_dt = datetime.now(timezone.utc) + timedelta(seconds=int(body["expires_in"]))
            updated["expires_at"] = exp_dt.isoformat()
        return updated

    @classmethod
    def _fetch_me(cls, session: creq.Session, access_token: str) -> dict[str, Any]:
        r = session.get(f"{TB_API}/me", headers=cls._build_headers(access_token), timeout=20)
        if r.status_code in (401, 403):
            raise AuthError(
                "TeamBuildr session expired or forbidden. "
                "Sign in at https://app-v3.teambuildr.com/workouts or refresh your token file."
            )
        r.raise_for_status()
        me = r.json()
        if not isinstance(me, dict) or me.get("accountCode") is None:
            raise RuntimeError(
                "Could not discover TeamBuildr accountCode from /me. "
                "Set TEAMBUILDR_ACCOUNT_CODE env var."
            )
        return me

    def _warn_if_expiring(self) -> None:
        exp = inspect_token_expiry(self.token_bundle, warn_within_seconds=TB_EXPIRY_WARN_SECONDS)
        if exp["expiring_soon"] and exp["seconds_remaining"] is not None:
            hours = exp["seconds_remaining"] / 3600
            print(
                f"WARNING: TeamBuildr access token expires in {hours:.1f} hours ({exp['expires_at']}).",
                file=sys.stderr,
            )

    def auth_status(self) -> dict[str, Any]:
        """Return non-secret auth identity and expiry details."""
        exp = inspect_token_expiry(self.token_bundle, warn_within_seconds=TB_EXPIRY_WARN_SECONDS)
        return {
            "valid": True,
            "account_code": self.account_code,
            "email": self.user_email or None,
            "source": self.token_source,
            "has_refresh_token": exp["has_refresh_token"],
            "issued_at": exp["issued_at"],
            "expires_at": exp["expires_at"],
            "seconds_remaining": exp["seconds_remaining"],
            "expiring_soon": exp["expiring_soon"],
        }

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
                raise AuthError(
                    "TeamBuildr session expired or forbidden during /workouts/overview."
                )
            if r.status_code >= 400:
                raise RuntimeError(
                    redact_secrets(
                        f"TeamBuildr /workouts/overview failed ({r.status_code}): {r.text[:300]}"
                    )
                )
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

    def should_refresh_date(
        self,
        iso_date: str,
        *,
        refresh: bool = False,
        recent_refresh_days: int = DEFAULT_RECENT_REFRESH_DAYS,
        today: date | None = None,
    ) -> bool:
        if refresh:
            return True
        if recent_refresh_days <= 0:
            return False
        ref_today = today or date.today()
        cutoff = ref_today - timedelta(days=recent_refresh_days)
        try:
            d = date.fromisoformat(iso_date)
        except ValueError:
            return True
        return d >= cutoff

    def fetch_workout(
        self,
        iso_date: str,
        *,
        refresh: bool = False,
        recent_refresh_days: int = DEFAULT_RECENT_REFRESH_DAYS,
        today: date | None = None,
    ) -> dict:
        cache_path = self.cache_dir / f"tb-workout-{iso_date}.json"
        must_fetch = self.should_refresh_date(
            iso_date,
            refresh=refresh,
            recent_refresh_days=recent_refresh_days,
            today=today,
        )
        if not must_fetch and cache_path.is_file():
            return json.loads(cache_path.read_text())
        url = (
            f"{TB_API}/me/accounts/{self.account_code}/workouts/{iso_date}"
            "?organizeBySession=true"
        )
        r = self.session.get(url, headers=self._headers(), timeout=60)
        if r.status_code in (401, 403):
            raise AuthError(f"TeamBuildr auth failed ({r.status_code}) for {iso_date}.")
        if r.status_code >= 400:
            raise RuntimeError(
                redact_secrets(
                    f"TeamBuildr /workouts/{iso_date} failed ({r.status_code}): {r.text[:300]}"
                )
            )
        data = r.json()
        self.paths.ensure_dirs()
        atomic_write_json(cache_path, data, mode=0o600)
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


def last_n_days_range(today: date, days: int) -> tuple[date, date]:
    """Rolling window of ``days`` calendar days ending on ``today`` (inclusive)."""
    if days < 1:
        raise ValueError("--last-days must be >= 1")
    return today - timedelta(days=days - 1), today
