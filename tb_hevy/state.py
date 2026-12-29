"""Durable, unified sync state, atomic file writes, lockfile, and legacy migration."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "teambuildr-to-hevy"
STATE_VERSION = 1


class StateLockError(RuntimeError):
    """Raised when another sync process already holds the state lock."""


@dataclass(frozen=True)
class StatePaths:
    root: Path
    state_file: Path
    lock_file: Path
    hevy_token_file: Path
    tb_token_file: Path
    tb_cache_dir: Path
    hevy_cache_dir: Path

    @classmethod
    def resolve(cls, cli_state_dir: str | Path | None = None) -> StatePaths:
        raw = cli_state_dir or os.environ.get("TB_HEVY_STATE_DIR")
        root = Path(raw).expanduser().resolve() if raw else DEFAULT_STATE_DIR
        return cls(
            root=root,
            state_file=root / "state.json",
            lock_file=root / "sync.lock",
            hevy_token_file=root / "hevy-tokens.json",
            tb_token_file=root / "teambuildr-tokens.json",
            tb_cache_dir=root / "tb-cache",
            hevy_cache_dir=root / "hevy-cache",
        )

    def ensure_dirs(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.root.chmod(0o700)
        except OSError:
            pass
        self.tb_cache_dir.mkdir(parents=True, exist_ok=True)
        self.hevy_cache_dir.mkdir(parents=True, exist_ok=True)


def atomic_write_json(path: Path, data: Any, *, mode: int = 0o644) -> None:
    """Write JSON atomically via temp file + fsync + os.replace, with mode set at creation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")

    # Create temp file in same directory so os.replace is atomic on POSIX.
    # Use os.open with explicit mode so secret files (0o600) are never created world-readable.
    for _ in range(16):
        tmp_name = f".{path.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
        tmp_path = path.parent / tmp_name
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            break
        except FileExistsError:
            continue
    else:
        raise OSError(f"Could not create unique temp file next to {path}")

    try:
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def state_lock(lock_file: Path) -> Iterator[None]:
    """Acquire an exclusive non-blocking advisory lock so overlapping runs cannot double-post."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise StateLockError(
                f"Another teambuildr-to-hevy sync is already running (lock held: {lock_file})."
            ) from exc
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def compute_tb_payload_hash(tb: dict) -> str:
    """Stable SHA-256 hash of logged workout items in a TeamBuildr assignment payload."""
    canonical_items: list[dict[str, Any]] = []
    for item in tb.get("workoutItems") or []:
        ex = item.get("exercise") or {}
        ex_type = ex.get("type") or item.get("type")
        name = (ex.get("name") or item.get("title") or "").strip()
        if ex_type not in ("L", "C"):
            continue
        rows_out = []
        for row in item.get("tableData") or []:
            vals = {
                v.get("valueName"): {
                    "value": v.get("value"),
                    "desc": (v.get("valueDescription") or "").strip(),
                }
                for v in (row.get("values") or [])
                if v.get("valueName") in ("primary1", "reps")
            }
            rows_out.append({"percentage": row.get("percentage"), "values": vals})
        canonical_items.append(
            {
                "name": name,
                "type": ex_type,
                "fullyCompleted": bool(item.get("fullyCompleted")),
                "tableData": rows_out,
                "additionalInformation": (item.get("additionalInformation") or "").strip(),
                "text": (item.get("text") or "").strip(),
                "subTitle": (item.get("subTitle") or "").strip(),
            }
        )
    blob = json.dumps(canonical_items, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def empty_state() -> dict[str, Any]:
    return {"version": STATE_VERSION, "entries": {}, "untracked_ids": []}


def load_state(paths: StatePaths) -> dict[str, Any]:
    """Load unified versioned state from state.json."""
    if not paths.state_file.is_file():
        return empty_state()
    try:
        raw = json.loads(paths.state_file.read_text())
    except json.JSONDecodeError:
        return empty_state()

    if not isinstance(raw, dict):
        return empty_state()

    # Handle versioned schema
    if raw.get("version") == STATE_VERSION and isinstance(raw.get("entries"), dict):
        entries: dict[str, dict[str, Any]] = {}
        for k, v in raw["entries"].items():
            if isinstance(v, dict) and v.get("hevy_id"):
                entries[str(k)] = dict(v)
        untracked = [x for x in (raw.get("untracked_ids") or []) if isinstance(x, str)]
        return {"version": STATE_VERSION, "entries": entries, "untracked_ids": untracked}

    # Fallback: legacy flat {assign_date: hevy_id}
    entries = {}
    for k, v in raw.items():
        if isinstance(v, str) and len(k) == 10:
            entries[k] = {"hevy_id": v, "tb_hash": None, "synced_at": None}
    return {"version": STATE_VERSION, "entries": entries, "untracked_ids": []}


def save_state(paths: StatePaths, state: dict[str, Any]) -> None:
    normalized = {
        "version": STATE_VERSION,
        "entries": dict(sorted((state.get("entries") or {}).items())),
        "untracked_ids": sorted(set(state.get("untracked_ids") or [])),
    }
    atomic_write_json(paths.state_file, normalized, mode=0o600)


def record_synced_entry(
    state: dict[str, Any],
    assign_date: str,
    hevy_id: str,
    *,
    tb_hash: str | None = None,
    hevy_name: str | None = None,
    synced_at: str | None = None,
) -> None:
    entries = state.setdefault("entries", {})
    entries[assign_date] = {
        "hevy_id": hevy_id,
        "tb_hash": tb_hash,
        "synced_at": synced_at or datetime.now(timezone.utc).isoformat(),
        "hevy_name": hevy_name,
    }
    untracked = state.get("untracked_ids") or []
    if hevy_id in untracked:
        state["untracked_ids"] = [x for x in untracked if x != hevy_id]


def all_tracked_hevy_ids(state: dict[str, Any]) -> list[str]:
    seen: list[str] = []
    for entry in (state.get("entries") or {}).values():
        wid = entry.get("hevy_id") if isinstance(entry, dict) else None
        if wid and wid not in seen:
            seen.append(wid)
    for wid in state.get("untracked_ids") or []:
        if wid and wid not in seen:
            seen.append(wid)
    return seen
