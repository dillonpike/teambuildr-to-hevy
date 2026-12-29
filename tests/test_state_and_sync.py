"""Unit tests for unified state, atomic 0600 writes, lockfile, dedupe, changed-since-sync, rebuild-state, and exit codes."""

from __future__ import annotations

import json
import os
import stat
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tb_hevy.auth import AuthError, inspect_token_expiry, redact_secrets
from tb_hevy.cli import EXIT_AUTH, EXIT_OK, EXIT_PARTIAL, run_cli
from tb_hevy.state import (
    StateLockError,
    StatePaths,
    atomic_write_json,
    load_state,
    state_lock,
)
from tb_hevy.sync import purge_teambuildr_workouts, rebuild_state, sync_range
from tb_hevy.teambuildr import TeambuildrClient, last_n_days_range

SYDNEY = ZoneInfo("Australia/Sydney")


def _sanitised_tb_workout(weight: float = 80.0, reps: int = 5) -> dict:
    return {
        "sessionDurationInSeconds": 2700,
        "workoutItems": [
            {
                "type": "L",
                "title": "Barbell Back Squat",
                "exercise": {"name": "Barbell Back Squat", "type": "L"},
                "firstActivityTimestamp": "December 20, 2026 02:00:00",
                "latestActivityTimestamp": "December 20, 2026 02:30:00",
                "tableData": [
                    {
                        "percentage": 75,
                        "values": [
                            {"valueName": "primary1", "value": weight, "valueDescription": "kg"},
                            {"valueName": "reps", "value": reps, "valueDescription": "Reps"},
                        ],
                    }
                ],
            }
        ],
    }


class _FakeTB:
    def __init__(self, payloads: dict[str, dict], account_code: int = 99999) -> None:
        self.payloads = payloads
        self.account_code = account_code
        self.fetch_calls: list[tuple[str, bool, int]] = []

    def active_assignment_dates(self, start: date, end: date) -> list[str]:
        return sorted(
            d for d in self.payloads if start.isoformat() <= d <= end.isoformat()
        )

    def fetch_workout(
        self,
        iso_date: str,
        *,
        refresh: bool = False,
        recent_refresh_days: int = 14,
        today: date | None = None,
    ) -> dict:
        self.fetch_calls.append((iso_date, refresh, recent_refresh_days))
        return self.payloads[iso_date]


class _FakeHevy:
    def __init__(self) -> None:
        self.workouts: dict[str, dict] = {}
        self.posted: list[dict] = []
        self.deleted: list[str] = []

    def catalog_titles(self, custom_specs=None) -> dict[str, str]:
        return {
            "Squat (Barbell)": "tmpl-sq",
            "Bench Press (Barbell)": "tmpl-bp",
            "Leg Isometric Hold": "tmpl-iso",
            "Calf Isometric Hold": "tmpl-calf-iso",
            "Weighted Jump": "tmpl-wj",
        }

    def workout_exists(self, wid: str) -> bool:
        return wid in self.workouts

    def post_workout(self, payload: dict) -> dict:
        wid = f"hevy-{len(self.posted) + 1}"
        self.posted.append(payload)
        w = payload["workout"]
        self.workouts[wid] = {
            "id": wid,
            "name": w["name"],
            "start_time": w["startTime"],
            "end_time": w["endTime"],
            "exercises": w["exercises"],
            "description": w["description"],
        }
        return {"id": wid}

    def delete_workout(self, wid: str) -> None:
        self.deleted.append(wid)
        self.workouts.pop(wid, None)

    def list_workouts_in_months(self, months) -> list[dict]:
        return list(self.workouts.values())


def test_atomic_write_json_sets_0600_permissions(tmp_path: Path) -> None:
    target = tmp_path / "secret.json"
    atomic_write_json(target, {"access_token": "dummy"}, mode=0o600)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert json.loads(target.read_text()) == {"access_token": "dummy"}


def test_state_lock_prevents_overlapping_runs(tmp_path: Path) -> None:
    lock_file = tmp_path / "sync.lock"
    with state_lock(lock_file):
        with pytest.raises(StateLockError):
            with state_lock(lock_file):
                pass


def test_sync_dedupe_changed_since_sync_and_purge(tmp_path: Path) -> None:
    paths = StatePaths.resolve(tmp_path / "state")
    tb = _FakeTB({"2026-12-20": _sanitised_tb_workout(80.0, 5)})
    hevy = _FakeHevy()

    # 1. Initial sync posts once and records hash
    r1 = sync_range(tb, hevy, date(2026, 12, 19), date(2026, 12, 21), SYDNEY, paths=paths)
    assert r1[0]["status"] == "logged"
    assert len(hevy.posted) == 1

    # 2. Re-run with same payload skips cleanly without double-posting
    r2 = sync_range(tb, hevy, date(2026, 12, 19), date(2026, 12, 21), SYDNEY, paths=paths)
    assert r2[0]["status"] == "skip"
    assert len(hevy.posted) == 1

    # 3. Modify TeamBuildr payload -> reports changed_since_sync (still does not double-post)
    tb.payloads["2026-12-20"] = _sanitised_tb_workout(85.0, 5)
    r3 = sync_range(tb, hevy, date(2026, 12, 19), date(2026, 12, 21), SYDNEY, paths=paths)
    assert r3[0]["status"] == "changed_since_sync"
    assert len(hevy.posted) == 1

    # 4. Purge uses state.json (no "Synced from Teambuildr" description needed)
    purged = purge_teambuildr_workouts(hevy, paths)
    assert purged["purged"] == 1
    assert hevy.deleted == ["hevy-1"]
    assert load_state(paths)["entries"] == {}


def test_rebuild_state_matches_and_flags_ambiguous(tmp_path: Path) -> None:
    paths = StatePaths.resolve(tmp_path / "state")
    tb = _FakeTB({"2026-12-20": _sanitised_tb_workout(80.0, 5)})
    hevy = _FakeHevy()

    # Seed Hevy with a matching workout (no state.json yet!)
    sync_range(tb, hevy, date(2026, 12, 19), date(2026, 12, 21), SYDNEY, paths=paths)
    paths.state_file.unlink()

    # Dry-run rebuild matches cleanly without writing state.json
    preview = rebuild_state(
        tb, hevy, date(2026, 12, 19), date(2026, 12, 21), SYDNEY, paths, apply=False
    )
    assert preview["matched_count"] == 1
    assert preview["wrote_state"] is False
    assert not paths.state_file.exists()

    # Duplicate identical workout in Hevy -> flagged as ambiguous!
    hevy.workouts["hevy-dup"] = dict(hevy.workouts["hevy-1"], id="hevy-dup")
    amb = rebuild_state(
        tb, hevy, date(2026, 12, 19), date(2026, 12, 21), SYDNEY, paths, apply=False
    )
    assert amb["matched_count"] == 0
    assert amb["ambiguous_count"] == 1

    # Remove duplicate and apply -> writes state.json
    hevy.workouts.pop("hevy-dup")
    applied = rebuild_state(
        tb, hevy, date(2026, 12, 19), date(2026, 12, 21), SYDNEY, paths, apply=True
    )
    assert applied["wrote_state"] is True
    assert load_state(paths)["entries"]["2026-12-20"]["hevy_id"] == "hevy-1"


def test_recent_refresh_window_and_last_n_days() -> None:
    tb = TeambuildrClient(session=None, access_token="x", account_code=1)  # type: ignore[arg-type]
    today = date(2026, 12, 30)
    assert tb.should_refresh_date("2026-12-25", recent_refresh_days=14, today=today) is True
    assert tb.should_refresh_date("2026-12-01", recent_refresh_days=14, today=today) is False
    assert tb.should_refresh_date("2026-12-01", refresh=True, recent_refresh_days=14, today=today) is True

    start, end = last_n_days_range(today, 14)
    assert (start, end) == (date(2026, 12, 17), date(2026, 12, 30))


def test_secret_redaction_and_token_expiry_inspection() -> None:
    raw = "Failed with Authorization: Bearer supersecret123 and eyJhbGciOiJIUzI1NiJ9.eyJ1c2VyIjoxfQ.sig12345678"
    cleaned = redact_secrets(raw)
    assert "supersecret123" not in cleaned
    assert "eyJhbGci" not in cleaned
    assert "[REDACTED]" in cleaned

    info = inspect_token_expiry({"access_token": "opaque", "expires_at": "2020-01-01T00:00:00Z"})
    assert info["expired"] is True


def test_cli_exit_codes_for_unmapped_error_and_auth_failure(tmp_path: Path, monkeypatch) -> None:
    state_dir = tmp_path / "state"
    paths = StatePaths.resolve(state_dir)
    paths.ensure_dirs()

    # 1. Partial failure (unmapped exercise in offline mode) -> exit code 1
    bad_tb = _sanitised_tb_workout()
    bad_tb["workoutItems"][0]["exercise"]["name"] = "Totally Unmapped Lift"
    bad_tb["workoutItems"][0]["title"] = "Totally Unmapped Lift"
    (paths.tb_cache_dir / "tb-workout-2026-12-20.json").write_text(json.dumps(bad_tb))
    monkeypatch.setattr(
        "tb_hevy.sync.load_offline_catalog_titles", lambda _p=None: {"Squat (Barbell)": "id-sq"}
    )
    code = run_cli(
        ["--from", "2026-12-20", "--to", "2026-12-20", "--offline", "--state-dir", str(state_dir)]
    )
    assert code == EXIT_PARTIAL

    # 2. Auth failure on --auth-status -> exit code 2
    monkeypatch.setattr(
        "tb_hevy.cli.TeambuildrClient.from_browser",
        classmethod(lambda cls, **kw: (_ for _ in ()).throw(AuthError("expired"))),
    )
    monkeypatch.setattr(
        "tb_hevy.cli.HevyClient.authenticate",
        classmethod(lambda cls, **kw: (_ for _ in ()).throw(AuthError("expired"))),
    )
    code_auth = run_cli(["--auth-status", "--state-dir", str(state_dir), "--no-prompt"])
    assert code_auth == EXIT_AUTH

    # 3. Clean offline dry-run -> exit code 0
    (paths.tb_cache_dir / "tb-workout-2026-12-20.json").write_text(
        json.dumps(_sanitised_tb_workout())
    )
    code_ok = run_cli(
        ["--from", "2026-12-20", "--to", "2026-12-20", "--offline", "--state-dir", str(state_dir)]
    )
    assert code_ok == EXIT_OK
