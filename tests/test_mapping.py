"""Unit tests for exercise mapping, date overrides, and unmapped errors."""

from __future__ import annotations

import pytest

from tb_hevy.mapping import MappingConfig, UnmappedExerciseError


def _cfg() -> MappingConfig:
    return MappingConfig(
        skip_exercises={"jump session"},
        isometric_only_exercises={"manual isometric hold"},
        custom_exercises={},
        mappings={
            "cable fly": {
                "hevy_title": "Cable Fly Crossovers",
                "from_date": {
                    "2026-12-12": {"hevy_title": "Chest Fly (Machine)"},
                },
            },
            "smith machine calf raise": {
                "hevy_title": "Standing Calf Raise (Smith)",
                "from_date": {
                    "2026-09-25": {
                        "hevy_title": "Standing Calf Raise (Smith)",
                        "note_prefix": "Single leg",
                    }
                },
            },
        },
        circuit_mappings={},
    )


def test_from_date_override_selects_expected_mapping() -> None:
    cfg = _cfg()
    catalog = {
        "Cable Fly Crossovers": "id-cable",
        "Chest Fly (Machine)": "id-machine",
        "Standing Calf Raise (Smith)": "id-calf",
    }

    before = cfg.resolve("Cable Fly", catalog, assign_date="2026-12-11")
    assert before.hevy_title == "Cable Fly Crossovers"
    assert before.template_id == "id-cable"

    after = cfg.resolve("Cable Fly", catalog, assign_date="2026-12-12")
    assert after.hevy_title == "Chest Fly (Machine)"
    assert after.template_id == "id-machine"

    calf_before = cfg.resolve("Smith Machine Calf Raise", catalog, assign_date="2026-09-24")
    assert calf_before.note_prefix == ""
    calf_after = cfg.resolve("Smith Machine Calf Raise", catalog, assign_date="2026-09-25")
    assert calf_after.note_prefix == "Single leg"


def test_unmapped_exercise_raises_explicit_error() -> None:
    cfg = _cfg()
    with pytest.raises(UnmappedExerciseError, match="Unmapped TeamBuildr exercise"):
        cfg.resolve("Mystery Exercise", {"Squat (Barbell)": "id-sq"})


def test_exact_catalog_match_allowed_without_explicit_entry() -> None:
    cfg = _cfg()
    res = cfg.resolve("Front Squat", {"Front Squat": "id-fs"})
    assert res.hevy_title == "Front Squat"
    assert res.template_id == "id-fs"
