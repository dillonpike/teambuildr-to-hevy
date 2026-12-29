# teambuildr-to-hevy

Sync completed **TeamBuildr** lifting workouts to **Hevy** automatically — designed for both interactive macOS use and unattended recurring runs on Linux servers, without Hevy Pro, without storing passwords, and without polluting workout descriptions.

## Installation

### Linux / unattended server (lean install, no browser cookie deps)
```bash
python3 -m venv .venv
.venv/bin/pip install --no-deps -r requirements.lock
# Or directly from pinned top-level dependencies:
# .venv/bin/pip install -r requirements.txt
```

### macOS / desktop (with browser cookie extraction)
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-macos.txt
# Or via pyproject extras:
# .venv/bin/pip install -e ".[macos-cookies]"
```

### Updating dependencies deliberately
Dependencies are pinned in `requirements.txt` / `pyproject.toml` with a transitive lockfile in `requirements.lock`. To update:
1. Create a fresh temporary venv (`python3 -m venv /tmp/tb-hevy-upgrade`).
2. Update versions in `requirements.txt` and `pyproject.toml`, then install: `/tmp/tb-hevy-upgrade/bin/pip install -r requirements.txt`.
3. Run the test suite (`pytest`) and a `--dry-run`.
4. Regenerate `requirements.lock` from the clean venv (`/tmp/tb-hevy-upgrade/bin/pip freeze | sort > requirements.lock`).

---

## State Directory

All runtime files live **outside the repo** in a configurable state directory:
- **Priority:** `--state-dir PATH` → `TB_HEVY_STATE_DIR` env var → `~/.local/state/teambuildr-to-hevy` (default, mode `0700`)

Layout inside the state directory:
```text
~/.local/state/teambuildr-to-hevy/
├── state.json              # Unified versioned sync state (assigned_date -> hevy_id, tb_hash, synced_at)
├── sync.lock               # Advisory lockfile (prevents overlapping runs from double-posting)
├── hevy-tokens.json        # Hevy access + rotating refresh token (mode 0600 from creation)
├── teambuildr-tokens.json  # TeamBuildr access (+ optional refresh/expires_at) token (mode 0600)
├── tb-cache/               # Cached TeamBuildr workout JSONs
└── hevy-cache/             # Cached Hevy exercise catalog
```

---

## Auth & Unattended Token Bootstrap (No Passwords Stored)

Passwords are never stored or scripted (Hevy web login uses reCAPTCHA). Instead:

### Option A: macOS / desktop browser cookies
Run `--login` once interactively to open TeamBuildr and Hevy in your browser and persist tokens into the state directory (`0600` permissions):
```bash
.venv/bin/python tb_hevy_sync.py --login --browser dia
```

### Option B: Linux / headless server token bootstrap
1. Copy `hevy-tokens.json` and `teambuildr-tokens.json` from your Mac's state directory (`~/.local/state/teambuildr-to-hevy/`) to your Linux server's state directory with `chmod 600` (e.g. via `scp`).
   - `hevy-tokens.json` format: `{"access_token": "...", "refresh_token": "...", "expires_at": "..."}`
   - `teambuildr-tokens.json` format: `{"access_token": "...", "refresh_token": "...", "expires_at": "..."}` (or set `TEAMBUILDR_ACCESS_TOKEN` env var).
2. **Hevy refresh:** Proactively refreshes before expiry (within 1 hour) via `POST /auth/refresh_token` and persists the rotated refresh token atomically with `0600` permissions from creation.
3. **TeamBuildr expiry & optional refresh:** TeamBuildr's access token is valid for ~15 days (tracked via `expires_at` / `tokenExpiration` cookie). The CLI warns on `stderr` within 3 days of expiry. If `refresh_token` is present in `teambuildr-tokens.json` and `TEAMBUILDR_CLIENT_ID` / `TEAMBUILDR_CLIENT_SECRET` are set in the environment, it also refreshes automatically via `POST /oauth/token` (`grant_type=refresh_token`).

### Check auth health (`--auth-status`)
Prints account identity and token expiry/validity for both services **without ever printing token values**:
```bash
.venv/bin/python tb_hevy_sync.py --auth-status --no-prompt
```

---

## Bootstrapping State on a New Machine (`--rebuild-state`)

Synced Hevy workouts have an empty description (no `"Synced from Teambuildr"` marker). To populate `state.json` on a fresh machine without duplicating your existing backlog:

```bash
# 1. Dry-run (default): matches existing Hevy workouts to TeamBuildr assignments by date, exercises, sets, and name
.venv/bin/python tb_hevy_sync.py --rebuild-state --all-history --no-prompt

# 2. Review matched / ambiguous / unmatched entries, then write state.json explicitly:
.venv/bin/python tb_hevy_sync.py --rebuild-state --all-history --confirm --no-prompt
```
Ambiguous matches are reported and never auto-written.

---

## CLI Usage

```bash
# Rolling 14-day window (recommended for recurring cron/systemd runs)
.venv/bin/python tb_hevy_sync.py --last-days 14 --no-prompt

# Prior calendar week (Mon–Sun)
.venv/bin/python tb_hevy_sync.py --last-week --dry-run

# Specific assignment date range
.venv/bin/python tb_hevy_sync.py --from 2026-12-01 --to 2026-12-24

# Backfill full history (from 2026-07-01 to today)
.venv/bin/python tb_hevy_sync.py --all-history

# Offline dry-run using local tb-cache/ and hevy-cache/ only
.venv/bin/python tb_hevy_sync.py --all-history --offline

# Force re-fetching TeamBuildr JSON even for older dates
.venv/bin/python tb_hevy_sync.py --last-days 30 --refresh-tb

# Delete all Hevy workouts tracked in state.json (add --dry-run to preview)
.venv/bin/python tb_hevy_sync.py --purge --dry-run
```

### Cache freshness
Dates within the last **14 days** (`--recent-refresh-days 14`) are **always re-fetched** from TeamBuildr so late completions or edits are picked up automatically. Older dates reuse `tb-cache/` unless `--refresh-tb` is passed.

### Changed-since-sync detection
`state.json` stores a SHA-256 hash (`tb_hash`) of the logged TeamBuildr items for each synced assignment date. If a previously synced TeamBuildr workout is edited later, the CLI reports `"status": "changed_since_sync"` instead of silently skipping or double-posting it.

### Exit codes (for schedulers & alerting)
- **`0`** — Success (all workouts synced or skipped cleanly)
- **`1`** — Partial failure (e.g. unmapped exercise, per-workout error, or lock contention)
- **`2`** — Auth failure or expired session (re-authenticate and refresh tokens)

### Scheduling recurring runs (Linux cron / systemd)
Run daily with a 14-day rolling overlap (idempotent via `state.json` + `sync.lock`):
```cron
# Daily at 22:00 local time
0 22 * * * TB_HEVY_STATE_DIR=/home/user/.local/state/teambuildr-to-hevy /path/to/teambuildr-to-hevy/.venv/bin/python /path/to/teambuildr-to-hevy/tb_hevy_sync.py --last-days 14 --no-prompt >> /var/log/tb-hevy-sync.log 2>&1
```
Alert on exit code `2` (auth expired) or `1` (unmapped exercise / partial error).

---

## Running Tests

```bash
.venv/bin/pip install pytest
.venv/bin/pytest -v
```
