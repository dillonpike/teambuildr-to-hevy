# teambuildr-to-hevy

Sync completed **TeamBuildr** lifting workouts to **Hevy** automatically, using your existing browser sessions — no Hevy Pro API key, no passwords in the CLI, and no manual CSV export required.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### Browser-agnostic auth & interactive login
The CLI reads session cookies automatically across browsers (`--browser auto`, default):
- **macOS Chromium browsers:** Dia, Arc, Chrome, Brave, Edge, Vivaldi, Cursor (via SQLite + macOS Keychain `<Browser> Safe Storage`)
- **Firefox / Safari / Linux / Windows:** via `browser-cookie3`

If either TeamBuildr or Hevy is signed out / expired when running interactively, the app **opens the login page in your default browser** and waits for you to press Enter after signing in — you never type your email or password into the CLI.

> **macOS Keychain note:** On first run, macOS may prompt to allow reading `<Browser> Safe Storage` to decrypt local cookies. Hevy tokens are cached in `hevy-tokens.json` (gitignored, `chmod 600`).

### Optional environment variables
- `TEAMBUILDR_ACCESS_TOKEN` — override browser cookie extraction for TeamBuildr.
- `TEAMBUILDR_ACCOUNT_CODE` — override auto-discovery from `GET /me`.
- `COOKIE_DB` (or `DIA_COOKIE_DB`, `CHROME_COOKIE_DB`, `ARC_COOKIE_DB`, `BRAVE_COOKIE_DB`, `EDGE_COOKIE_DB`, `VIVALDI_COOKIE_DB`, `CURSOR_COOKIE_DB`) — override cookie SQLite path.

## CLI Usage

```bash
# Open TeamBuildr + Hevy in your browser to refresh sessions
.venv/bin/python tb_hevy_sync.py --login

# Preview last calendar week (Mon–Sun) without writing to Hevy
.venv/bin/python tb_hevy_sync.py --last-week --dry-run

# Sync last week to Hevy (idempotent: skips workouts already synced)
.venv/bin/python tb_hevy_sync.py --last-week

# Force a specific browser (auto, dia, arc, chrome, brave, edge, vivaldi, firefox, safari, cursor)
.venv/bin/python tb_hevy_sync.py --last-week --browser chrome

# Non-interactive mode for cron / scripts (never opens browser)
.venv/bin/python tb_hevy_sync.py --last-week --no-prompt

# Sync a specific assignment date range
.venv/bin/python tb_hevy_sync.py --from 2026-12-01 --to 2026-12-24

# Backfill full history (from 2026-07-01 to today)
.venv/bin/python tb_hevy_sync.py --all-history

# Offline dry-run using local tb-cache/ and hevy-cache/ only
.venv/bin/python tb_hevy_sync.py --all-history --offline

# Re-fetch TeamBuildr JSON even if cached locally
.venv/bin/python tb_hevy_sync.py --last-week --refresh-tb

# Delete all Hevy workouts tagged "Synced from Teambuildr" (can combine with --last-week)
.venv/bin/python tb_hevy_sync.py --purge --last-week
```

## Architecture (for contributors & AI agents)

```text
teambuildr-to-hevy/
├── tb_hevy_sync.py               # Thin CLI entrypoint
├── exercise_mappings.json        # Strict TB -> Hevy mappings, skip list, custom exercises
├── hevy-workout-name-rules.json  # Fallback weekday -> workout name map
└── tb_hevy/
    ├── auth.py                   # macOS Chromium cookie decryption + token file cache
    ├── teambuildr.py             # TeamBuildr API client (/me, /workouts/overview, /workouts/{date})
    ├── hevy.py                   # Hevy unofficial mobile API client (catalog, custom exercises, CRUD)
    ├── mapping.py                # Config-driven exercise resolution + content-based workout naming
    ├── transform.py              # 1 TB assignment -> 1 Hevy workout payload
    ├── sync.py                   # Range sync, idempotent deduplication, purge, offline dry-run
    └── cli.py                    # Argument parsing
```

### Core design rules
1. **1 TeamBuildr assignment = 1 Hevy workout:** All logged lifts (`type == "L"`) from a single TeamBuildr assignment stay together in one Hevy workout even if you split training across two days.
2. **Dated by actual completion time:** `startTime` uses the earliest `firstActivityTimestamp` on the workout's lifts (in `--timezone`, default `Australia/Sydney`), and `endTime` is clipped to that same day (fallback +45 min) so multi-day splits don't create 24+ hour workouts.
3. **No jump sessions:** Assignments containing `Jump Session` (or containing only isometric holds / warmups) are skipped.
4. **Strict exercise mapping (no silent fuzzy matching):** Every exercise is resolved from `exercise_mappings.json` (case-insensitive) or an exact match in Hevy's built-in/custom catalog. Unmapped exercises raise `UnmappedExerciseError` so they can be mapped explicitly instead of silently matching the wrong lift.
5. **Idempotent sync:** Each synced Hevy workout includes `Synced from Teambuildr · assigned YYYY-MM-DD` in its description. Before posting, `sync.py` queries Hevy's `GET /user_calendar_workouts/{year}/{month}` + `GET /workout/{short_id}` (plus the local manifest `hevy-teambuildr-sync-ids.json`) and skips any assignment date already present.

### How to extend
- **Map a new TeamBuildr exercise:** Add an entry under `"mappings"` in `exercise_mappings.json`:
  ```json
  "TB Exercise Name": {
    "hevy_title": "Exact Hevy Catalog Title",
    "note_prefix": "Optional text prepended to exercise notes"
  }
  ```
- **Skip an exercise:** Add its TeamBuildr name to `"skip_exercises"` in `exercise_mappings.json`.
- **Add a custom Hevy exercise:** Add its spec under `"custom_exercises"` in `exercise_mappings.json` (`exercise_type`: `weight_reps`, `weight_duration`, `reps_only`, etc.). Hevy allows up to 7 custom exercises on free accounts; they are auto-created on sync if not already present.
- **Adjust workout naming:** Edit `infer_workout_name()` in `tb_hevy/mapping.py` (content-based rules) or `hevy-workout-name-rules.json` (weekday fallback).

### API quirks to know
- **TeamBuildr:** `GET /me/accounts/{accountCode}/workouts/{YYYY-MM-DD}?organizeBySession=true` requires `AppVersion: 3.0.0`, `Platform: Webapp`, `Origin`/`Referer: https://app-v3.teambuildr.com`. `GET /workouts/overview` requires monthly-ish `dateRangeStart` / `dateRangeEnd` chunks (full-year ranges return HTTP 400).
- **Hevy:** Uses the unofficial iOS API (`POST /workout` with camelCase body + `x-api-key`). `GET /user_workouts_paged` can return HTTP 400 on some tokens, so listing/deduplication uses `GET /user_calendar_workouts/{year}/{month}` + `GET /workout/{short_id}` instead. Updating an existing workout in place via `POST /workout` often does not persist note/exercise edits — use `--purge` and re-sync instead.
