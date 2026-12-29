"""Transform one TeamBuildr assignment JSON into a Hevy workout payload."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from tb_hevy.mapping import MappingConfig, infer_workout_name

DEFAULT_TZ = "Australia/Sydney"
CLIENT_ID_NAMESPACE = uuid.UUID("6e3c9c24-8e6f-4d1f-9a5d-2c5f9b4d1a01")


def deterministic_client_id(assign_date: str, account_code: int | str | None = None) -> str:
    """Deterministic RFC-4122 UUIDv5 for (account_code, assign_date) to aid idempotency."""
    acct = str(account_code) if account_code is not None else "default"
    return str(uuid.uuid5(CLIENT_ID_NAMESPACE, f"teambuildr-to-hevy:{acct}:{assign_date}"))


@dataclass
class TransformedWorkout:
    assign_date: str
    session_date: str
    trained_dates: list[str]
    name: str
    exercises: list[str]
    payload: dict


def parse_tb_timestamp(raw: str | None, tz: ZoneInfo) -> datetime | None:
    if not raw:
        return None
    return (
        datetime.strptime(raw, "%B %d, %Y %H:%M:%S")
        .replace(tzinfo=ZoneInfo("America/New_York"))
        .astimezone(tz)
    )


def _tb_item_name(item: dict) -> str:
    ex = item.get("exercise") or {}
    return (ex.get("name") or item.get("title") or "").strip()


def _is_lift_item(item: dict) -> bool:
    ex = item.get("exercise") or {}
    ex_type = ex.get("type") or item.get("type")
    return ex_type == "L" and bool(item.get("tableData"))


def _is_completed_circuit_item(item: dict) -> bool:
    ex = item.get("exercise") or {}
    ex_type = ex.get("type") or item.get("type")
    return ex_type == "C" and bool(item.get("fullyCompleted"))


def _build_default_sets(specs: list[dict]) -> list[dict]:
    sets: list[dict] = []
    for spec in specs:
        sets.append(
            {
                "index": len(sets),
                "completed": True,
                "indicator": "normal",
                "weight": spec.get("weight"),
                "reps": spec.get("reps"),
                "distance": None,
                "duration": spec.get("duration"),
            }
        )
    return sets


def _parse_int(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return int(raw)
    s = str(raw).strip()
    if not s or s.upper() == "AMAP":
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _parse_weight(raw: object) -> int | float | None:
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        val = float(s)
    except ValueError:
        return None
    return int(val) if val == int(val) else val


def _extract_logged_sets(rows: list[dict]) -> list[dict]:
    sets: list[dict] = []
    for row in rows:
        vals = {v["valueName"]: v for v in row.get("values") or []}
        w_raw = vals.get("primary1", {}).get("value")
        r_raw = vals.get("reps", {}).get("value")
        r_desc = (vals.get("reps", {}).get("valueDescription") or "").strip()

        weight = _parse_weight(w_raw)
        if r_desc == "Secs":
            reps = None
            duration = _parse_int(r_raw)
        else:
            reps = _parse_int(r_raw)
            duration = None

        # Skip completely empty/unlogged sets (e.g. AMAP placeholders with no data)
        if weight is None and reps is None and duration is None:
            continue

        sets.append(
            {
                "index": len(sets),
                "completed": True,
                "indicator": "normal",
                "weight": weight,
                "reps": reps,
                "distance": None,
                "duration": duration,
            }
        )
    return sets


def _build_exercise_notes(item: dict, rows: list[dict], note_prefix: str = "") -> str:
    parts: list[str] = []

    def add(text: str | None) -> None:
        if not text:
            return
        cleaned = "\n".join(line.strip() for line in text.replace("\r\n", "\n").splitlines()).strip()
        if cleaned and not any(cleaned in p for p in parts):
            parts.append(cleaned)

    add(note_prefix)
    add(item.get("additionalInformation"))
    add(item.get("text"))
    sub = (item.get("subTitle") or "").strip()
    if sub and not any(sub in p for p in parts):
        parts.append(sub)

    pcts = [row.get("percentage") for row in rows if row.get("percentage") is not None]
    if pcts:
        parts.append("Set %: " + ", ".join(f"{int(p)}%" for p in pcts))

    return "\n".join(parts).strip()[:2048]


def _estimate_duration_seconds(
    tb: dict,
    starts: list[datetime],
    ends: list[datetime],
) -> int:
    """Use TeamBuildr sessionDurationInSeconds when plausible (10m–2.5h), else sum contiguous clusters."""
    tb_dur = tb.get("sessionDurationInSeconds")
    if isinstance(tb_dur, (int, float)) and 600 <= tb_dur <= 9000:
        return int(tb_dur)

    all_ts = sorted(starts + ends)
    if len(all_ts) < 2:
        return 45 * 60

    # Group timestamps separated by <= 1 hour into clusters (ignores early-morning iso holds & late checkboxes)
    max_gap = 3600
    total = 0
    cluster_start = all_ts[0]
    cluster_end = all_ts[0]
    for ts in all_ts[1:]:
        if (ts - cluster_end).total_seconds() <= max_gap:
            cluster_end = ts
        else:
            total += max(int((cluster_end - cluster_start).total_seconds()), 10 * 60)
            cluster_start = ts
            cluster_end = ts
    total += max(int((cluster_end - cluster_start).total_seconds()), 10 * 60)
    return max(total, 20 * 60)


def is_jump_day_assignment(tb: dict) -> bool:
    for item in tb.get("workoutItems") or []:
        if _tb_item_name(item).lower() == "jump session":
            return True
    return False


def transform_assignment(
    tb: dict,
    assign_date: str,
    config: MappingConfig,
    by_title: dict[str, str],
    tz: ZoneInfo,
    *,
    workout_name: str | None = None,
    account_code: int | str | None = None,
) -> tuple[TransformedWorkout | None, str | None]:
    """Convert one TB assignment into a Hevy workout payload, or (None, skip_reason)."""
    if is_jump_day_assignment(tb):
        return None, "jump session (skipped)"

    exercises: list[dict] = []
    hevy_titles: list[str] = []
    tb_names: list[str] = []
    main_starts: list[datetime] = []
    main_ends: list[datetime] = []
    iso_starts: list[datetime] = []
    iso_ends: list[datetime] = []
    has_main_lift = False
    seen_circuits: set[str] = set()

    for item in tb.get("workoutItems") or []:
        tb_name = _tb_item_name(item)
        if not tb_name or config.is_skipped(tb_name):
            continue

        if _is_completed_circuit_item(item):
            circuit_key = tb_name.lower()
            if circuit_key in seen_circuits:
                continue
            resolved_c = config.resolve_circuit(tb_name, by_title)
            if not resolved_c or not resolved_c.default_sets:
                continue
            seen_circuits.add(circuit_key)

            notes = (
                _build_exercise_notes(item, [], resolved_c.note_prefix)
                if resolved_c.use_tb_notes
                else resolved_c.note_prefix
            )
            hevy_titles.append(resolved_c.hevy_title)
            tb_names.append(tb_name)
            exercises.append(
                {
                    "title": resolved_c.hevy_title,
                    "id": resolved_c.template_id,
                    "autoRestTimerSeconds": 90,
                    "notes": notes,
                    "routineNotes": "",
                    "sets": _build_default_sets(resolved_c.default_sets),
                }
            )
            continue

        if not _is_lift_item(item):
            continue

        rows = item.get("tableData") or []
        sets = _extract_logged_sets(rows)
        if not sets:
            continue

        resolved = config.resolve(tb_name, by_title, assign_date=assign_date)
        is_iso = config.is_isometric_only(tb_name)
        if not is_iso:
            has_main_lift = True

        fts = parse_tb_timestamp(item.get("firstActivityTimestamp"), tz)
        lts = parse_tb_timestamp(item.get("latestActivityTimestamp"), tz)
        if is_iso:
            if fts:
                iso_starts.append(fts)
            if lts:
                iso_ends.append(lts)
        else:
            if fts:
                main_starts.append(fts)
            if lts:
                main_ends.append(lts)

        hevy_titles.append(resolved.hevy_title)
        tb_names.append(tb_name)
        exercises.append(
            {
                "title": resolved.hevy_title,
                "id": resolved.template_id,
                "autoRestTimerSeconds": 90,
                "notes": _build_exercise_notes(item, rows, resolved.note_prefix),
                "routineNotes": "",
                "sets": sets,
            }
        )

    if not exercises:
        return None, "no logged lifts"
    if not has_main_lift:
        return None, "isometric / warmup only"

    if main_starts:
        earliest_main = min(main_starts)
        # Keep isometric hold start time if done within 1 hour of the main lifts
        nearby_iso_starts = [
            ts for ts in iso_starts if 0 <= (earliest_main - ts).total_seconds() <= 3600
        ]
        nearby_iso_ends = [
            ts for ts in iso_ends if -3600 <= (ts - earliest_main).total_seconds() <= 7200
        ]
        starts = main_starts + nearby_iso_starts
        ends = main_ends + nearby_iso_ends
    else:
        starts = iso_starts
        ends = iso_ends

    if starts:
        start_dt = min(starts)
        trained_dates = sorted({dt.date().isoformat() for dt in starts})
        dur_secs = _estimate_duration_seconds(tb, starts, ends)
        end_dt = start_dt + timedelta(seconds=dur_secs)
    else:
        d = date.fromisoformat(assign_date)
        start_dt = datetime(d.year, d.month, d.day, 12, 0, tzinfo=tz)
        end_dt = start_dt + timedelta(minutes=45)
        trained_dates = [assign_date]

    name = infer_workout_name(
        hevy_titles,
        tb_names,
        start_dt,
        assign_date=assign_date,
        override=workout_name,
    )
    desc = ""

    payload = {
        "workout": {
            "clientId": deterministic_client_id(assign_date, account_code=account_code),
            "name": name,
            "description": desc,
            "imageUrls": None,
            "exercises": exercises,
            "startTime": int(start_dt.timestamp()),
            "endTime": int(end_dt.timestamp()),
            "weight": 0,
            "useAutoDurationTimer": False,
            "trackWorkoutAsRoutine": False,
            "appleWatch": False,
        },
        "emptyResponse": True,
        "updateRoutineValues": False,
    }
    return (
        TransformedWorkout(
            assign_date=assign_date,
            session_date=start_dt.date().isoformat(),
            trained_dates=trained_dates,
            name=name,
            exercises=hevy_titles,
            payload=payload,
        ),
        None,
    )
