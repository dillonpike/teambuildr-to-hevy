"""Exercise mapping (config-driven) and workout naming."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from tb_hevy.auth import STORE

MAPPINGS_FILE = STORE / "exercise_mappings.json"
NAME_RULES_FILE = STORE / "hevy-workout-name-rules.json"

_WEEKDAY_NAMES = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)


class UnmappedExerciseError(KeyError):
    """Raised when a TeamBuildr exercise has no explicit mapping or exact Hevy match."""


@dataclass(frozen=True)
class ResolvedExercise:
    tb_name: str
    hevy_title: str
    template_id: str
    note_prefix: str = ""


@dataclass(frozen=True)
class ResolvedCircuit:
    tb_name: str
    hevy_title: str
    template_id: str
    default_sets: list[dict]
    use_tb_notes: bool = True
    note_prefix: str = ""


@dataclass
class MappingConfig:
    skip_exercises: set[str]
    isometric_only_exercises: set[str]
    custom_exercises: dict[str, dict]
    mappings: dict[str, dict]
    circuit_mappings: dict[str, dict]

    @classmethod
    def load(cls, path: Path = MAPPINGS_FILE) -> MappingConfig:
        data = json.loads(path.read_text())
        return cls(
            skip_exercises={s.strip().lower() for s in data.get("skip_exercises") or []},
            isometric_only_exercises={
                s.strip().lower() for s in data.get("isometric_only_exercises") or []
            },
            custom_exercises=dict(data.get("custom_exercises") or {}),
            mappings={k.strip().lower(): v for k, v in (data.get("mappings") or {}).items()},
            circuit_mappings={
                k.strip().lower(): v for k, v in (data.get("circuit_mappings") or {}).items()
            },
        )

    def resolve_circuit(
        self, tb_name: str, by_title: dict[str, str]
    ) -> ResolvedCircuit | None:
        clean = tb_name.strip()
        entry = self.circuit_mappings.get(clean.lower())
        if not entry:
            return None
        by_lower = {title.lower(): (title, tid) for title, tid in by_title.items()}
        target = entry["hevy_title"].strip()
        hit = by_lower.get(target.lower())
        if not hit:
            raise UnmappedExerciseError(
                f"Mapped Hevy exercise {target!r} (for TeamBuildr circuit {clean!r}) not found in Hevy catalog."
            )
        return ResolvedCircuit(
            tb_name=clean,
            hevy_title=hit[0],
            template_id=hit[1],
            default_sets=list(entry.get("default_sets") or []),
            use_tb_notes=bool(entry.get("use_tb_notes", True)),
            note_prefix=(entry.get("note_prefix") or "").strip(),
        )

    def is_skipped(self, tb_name: str) -> bool:
        return tb_name.strip().lower() in self.skip_exercises

    def is_isometric_only(self, tb_name: str) -> bool:
        return tb_name.strip().lower() in self.isometric_only_exercises

    def resolve(
        self, tb_name: str, by_title: dict[str, str], *, assign_date: str | None = None
    ) -> ResolvedExercise:
        clean = tb_name.strip()
        low = clean.lower()
        by_lower = {title.lower(): (title, tid) for title, tid in by_title.items()}

        entry = self.mappings.get(low)
        if entry:
            effective = entry
            if assign_date and isinstance(entry.get("from_date"), dict):
                matching = [
                    d for d in sorted(entry["from_date"].keys()) if d <= assign_date
                ]
                if matching:
                    effective = {**entry, **entry["from_date"][matching[-1]]}
            target = effective["hevy_title"].strip()
            note_prefix = (effective.get("note_prefix") or "").strip()
            hit = by_lower.get(target.lower())
            if not hit:
                raise UnmappedExerciseError(
                    f"Mapped Hevy exercise {target!r} (for TeamBuildr {clean!r}) not found in Hevy catalog."
                )
            return ResolvedExercise(clean, hit[0], hit[1], note_prefix)

        hit = by_lower.get(low)
        if hit:
            return ResolvedExercise(clean, hit[0], hit[1])

        raise UnmappedExerciseError(
            f"Unmapped TeamBuildr exercise: {clean!r}. Add it to {MAPPINGS_FILE.name}."
        )


def format_block_week_suffix(assign_date: str) -> str:
    """Return ' - Week N' or ' - Week N (Deload)' based on block_cycle config."""
    if not NAME_RULES_FILE.is_file():
        return ""
    cfg = json.loads(NAME_RULES_FILE.read_text())
    cycle = cfg.get("block_cycle")
    if not isinstance(cycle, dict) or not cycle.get("week1_monday"):
        return ""
    anchor = date.fromisoformat(cycle["week1_monday"])
    weeks_per_block = int(cycle.get("weeks_per_block", 4))
    deload_week = int(cycle.get("deload_week", weeks_per_block))
    d = date.fromisoformat(assign_date)
    d_monday = d - timedelta(days=d.weekday())
    week_num = (((d_monday - anchor).days // 7) % weeks_per_block) + 1
    if week_num == deload_week:
        return f" - Week {week_num} (Deload)"
    return f" - Week {week_num}"


def infer_workout_name(
    hevy_titles: list[str],
    tb_names: list[str],
    session_start: datetime,
    *,
    assign_date: str | None = None,
    override: str | None = None,
) -> str:
    if override and override.strip():
        return override.strip()

    base = _infer_base_workout_name(hevy_titles, tb_names, session_start)
    if assign_date:
        return f"{base}{format_block_week_suffix(assign_date)}"
    return base


def _infer_base_workout_name(
    hevy_titles: list[str],
    tb_names: list[str],
    session_start: datetime,
) -> str:

    blob = " | ".join(hevy_titles).lower()
    tb_blob = " | ".join(tb_names).lower()

    leg_markers = (
        "squat",
        "romanian deadlift",
        "lying leg curl",
        "walking lunge",
        "leg press",
        "hip thrust",
        "clean pull",
        "power clean",
        "hang clean",
        "weighted jump",
    )
    if any(m in blob for m in leg_markers):
        leg2_markers = (
            "clean pull",
            "walking lunge",
            "romanian deadlift",
            "pin squat",
        )
        leg1_markers = (
            "squat (barbell)",
            "front squat",
            "lying leg curl",
            "power clean",
            "leg press",
            "hip thrust",
            "hex bar jump",
        )
        has_leg1 = any(m in blob or m in tb_blob for m in leg1_markers)
        has_leg2 = any(m in blob or m in tb_blob for m in leg2_markers)
        if has_leg1 and not has_leg2:
            return "Leg 1"
        if has_leg2 and not has_leg1:
            return "Leg 2"
        # Mixed (e.g. Box Squat + RDL, Power Clean + RDL): check primary squat/clean
        if "pin squat" in tb_blob or "clean pull" in blob:
            return "Leg 2"
        if "squat (barbell)" in blob or "box squat" in blob or "front squat" in blob:
            return "Leg 1"
        return "Leg 2"

    upper2_markers = (
        "incline bench press",
        "overhead press (barbell)",
        "lateral raise",
        "rear delt reverse fly",
        "front raise",
        "chest dip (weighted)",
    )
    upper1_markers = (
        "bench press (barbell)",
        "bench press (dumbbell)",
        "chest supported incline row",
        "bicep curl (barbell)",
        "triceps rope pushdown",
        "pull up (weighted)",
        "bent over row (dumbbell)",
    )
    u2_score = sum(1 for m in upper2_markers if m in blob)
    u1_score = sum(1 for m in upper1_markers if m in blob)
    if u2_score > u1_score:
        return "Upper 2"
    if u1_score > 0:
        return "General + Upper 1"

    weekday = _WEEKDAY_NAMES[session_start.weekday()]
    if NAME_RULES_FILE.is_file():
        cfg = json.loads(NAME_RULES_FILE.read_text())
        by_day = cfg.get("by_weekday") or {}
        if weekday in by_day and by_day[weekday]:
            return str(by_day[weekday])
    return weekday
