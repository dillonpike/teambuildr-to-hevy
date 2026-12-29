"""Sync orchestration: date ranges, idempotency, purge, and offline dry-runs."""

from __future__ import annotations

import json
import re
from datetime import date
from zoneinfo import ZoneInfo

from tb_hevy.auth import STORE
from tb_hevy.hevy import (
    HevyClient,
    append_manifest_id,
    clear_manifest,
    load_manifest_ids,
    load_offline_catalog_titles,
)
from tb_hevy.mapping import MappingConfig, UnmappedExerciseError
from tb_hevy.teambuildr import TeambuildrClient
from tb_hevy.transform import transform_assignment

_ASSIGNED_RE = re.compile(r"assigned (\d{4}-\d{2}-\d{2})")
SYNC_STATE_FILE = STORE / "sync-state.json"


def _load_sync_state() -> dict[str, str]:
    """Return mapping of assign_date (YYYY-MM-DD) -> hevy_workout_id."""
    if not SYNC_STATE_FILE.is_file():
        return {}
    try:
        data = json.loads(SYNC_STATE_FILE.read_text())
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except json.JSONDecodeError:
        pass
    return {}


def _save_sync_state(state: dict[str, str]) -> None:
    SYNC_STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def _months_covering(start: date, end: date) -> list[tuple[int, int]]:
    months: list[tuple[int, int]] = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        months.append((y, m))
        m += 1
        if m > 12:
            m = 1
            y += 1
    return months


def _synced_assignment_dates(hevy: HevyClient, start: date, end: date) -> set[str]:
    seen: set[str] = set()
    for w in hevy.list_teambuildr_synced_workouts(months=_months_covering(start, end)):
        desc = w.get("description") or ""
        for m in _ASSIGNED_RE.finditer(desc):
            seen.add(m.group(1))
    # Also include local sync-state.json entries (needed when descriptions are blank)
    state = _load_sync_state()
    for assign_iso, wid in state.items():
        if start.isoformat() <= assign_iso <= end.isoformat():
            try:
                hevy.get_workout(wid)
                seen.add(assign_iso)
            except Exception:
                continue
    return seen


def purge_teambuildr_workouts(hevy: HevyClient, *, dry_run: bool = False) -> dict:
    synced = hevy.list_teambuildr_synced_workouts()
    ids = [w["id"] for w in synced if w.get("id")]
    for wid in load_manifest_ids():
        if wid not in ids:
            ids.append(wid)
    for wid in _load_sync_state().values():
        if wid and wid not in ids:
            ids.append(wid)
    if not dry_run:
        for wid in ids:
            hevy.delete_workout(wid)
        clear_manifest()
        _save_sync_state({})
    return {"purged": len(ids), "ids": ids, "dry_run": dry_run}


def sync_range(
    tb: TeambuildrClient | None,
    hevy: HevyClient | None,
    start: date,
    end: date,
    tz: ZoneInfo,
    *,
    dry_run: bool = False,
    refresh_tb: bool = False,
    offline_cache_only: bool = False,
    workout_name: str | None = None,
) -> list[dict]:
    config = MappingConfig.load()

    if hevy is not None:
        by_title = hevy.catalog_titles(config.custom_exercises if not dry_run else None)
        if dry_run:
            for title in config.custom_exercises:
                by_title.setdefault(title, f"custom:{title}")
        already = _synced_assignment_dates(hevy, start, end)
    else:
        by_title = load_offline_catalog_titles()
        for title in config.custom_exercises:
            by_title.setdefault(title, f"custom:{title}")
        already = set()

    if offline_cache_only or tb is None:
        from tb_hevy.teambuildr import DEFAULT_CACHE_DIR

        assign_dates = sorted(
            p.stem.replace("tb-workout-", "")
            for p in DEFAULT_CACHE_DIR.glob("tb-workout-*.json")
            if start.isoformat() <= p.stem.replace("tb-workout-", "") <= end.isoformat()
        )
    else:
        assign_dates = tb.active_assignment_dates(start, end)

    results: list[dict] = []
    for iso in assign_dates:
        if iso in already:
            results.append({"assigned": iso, "status": "skip", "detail": "already in Hevy"})
            continue

        if offline_cache_only or tb is None:
            from tb_hevy.teambuildr import DEFAULT_CACHE_DIR
            import json

            raw = json.loads((DEFAULT_CACHE_DIR / f"tb-workout-{iso}.json").read_text())
        else:
            raw = tb.fetch_workout(iso, refresh=refresh_tb)

        try:
            workout, skip_reason = transform_assignment(
                raw, iso, config, by_title, tz, workout_name=workout_name
            )
        except UnmappedExerciseError as exc:
            results.append({"assigned": iso, "status": "error", "detail": str(exc)})
            continue

        if workout is None:
            results.append({"assigned": iso, "status": "skip", "detail": skip_reason})
            continue

        if dry_run or hevy is None:
            results.append(
                {
                    "assigned": iso,
                    "session_date": workout.session_date,
                    "trained_dates": workout.trained_dates,
                    "status": "dry_run",
                    "hevy_name": workout.name,
                    "exercises": workout.exercises,
                }
            )
        else:
            out = hevy.post_workout(workout.payload)
            wid = out.get("id")
            if wid:
                append_manifest_id(wid)
                state = _load_sync_state()
                state[iso] = wid
                _save_sync_state(state)
            already.add(iso)
            results.append(
                {
                    "assigned": iso,
                    "session_date": workout.session_date,
                    "trained_dates": workout.trained_dates,
                    "status": "logged",
                    "hevy_name": workout.name,
                    "hevy_id": wid,
                    "exercises": workout.exercises,
                }
            )
    return results
