"""Hevy private mobile-style API client."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

from curl_cffi import requests as creq
from hevy_unofficial.exercise_catalog import ExerciseCatalogStore

from tb_hevy.auth import (
    HEVY_LOGIN_URL,
    STORE,
    load_cached_hevy_tokens,
    load_hevy_cookie_tokens,
    prompt_browser_login,
    save_hevy_tokens,
)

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

HEVY_CACHE_DIR = STORE / "hevy-cache"
MANIFEST_FILE = STORE / "hevy-teambuildr-sync-ids.json"


@dataclass
class HevyClient:
    session: creq.Session
    tokens: dict
    username: str = ""

    @classmethod
    def authenticate(
        cls,
        *,
        browser: str = "auto",
        allow_refresh: bool = True,
        interactive_login: bool = True,
    ) -> HevyClient:
        session = creq.Session(impersonate="chrome131")
        client = cls(session=session, tokens={})

        for attempt in range(2):
            cached = load_cached_hevy_tokens() if attempt == 0 else None
            if cached:
                account = client._try_account(cached["access_token"])
                if account:
                    client.tokens = cached
                    client.username = account.get("username") or ""
                    return client

            candidates: list[dict] = []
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
                    save_hevy_tokens(tok)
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
                            save_hevy_tokens(refreshed)
                            return client

            if attempt == 0 and interactive_login and prompt_browser_login("Hevy", HEVY_LOGIN_URL):
                continue
            break

        raise RuntimeError(
            f"Hevy session expired. Open {HEVY_LOGIN_URL} in your browser, sign in, then re-run."
        )

    def _headers(self, access_token: str | None = None) -> dict[str, str]:
        tok = access_token or self.tokens["access_token"]
        h = dict(IOS_HEADERS)
        h["Authorization"] = f"Bearer {tok}"
        h["x-client-time"] = f"{time.time():.3f}"
        return h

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
            return r.json()
        return None

    def ensure_custom_exercises(self, custom_specs: dict[str, dict]) -> dict[str, str]:
        """Ensure required custom exercises exist in Hevy; return title -> template_id."""
        r = self.session.get(
            "https://api.hevyapp.com/custom_exercise_templates",
            headers=self._headers(),
            timeout=30,
        )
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
            if cr.status_code >= 400:
                raise RuntimeError(
                    f"Failed to create custom exercise {title!r} ({cr.status_code}): {cr.text[:300]}"
                )
            body = cr.json()
            ex = body["exercise"] if isinstance(body, dict) and "exercise" in body else body
            existing[title] = ex["id"]
        return existing

    def catalog_titles(self, custom_specs: dict[str, dict] | None = None) -> dict[str, str]:
        """Return mapping of Hevy exercise title -> template_id (built-in + custom)."""
        by_title: dict[str, str] = {}
        store = ExerciseCatalogStore(cache_dir=HEVY_CACHE_DIR)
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
        r.raise_for_status()
        return r.json()

    def post_workout(self, payload: dict) -> dict:
        r = self.session.post(
            "https://api.hevyapp.com/workout",
            headers=self._headers(),
            json=payload,
            timeout=30,
        )
        if r.status_code >= 400:
            raise RuntimeError(f"POST /workout failed ({r.status_code}): {r.text[:400]}")
        return r.json() if r.text else {}

    def delete_workout(self, workout_id: str) -> None:
        r = self.session.delete(
            f"https://api.hevyapp.com/workout/{workout_id}",
            headers=self._headers(),
            timeout=30,
        )
        if r.status_code not in (200, 204, 404):
            r.raise_for_status()

    def list_teambuildr_synced_workouts(
        self, *, months: list[tuple[int, int]] | None = None
    ) -> list[dict]:
        """Find Hevy workouts tagged 'Synced from Teambuildr' via calendar API + local manifest."""
        from datetime import date

        if months is None:
            today = date.today()
            months = []
            y, m = today.year, today.month
            for _ in range(7):
                months.append((y, m))
                m -= 1
                if m == 0:
                    m = 12
                    y -= 1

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
                except Exception:
                    continue
                if "Synced from Teambuildr" in (w.get("description") or ""):
                    wid = w.get("id")
                    if wid:
                        found[wid] = w

        for wid in load_manifest_ids():
            if wid in found:
                continue
            try:
                w = self.get_workout(wid)
            except Exception:
                continue
            if "Synced from Teambuildr" in (w.get("description") or ""):
                found[wid] = w
        return list(found.values())


def load_manifest_ids() -> list[str]:
    if not MANIFEST_FILE.is_file():
        return []
    try:
        data = json.loads(MANIFEST_FILE.read_text())
        return [x for x in data if isinstance(x, str)]
    except json.JSONDecodeError:
        return []


def append_manifest_id(workout_id: str) -> None:
    ids = load_manifest_ids()
    if workout_id not in ids:
        ids.append(workout_id)
        MANIFEST_FILE.write_text(json.dumps(ids, indent=2) + "\n")


def clear_manifest() -> None:
    MANIFEST_FILE.write_text("[]\n")


def load_offline_catalog_titles() -> dict[str, str]:
    """Load built-in Hevy titles from local cache (for offline dry-runs)."""
    store = ExerciseCatalogStore(cache_dir=HEVY_CACHE_DIR)
    return {ex["title"]: ex["id"] for ex in store.fetch_and_update()}
