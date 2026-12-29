"""Sync orchestration: date ranges, unified state dedupe, changed-since-sync, purge, and state rebuild."""

from __future__ import annotations

import contextlib
import json
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from tb_hevy.hevy import HevyClient, load_offline_catalog_titles
from tb_hevy.mapping import MappingConfig, UnmappedExerciseError
from tb_hevy.state import (
    StatePaths,
    all_tracked_hevy_ids,
    compute_tb_payload_hash,
    empty_state,
    load_state,
    record_synced_entry,
    save_state,
    state_lock,
)
from tb_hevy.teambuildr import DEFAULT_RECENT_REFRESH_DAYS, TeambuildrClient
from tb_hevy.transform import TransformedWorkout, transform_assignment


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


def purge_teambuildr_workouts(
    hevy: HevyClient,
    paths: StatePaths,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Delete all Hevy workouts tracked in unified state.json (no description marker needed)."""
    lock_ctx = contextlib.nullcontext() if dry_run else state_lock(paths.lock_file)
    with lock_ctx:
        state = load_state(paths)
        ids = all_tracked_hevy_ids(state)
        if not dry_run:
            for wid in ids:
                hevy.delete_workout(wid)
            save_state(paths, empty_state())
    return {"purged": len(ids), "ids": ids, "dry_run": dry_run}


def sync_range(
    tb: TeambuildrClient | None,
    hevy: HevyClient | None,
    start: date,
    end: date,
    tz: ZoneInfo,
    *,
    paths: StatePaths | None = None,
    dry_run: bool = False,
    refresh_tb: bool = False,
    recent_refresh_days: int = DEFAULT_RECENT_REFRESH_DAYS,
    offline_cache_only: bool = False,
    workout_name: str | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    resolved_paths = paths or StatePaths.resolve()
    config = MappingConfig.load()
    ref_today = today or datetime.now(tz).date()

    lock_ctx = (
        contextlib.nullcontext()
        if (dry_run or offline_cache_only or hevy is None)
        else state_lock(resolved_paths.lock_file)
    )
    with lock_ctx:
        state = load_state(resolved_paths)
        entries: dict[str, dict[str, Any]] = state.get("entries") or {}

        if hevy is not None:
            by_title = hevy.catalog_titles(config.custom_exercises if not dry_run else None)
            if dry_run:
                for title in config.custom_exercises:
                    by_title.setdefault(title, f"custom:{title}")
        else:
            by_title = load_offline_catalog_titles(resolved_paths)
            for title in config.custom_exercises:
                by_title.setdefault(title, f"custom:{title}")

        if offline_cache_only or tb is None:
            assign_dates = sorted(
                p.stem.replace("tb-workout-", "")
                for p in resolved_paths.tb_cache_dir.glob("tb-workout-*.json")
                if start.isoformat() <= p.stem.replace("tb-workout-", "") <= end.isoformat()
            )
        else:
            assign_dates = tb.active_assignment_dates(start, end)

        results: list[dict[str, Any]] = []
        account_code = tb.account_code if tb is not None else None

        for iso in assign_dates:
            existing = entries.get(iso)
            already_in_hevy = False
            if existing and existing.get("hevy_id"):
                if hevy is not None and not offline_cache_only:
                    already_in_hevy = hevy.workout_exists(existing["hevy_id"])
                else:
                    already_in_hevy = True

            # Always load/fetch TeamBuildr payload so we can detect changed-since-sync
            if offline_cache_only or tb is None:
                cache_path = resolved_paths.tb_cache_dir / f"tb-workout-{iso}.json"
                raw = json.loads(cache_path.read_text())
            else:
                raw = tb.fetch_workout(
                    iso,
                    refresh=refresh_tb,
                    recent_refresh_days=recent_refresh_days,
                    today=ref_today,
                )
            current_hash = compute_tb_payload_hash(raw)

            if already_in_hevy and existing is not None:
                stored_hash = existing.get("tb_hash")
                if stored_hash and stored_hash != current_hash:
                    results.append(
                        {
                            "assigned": iso,
                            "status": "changed_since_sync",
                            "hevy_id": existing["hevy_id"],
                            "detail": "TeamBuildr payload changed since last sync (not re-posted)",
                        }
                    )
                else:
                    # Backfill missing hash for migrated legacy entries on non-dry runs
                    if not stored_hash and not dry_run and hevy is not None:
                        existing["tb_hash"] = current_hash
                        save_state(resolved_paths, state)
                    results.append(
                        {
                            "assigned": iso,
                            "status": "skip",
                            "hevy_id": existing["hevy_id"],
                            "detail": "already in Hevy",
                        }
                    )
                continue

            try:
                workout, skip_reason = transform_assignment(
                    raw,
                    iso,
                    config,
                    by_title,
                    tz,
                    workout_name=workout_name,
                    account_code=account_code,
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
                        "tb_hash": current_hash,
                    }
                )
            else:
                out = hevy.post_workout(workout.payload)
                wid = out.get("id")
                if wid:
                    record_synced_entry(
                        state,
                        iso,
                        wid,
                        tb_hash=current_hash,
                        hevy_name=workout.name,
                    )
                    save_state(resolved_paths, state)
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


def _hevy_exercise_signature(hevy_workout: dict) -> tuple[list[str], int]:
    titles: list[str] = []
    total_sets = 0
    for ex in hevy_workout.get("exercises") or []:
        t = (ex.get("title") or "").strip().lower()
        if t:
            titles.append(t)
        total_sets += len(ex.get("sets") or [])
    return titles, total_sets


def _tb_exercise_signature(tw: TransformedWorkout) -> tuple[list[str], int]:
    ex_list = tw.payload["workout"]["exercises"]
    titles = [(ex.get("title") or "").strip().lower() for ex in ex_list if ex.get("title")]
    total_sets = sum(len(ex.get("sets") or []) for ex in ex_list)
    return titles, total_sets


def score_hevy_match(
    tw: TransformedWorkout,
    hevy_workout: dict,
    tz: ZoneInfo,
) -> float:
    """Compute similarity score in [0.0, 1.0] between a transformed TB workout and a Hevy workout."""
    start_ts = hevy_workout.get("start_time")
    if not isinstance(start_ts, (int, float)):
        return 0.0
    hevy_date = datetime.fromtimestamp(start_ts, tz).date()
    tb_date = date.fromisoformat(tw.session_date)
    day_diff = abs((hevy_date - tb_date).days)
    if day_diff > 2:
        return 0.0

    # Date score (0.35 weight)
    date_score = 1.0 if day_diff == 0 else (0.5 if day_diff == 1 else 0.15)

    # Exercise Jaccard overlap (0.45 weight)
    tb_titles, tb_sets = _tb_exercise_signature(tw)
    hv_titles, hv_sets = _hevy_exercise_signature(hevy_workout)
    tb_set, hv_set = set(tb_titles), set(hv_titles)
    if not tb_set or not hv_set:
        ex_score = 0.0
    else:
        ex_score = len(tb_set & hv_set) / len(tb_set | hv_set)

    # Set count proximity (0.10 weight)
    if max(tb_sets, hv_sets) == 0:
        sets_score = 1.0
    else:
        sets_score = 1.0 - min(abs(tb_sets - hv_sets) / max(tb_sets, hv_sets), 1.0)

    # Name similarity (0.10 weight)
    hv_name = (hevy_workout.get("name") or "").strip().lower()
    tb_name = tw.name.strip().lower()
    if hv_name == tb_name:
        name_score = 1.0
    elif tb_name.split(" - ")[0] and tb_name.split(" - ")[0] in hv_name:
        name_score = 0.6
    else:
        name_score = 0.0

    return round(0.35 * date_score + 0.45 * ex_score + 0.10 * sets_score + 0.10 * name_score, 4)


def rebuild_state(
    tb: TeambuildrClient,
    hevy: HevyClient,
    start: date,
    end: date,
    tz: ZoneInfo,
    paths: StatePaths,
    *,
    apply: bool = False,
    refresh_tb: bool = False,
    recent_refresh_days: int = DEFAULT_RECENT_REFRESH_DAYS,
) -> dict[str, Any]:
    """Match existing Hevy workouts to TeamBuildr assignments and optionally write state.json."""
    config = MappingConfig.load()
    by_title = hevy.catalog_titles(None)
    for title in config.custom_exercises:
        by_title.setdefault(title, f"custom:{title}")

    months = _months_covering(start - timedelta(days=2), end + timedelta(days=2))
    hevy_workouts = hevy.list_workouts_in_months(months)
    assign_dates = tb.active_assignment_dates(start, end)

    matched: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    unmatched: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    claimed_hevy_ids: set[str] = set()
    to_write: list[tuple[str, str, str, str]] = []

    for iso in assign_dates:
        raw = tb.fetch_workout(
            iso,
            refresh=refresh_tb,
            recent_refresh_days=recent_refresh_days,
        )
        try:
            tw, skip_reason = transform_assignment(
                raw, iso, config, by_title, tz, account_code=tb.account_code
            )
        except UnmappedExerciseError as exc:
            errors.append({"assigned": iso, "detail": str(exc)})
            continue

        if tw is None:
            continue

        scored: list[tuple[float, dict]] = []
        for hw in hevy_workouts:
            wid = hw.get("id")
            if not wid or wid in claimed_hevy_ids:
                continue
            sc = score_hevy_match(tw, hw, tz)
            if sc >= 0.35:
                scored.append((sc, hw))
        scored.sort(key=lambda pair: pair[0], reverse=True)

        if not scored:
            unmatched.append(
                {
                    "assigned": iso,
                    "session_date": tw.session_date,
                    "expected_name": tw.name,
                }
            )
            continue

        top_score, top_hw = scored[0]
        runner_up = scored[1][0] if len(scored) > 1 else 0.0
        if top_score >= 0.65 and (top_score - runner_up) >= 0.15:
            wid = top_hw["id"]
            claimed_hevy_ids.add(wid)
            tb_hash = compute_tb_payload_hash(raw)
            to_write.append((iso, wid, tb_hash, top_hw.get("name") or tw.name))
            matched.append(
                {
                    "assigned": iso,
                    "hevy_id": wid,
                    "hevy_name": top_hw.get("name"),
                    "score": top_score,
                }
            )
        else:
            ambiguous.append(
                {
                    "assigned": iso,
                    "session_date": tw.session_date,
                    "expected_name": tw.name,
                    "candidates": [
                        {
                            "hevy_id": hw.get("id"),
                            "hevy_name": hw.get("name"),
                            "score": sc,
                        }
                        for sc, hw in scored[:3]
                    ],
                }
            )

    wrote = False
    if apply and to_write:
        with state_lock(paths.lock_file):
            state = load_state(paths)
            for iso, wid, tb_hash, hevy_name in to_write:
                record_synced_entry(
                    state,
                    iso,
                    wid,
                    tb_hash=tb_hash,
                    hevy_name=hevy_name,
                )
            save_state(paths, state)
        wrote = True

    return {
        "dry_run": not apply,
        "wrote_state": wrote,
        "state_file": str(paths.state_file),
        "matched_count": len(matched),
        "ambiguous_count": len(ambiguous),
        "unmatched_count": len(unmatched),
        "error_count": len(errors),
        "matched": matched,
        "ambiguous": ambiguous,
        "unmatched": unmatched,
        "errors": errors,
    }
