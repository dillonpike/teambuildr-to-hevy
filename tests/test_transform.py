"""Unit tests for TeamBuildr -> Hevy workout transformation using sanitised fixtures."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from tb_hevy.mapping import MappingConfig
from tb_hevy.transform import (
    deterministic_client_id,
    parse_tb_timestamp,
    transform_assignment,
)

SYDNEY = ZoneInfo("Australia/Sydney")


def _sample_config() -> MappingConfig:
    return MappingConfig(
        skip_exercises={"jump session"},
        isometric_only_exercises={"manual isometric hold"},
        custom_exercises={},
        mappings={
            "barbell back squat": {"hevy_title": "Squat (Barbell)"},
            "manual isometric hold": {"hevy_title": "Leg Isometric Hold"},
        },
        circuit_mappings={
            "general strength: isometric core": {
                "hevy_title": "Plank",
                "default_sets": [{"duration": 30}, {"duration": 30}, {"duration": 30}],
                "use_tb_notes": True,
            }
        },
    )


def _sample_catalog() -> dict[str, str]:
    return {
        "Squat (Barbell)": "tmpl-squat",
        "Leg Isometric Hold": "tmpl-iso",
        "Plank": "tmpl-plank",
    }


def _lift_item(
    name: str,
    sets: list[tuple[float | None, int | None, str]],
    *,
    first_ts: str | None = None,
    last_ts: str | None = None,
    info: str = "",
    text: str = "",
) -> dict:
    rows = []
    for w, r, desc in sets:
        rows.append(
            {
                "percentage": 70 if w else None,
                "values": [
                    {"valueName": "primary1", "value": w, "valueDescription": "kg"},
                    {"valueName": "reps", "value": r, "valueDescription": desc},
                ],
            }
        )
    return {
        "type": "L",
        "title": name,
        "exercise": {"name": name, "type": "L"},
        "tableData": rows,
        "firstActivityTimestamp": first_ts,
        "latestActivityTimestamp": last_ts,
        "additionalInformation": info,
        "text": text,
    }


def test_parse_tb_timestamp_ny_to_sydney_summer_and_winter() -> None:
    # Dec 26 18:59 EST (UTC-5) -> Dec 27 10:59 AEDT (UTC+11)
    dt_summer = parse_tb_timestamp("December 26, 2026 18:59:10", SYDNEY)
    assert dt_summer is not None
    assert (dt_summer.year, dt_summer.month, dt_summer.day, dt_summer.hour, dt_summer.minute) == (
        2026,
        12,
        27,
        10,
        59,
    )

    # Jul 21 04:00 EDT (UTC-4) -> Jul 21 18:00 AEST (UTC+10)
    dt_winter = parse_tb_timestamp("July 21, 2026 04:00:00", SYDNEY)
    assert dt_winter is not None
    assert (dt_winter.year, dt_winter.month, dt_winter.day, dt_winter.hour, dt_winter.minute) == (
        2026,
        7,
        21,
        18,
        0,
    )


def test_transform_payload_shape_empty_description_and_deterministic_client_id() -> None:
    tb = {
        "sessionDurationInSeconds": 3300,
        "workoutItems": [
            _lift_item(
                "Manual Isometric Hold",
                [(40, 45, "Secs"), (40, 45, "Secs")],
                first_ts="December 28, 2026 01:30:00",
                last_ts="December 28, 2026 01:35:00",
            ),
            _lift_item(
                "Barbell Back Squat",
                [(80, 5, "Reps"), (85, 5, "Reps")],
                first_ts="December 28, 2026 01:45:00",
                last_ts="December 28, 2026 02:15:00",
                info="Pause at bottom",
            ),
            {
                "type": "C",
                "title": "General Strength: Isometric Core",
                "exercise": {"name": "General Strength: Isometric Core", "type": "C"},
                "fullyCompleted": True,
                "tableData": [],
                "additionalInformation": "30s each\n\nExtended Plank\nSide Up",
                "text": "Extended Plank\nSide Up",
            },
        ],
    }

    tw, skip = transform_assignment(
        tb, "2026-12-28", _sample_config(), _sample_catalog(), SYDNEY, account_code=12345
    )
    assert skip is None
    assert tw is not None

    w = tw.payload["workout"]
    assert w["description"] == ""
    assert w["clientId"] == deterministic_client_id("2026-12-28", account_code=12345)
    assert w["clientId"] == deterministic_client_id("2026-12-28", account_code=12345)
    assert w["clientId"] != deterministic_client_id("2026-12-29", account_code=12345)

    # Iso hold was 15 min before main lift -> kept as start time (01:30 EST = 17:30 AEDT)
    st = datetime.fromtimestamp(w["startTime"], SYDNEY)
    assert (st.hour, st.minute) == (17, 30)
    assert w["endTime"] - w["startTime"] == 3300

    # Circuit note deduplication: "Extended Plank" should appear once, not twice
    plank = [ex for ex in w["exercises"] if ex["title"] == "Plank"][0]
    assert plank["notes"].count("Extended Plank") == 1
    assert len(plank["sets"]) == 3
    assert all(s["duration"] == 30 for s in plank["sets"])


def test_early_morning_iso_hold_ignored_and_long_duration_capped() -> None:
    tb = {
        "sessionDurationInSeconds": 15000,  # > 2.5h -> should fall back to cluster duration
        "workoutItems": [
            _lift_item(
                "Manual Isometric Hold",
                [(40, 45, "Secs")],
                first_ts="December 28, 2026 00:00:00",  # > 1h before main lift
                last_ts="December 28, 2026 00:05:00",
            ),
            _lift_item(
                "Barbell Back Squat",
                [(80, 5, "Reps")],
                first_ts="December 28, 2026 02:00:00",
                last_ts="December 28, 2026 02:45:00",
            ),
        ],
    }

    tw, skip = transform_assignment(
        tb, "2026-12-28", _sample_config(), _sample_catalog(), SYDNEY
    )
    assert skip is None and tw is not None
    w = tw.payload["workout"]
    st = datetime.fromtimestamp(w["startTime"], SYDNEY)
    assert (st.hour, st.minute) == (18, 0)  # 02:00 EST -> 18:00 AEDT (ignored 00:00 iso hold)
    assert w["endTime"] - w["startTime"] == 45 * 60


def test_jump_session_skipped() -> None:
    tb = {
        "workoutItems": [
            {"type": "L", "title": "Jump Session", "exercise": {"name": "Jump Session", "type": "L"}},
            _lift_item("Barbell Back Squat", [(80, 5, "Reps")]),
        ]
    }
    tw, skip = transform_assignment(tb, "2026-12-28", _sample_config(), _sample_catalog(), SYDNEY)
    assert tw is None
    assert skip == "jump session (skipped)"
