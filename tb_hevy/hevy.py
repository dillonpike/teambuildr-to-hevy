"""Hevy private mobile-style API client."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from curl_cffi import requests as creq
from hevy_unofficial.exercise_catalog import ExerciseCatalogStore

from tb_hevy.auth import (
    HEVY_LOGIN_URL,
    AuthError,
    inspect_token_expiry,
    load_cached_hevy_tokens,
    load_hevy_cookie_tokens,
    prompt_browser_login,
    redact_secrets,
    save_hevy_tokens,
)
from tb_hevy.state import StatePaths

IOS_API_KEY = "klean_kanteen_insulated"
IOS_HEADERS = {
    "x-api-key": IOS_API_KEY,
    "hevy-platform": "ios 26.2",
    "hevy-app-version": "3.1.0",
    "hevy-app-build": "2092238",
    "User-Agent": "Hevy/2092238 CFNetwork/3860.300.31 Darwin/25.2.0",
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
}

PROACTIVE_REFRESH_SECONDS = 120


@dataclass
class HevyClient:
    session: creq.Session
    tokens: dict[str, Any]
    username: str = ""
    paths: StatePaths = field(default_factory=StatePaths.resolve)
    token_source: str = "unknown"

    @classmethod
    def authenticate(
        cls,
        *,
        paths: StatePaths | None = None,
        browser: str = "auto",
        allow_refresh: bool = True,
        interactive_login: bool = True,
    ) -> HevyClient:
        resolved_paths = paths or StatePaths.resolve()
        session = creq.Session(impersonate="chrome131")
        client = cls(session=session, tokens={}, paths=resolved_paths)

        for attempt in range(2):
            cached = load_cached_hevy_tokens(resolved_paths) if attempt == 0 else None
            if cached:
                exp = inspect_token_expiry(
                    cached, warn_within_seconds=PROACTIVE_REFRESH_SECONDS
                )
                # Proactively refresh before expiry (or when already expired) if refresh_token is present
                if allow_refresh and cached.get("refresh_token") and (
                    exp["expired"] or exp["expiring_soon"]
                ):
                    refreshed = client._refresh(cached)
                    if refreshed:
                        account = client._try_account(refreshed["access_token"])
                        if account:
                            client.tokens = refreshed
                            client.username = account.get("username") or ""
                            client.token_source = f"refreshed:{resolved_paths.hevy_token_file}"
                            save_hevy_tokens(resolved_paths, refreshed)
                            return client

                account = client._try_account(cached["access_token"])
                if account:
                    client.tokens = cached
                    client.username = account.get("username") or ""
                    client.token_source = f"file:{resolved_paths.hevy_token_file}"
                    return client

            candidates: list[dict[str, Any]] = []
            if cached:
                candidates.append(cached)
            candidates.extend(load_hevy_cookie_tokens(browser=browser))

            for tok in candidates:
                if tok is cached:
                    continue
                account = client._try_account(tok["access_token"])
                if account:
                    client.tokens = tok
                    client.username = account.get("username") or ""
                    client.token_source = f"browser:{browser}"
                    save_hevy_tokens(resolved_paths, tok)
                    return client

            if allow_refresh:
                for tok in candidates:
                    if not tok.get("refresh_token"):
                        continue
                    refreshed = client._refresh(tok)
                    if refreshed:
                        account = client._try_account(refreshed["access_token"])
                        if account:
                            client.tokens = refreshed
                            client.username = account.get("username") or ""
                            client.token_source = "refreshed"
                            save_hevy_tokens(resolved_paths, refreshed)
                            return client

            if attempt == 0 and interactive_login and prompt_browser_login("Hevy", HEVY_LOGIN_URL):
                continue
            break

        raise AuthError(
            f"Hevy session missing or expired. Sign in at {HEVY_LOGIN_URL} or bootstrap "
            f"{resolved_paths.hevy_token_file} and retry."
        )

    def _headers(self, access_token: str | None = None) -> dict[str, str]:
        tok = access_token or self.tokens["access_token"]
        h = dict(IOS_HEADERS)
        h["Authorization"] = f"Bearer {tok}"
        h["x-client-time"] = f"{time.time():.3f}"
        return h

    def _check_auth(self, r: Any, context: str) -> None:
        if r.status_code in (401, 403):
            raise AuthError(
                f"Hevy auth failed ({r.status_code}) during {context}. Re-authenticate and retry."
            )

    def _try_account(self, access_token: str) -> dict | None:
        r = self.session.get(
            "https://api.hevyapp.com/user/account",
            headers=self._headers(access_token),
            timeout=20,
        )
        if r.status_code == 200:
            return r.json()
        return None

    def _refresh(self, tok: dict) -> dict | None:
        r = self.session.post(
            "https://api.hevyapp.com/auth/refresh_token",
            headers=self._headers(tok["access_token"]),
            json={"refresh_token": tok["refresh_token"]},
            timeout=20,
        )
        if r.status_code == 200:
            body = r.json()
            if isinstance(body, dict) and body.get("access_token"):
                # Preserve refresh_token if server omitted it (though Hevy rotates it)
                if not body.get("refresh_token") and tok.get("refresh_token"):
                    body["refresh_token"] = tok["refresh_token"]
                return body
        return None

    def auth_status(self) -> dict[str, Any]:
        """Return non-secret auth identity and expiry details."""
        exp = inspect_token_expiry(self.tokens, warn_within_seconds=PROACTIVE_REFRESH_SECONDS)
        return {
            "valid": True,
            "username": self.username,
            "source": self.token_source,
            "has_refresh_token": exp["has_refresh_token"],
            "expires_at": exp["expires_at"],
            "seconds_remaining": exp["seconds_remaining"],
            "expiring_soon": exp["expiring_soon"],
        }

    def ensure_custom_exercises(self, custom_specs: dict[str, dict]) -> dict[str, str]:
        """Ensure required custom exercises exist in Hevy; return title -> template_id."""
        r = self.session.get(
            "https://api.hevyapp.com/custom_exercise_templates",
            headers=self._headers(),
            timeout=30,
        )
        self._check_auth(r, "GET /custom_exercise_templates")
        r.raise_for_status()
        existing = {
            ex["title"]: ex["id"]
            for ex in r.json()
            if ex.get("title") and not ex.get("is_archived")
        }
        for title, spec in custom_specs.items():
            if title in existing:
                continue
            payload = {"title": title, **spec}
            cr = self.session.post(
                "https://api.hevyapp.com/custom_exercise_template",
                headers=self._headers(),
                json={"exercise": payload},
                timeout=30,
            )
            self._check_auth(cr, f"POST /custom_exercise_template ({title})")
            if cr.status_code >= 400:
                raise RuntimeError(
                    redact_secrets(
                        f"Failed to create custom exercise {title!r} ({cr.status_code}): {cr.text[:300]}"
                    )
                )
            body = cr.json()
            ex = body["exercise"] if isinstance(body, dict) and "exercise" in body else body
            existing[title] = ex["id"]
        return existing

    def catalog_titles(self, custom_specs: dict[str, dict] | None = None) -> dict[str, str]:
        """Return mapping of Hevy exercise title -> template_id (built-in + custom)."""
        by_title: dict[str, str] = {}
        self.paths.ensure_dirs()
        store = ExerciseCatalogStore(cache_dir=self.paths.hevy_cache_dir)
        for ex in store.fetch_and_update():
            by_title.setdefault(ex["title"], ex["id"])
        if custom_specs:
            by_title.update(self.ensure_custom_exercises(custom_specs))
        else:
            r = self.session.get(
                "https://api.hevyapp.com/custom_exercise_templates",
                headers=self._headers(),
                timeout=30,
            )
            self._check_auth(r, "GET /custom_exercise_templates")
            if r.status_code == 200:
                for ex in r.json():
                    if ex.get("title") and not ex.get("is_archived"):
                        by_title[ex["title"]] = ex["id"]
        return by_title

    def calendar_workouts(self, year: int, month: int) -> list[dict]:
        """GET /user_calendar_workouts/{year}/{month}."""
        r = self.session.get(
            f"https://api.hevyapp.com/user_calendar_workouts/{year}/{month}",
            headers=self._headers(),
            timeout=30,
        )
        self._check_auth(r, f"GET /user_calendar_workouts/{year}/{month}")
        if r.status_code != 200:
            return []
        data = r.json()
        return data if isinstance(data, list) else []

    def get_workout(self, workout_id: str) -> dict:
        r = self.session.get(
            f"https://api.hevyapp.com/workout/{workout_id}",
            headers=self._headers(),
            timeout=30,
        )
        self._check_auth(r, f"GET /workout/{workout_id}")
        r.raise_for_status()
        return r.json()

    def workout_exists(self, workout_id: str) -> bool:
        r = self.session.get(
            f"https://api.hevyapp.com/workout/{workout_id}",
            headers=self._headers(),
            timeout=30,
        )
        self._check_auth(r, f"GET /workout/{workout_id}")
        if r.status_code == 404:
            return False
        r.raise_for_status()
        return True

    def post_workout(self, payload: dict) -> dict:
        r = self.session.post(
            "https://api.hevyapp.com/workout",
            headers=self._headers(),
            json=payload,
            timeout=30,
        )
        self._check_auth(r, "POST /workout")
        if r.status_code >= 400:
            raise RuntimeError(
                redact_secrets(f"POST /workout failed ({r.status_code}): {r.text[:400]}")
            )
        return r.json() if r.text else {}

    def delete_workout(self, workout_id: str) -> None:
        r = self.session.delete(
            f"https://api.hevyapp.com/workout/{workout_id}",
            headers=self._headers(),
            timeout=30,
        )
        self._check_auth(r, f"DELETE /workout/{workout_id}")
        if r.status_code not in (200, 204, 404):
            r.raise_for_status()

    def list_workouts_in_months(self, months: list[tuple[int, int]]) -> list[dict]:
        """Fetch full workout objects for all workouts in the given (year, month) tuples."""
        found: dict[str, dict] = {}
        seen_short: set[str] = set()
        for y, m in months:
            for item in self.calendar_workouts(y, m):
                sid = item.get("workout_short_id")
                if not sid or sid in seen_short:
                    continue
                seen_short.add(sid)
                try:
                    w = self.get_workout(sid)
                except AuthError:
                    raise
                except Exception:
                    continue
                wid = w.get("id")
                if wid:
                    found[wid] = w
        return list(found.values())


def load_offline_catalog_titles(paths: StatePaths | None = None) -> dict[str, str]:
    """Load built-in Hevy titles from local cache (for offline dry-runs)."""
    resolved = paths or StatePaths.resolve()
    resolved.ensure_dirs()
    store = ExerciseCatalogStore(cache_dir=resolved.hevy_cache_dir)
    return {ex["title"]: ex["id"] for ex in store.fetch_and_update()}
