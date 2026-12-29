"""CLI entrypoint for TeamBuildr -> Hevy sync with distinct exit codes."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from tb_hevy.auth import (
    HEVY_LOGIN_URL,
    SUPPORTED_BROWSERS,
    TEAMBUILDR_LOGIN_URL,
    AuthError,
    prompt_browser_login,
    redact_secrets,
)
from tb_hevy.hevy import HevyClient
from tb_hevy.state import StateLockError, StatePaths
from tb_hevy.sync import purge_teambuildr_workouts, rebuild_state, sync_range
from tb_hevy.teambuildr import (
    DEFAULT_RECENT_REFRESH_DAYS,
    TeambuildrClient,
    last_n_days_range,
    prior_week_monday_sunday,
)
from tb_hevy.transform import DEFAULT_TZ

EXIT_OK = 0
EXIT_PARTIAL = 1
EXIT_AUTH = 2


def _run_auth_status(paths: StatePaths, *, browser: str) -> int:
    report: dict[str, Any] = {
        "state_dir": str(paths.root),
        "teambuildr": {"valid": False},
        "hevy": {"valid": False},
    }
    ok = True

    try:
        tb = TeambuildrClient.from_browser(
            paths=paths,
            browser=browser,
            interactive_login=False,
            allow_refresh=False,
        )
        report["teambuildr"] = tb.auth_status()
    except AuthError as exc:
        ok = False
        report["teambuildr"] = {"valid": False, "error": redact_secrets(str(exc))}
    except Exception as exc:
        ok = False
        report["teambuildr"] = {"valid": False, "error": redact_secrets(str(exc))}

    try:
        hevy = HevyClient.authenticate(
            paths=paths,
            browser=browser,
            allow_refresh=True,
            interactive_login=False,
        )
        report["hevy"] = hevy.auth_status()
    except AuthError as exc:
        ok = False
        report["hevy"] = {"valid": False, "error": redact_secrets(str(exc))}
    except Exception as exc:
        ok = False
        report["hevy"] = {"valid": False, "error": redact_secrets(str(exc))}

    print(json.dumps(report, indent=2))
    return EXIT_OK if ok else EXIT_AUTH


def _resolve_date_range(
    p: argparse.ArgumentParser, args: argparse.Namespace, today: date
) -> tuple[date, date]:
    if args.all_history:
        return date(2026, 7, 1), today
    if args.date_from:
        start = date.fromisoformat(args.date_from)
        end = date.fromisoformat(args.date_to) if args.date_to else today
        return start, end
    if args.last_days is not None:
        return last_n_days_range(today, args.last_days)
    if args.last_week:
        return prior_week_monday_sunday(today)
    p.error(
        "Specify one of --last-week, --last-days N, --from YYYY-MM-DD, "
        "--all-history, --rebuild-state, --purge, --auth-status, or --login"
    )


def run_cli(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Sync completed TeamBuildr lifting workouts to Hevy (skips jump sessions)."
    )
    p.add_argument("--last-week", action="store_true", help="Sync prior calendar week (Mon–Sun)")
    p.add_argument(
        "--last-days",
        type=int,
        default=None,
        help="Sync rolling window of N days ending today (e.g. --last-days 14)",
    )
    p.add_argument("--from", dest="date_from", type=str, help="Start assignment date (YYYY-MM-DD)")
    p.add_argument("--to", dest="date_to", type=str, help="End assignment date (YYYY-MM-DD)")
    p.add_argument("--all-history", action="store_true", help="Sync all history from 2026-07-01 to today")
    p.add_argument("--dry-run", action="store_true", help="Preview without posting to Hevy")
    p.add_argument("--offline", action="store_true", help="Dry-run using local tb-cache & catalog only")
    p.add_argument("--refresh-tb", action="store_true", help="Re-fetch TeamBuildr JSON even if cached")
    p.add_argument(
        "--recent-refresh-days",
        type=int,
        default=DEFAULT_RECENT_REFRESH_DAYS,
        help=f"Always re-fetch TeamBuildr dates within the last N days (default: {DEFAULT_RECENT_REFRESH_DAYS})",
    )
    p.add_argument(
        "--state-dir",
        type=str,
        default=None,
        help="State directory for tokens, state.json, lockfile, and caches (or TB_HEVY_STATE_DIR)",
    )
    p.add_argument(
        "--auth-status",
        action="store_true",
        help="Print account identity and token expiry/validity for both services (never prints tokens)",
    )
    p.add_argument(
        "--rebuild-state",
        action="store_true",
        help="Match existing Hevy workouts to TeamBuildr assignments (dry-run by default; pass --confirm to write)",
    )
    p.add_argument(
        "--confirm",
        action="store_true",
        help="Confirm writing state.json during --rebuild-state",
    )
    p.add_argument(
        "--purge",
        action="store_true",
        help="Delete all Hevy workouts tracked in state.json",
    )
    p.add_argument(
        "--login",
        action="store_true",
        help="Open TeamBuildr and Hevy in your browser to refresh sessions",
    )
    p.add_argument("--workout-name", type=str, default=None, help="Override Hevy workout name")
    p.add_argument("--timezone", type=str, default=DEFAULT_TZ, help=f"IANA timezone (default: {DEFAULT_TZ})")
    p.add_argument(
        "--browser",
        choices=SUPPORTED_BROWSERS,
        default="auto",
        help="Browser to read cookies from (default: auto)",
    )
    p.add_argument(
        "--no-prompt",
        action="store_true",
        help="Never open a browser / prompt interactively (useful for cron/scripts)",
    )
    args = p.parse_args(argv)

    paths = StatePaths.resolve(args.state_dir)
    paths.ensure_dirs()

    tz = ZoneInfo(args.timezone)
    today = datetime.now(tz).date()
    interactive = not args.no_prompt

    if args.auth_status:
        return _run_auth_status(paths, browser=args.browser)

    if args.login:
        prompt_browser_login("TeamBuildr", TEAMBUILDR_LOGIN_URL)
        prompt_browser_login("Hevy", HEVY_LOGIN_URL)
        tb = TeambuildrClient.from_browser(
            paths=paths, browser=args.browser, interactive_login=False
        )
        hevy = HevyClient.authenticate(
            paths=paths, browser=args.browser, allow_refresh=True, interactive_login=False
        )
        print(
            json.dumps(
                {
                    "state_dir": str(paths.root),
                    "teambuildr_account": tb.account_code,
                    "hevy_user": hevy.username,
                },
                indent=2,
            )
        )
        if not (
            args.last_week
            or args.last_days is not None
            or args.date_from
            or args.all_history
            or args.purge
            or args.rebuild_state
        ):
            return EXIT_OK

    hevy: HevyClient | None = None
    if not args.offline:
        hevy = HevyClient.authenticate(
            paths=paths,
            browser=args.browser,
            allow_refresh=True,
            interactive_login=interactive,
        )

    if args.purge:
        if hevy is None:
            print("--purge requires Hevy auth (cannot use with --offline)", file=sys.stderr)
            return EXIT_PARTIAL
        print(json.dumps(purge_teambuildr_workouts(hevy, paths, dry_run=args.dry_run), indent=2))
        if not (
            args.last_week
            or args.last_days is not None
            or args.date_from
            or args.all_history
            or args.rebuild_state
        ):
            return EXIT_OK

    if args.rebuild_state:
        if hevy is None:
            print("--rebuild-state requires Hevy auth (cannot use with --offline)", file=sys.stderr)
            return EXIT_PARTIAL
        if args.all_history or args.date_from or args.last_week or args.last_days is not None:
            start, end = _resolve_date_range(p, args, today)
        else:
            start, end = date(2026, 7, 1), today
        tb = TeambuildrClient.from_browser(
            paths=paths, browser=args.browser, interactive_login=interactive
        )
        preview = rebuild_state(
            tb,
            hevy,
            start,
            end,
            tz,
            paths,
            apply=False,
            refresh_tb=args.refresh_tb,
            recent_refresh_days=args.recent_refresh_days,
        )
        should_apply = bool(args.confirm) and not args.dry_run
        if not should_apply and not args.dry_run and interactive and sys.stdin.isatty() and preview["matched_count"] > 0:
            print(json.dumps(preview, indent=2))
            ans = input(
                f"\nWrite {preview['matched_count']} matched entries to {paths.state_file}? [y/N]: "
            ).strip().lower()
            should_apply = ans in ("y", "yes")
        if should_apply:
            report = rebuild_state(
                tb,
                hevy,
                start,
                end,
                tz,
                paths,
                apply=True,
                refresh_tb=False,
                recent_refresh_days=0,
            )
        else:
            report = preview
        print(json.dumps(report, indent=2))
        return EXIT_PARTIAL if report["error_count"] > 0 else EXIT_OK

    start, end = _resolve_date_range(p, args, today)
    tb = (
        None
        if args.offline
        else TeambuildrClient.from_browser(
            paths=paths,
            browser=args.browser,
            interactive_login=interactive,
        )
    )
    results = sync_range(
        tb,
        hevy,
        start,
        end,
        tz,
        paths=paths,
        dry_run=args.dry_run or args.offline,
        refresh_tb=args.refresh_tb,
        recent_refresh_days=args.recent_refresh_days,
        offline_cache_only=args.offline,
        workout_name=args.workout_name,
        today=today,
    )
    print(json.dumps({"range": [start.isoformat(), end.isoformat()], "results": results}, indent=2))

    has_errors = any(r.get("status") == "error" for r in results)
    return EXIT_PARTIAL if has_errors else EXIT_OK


def main() -> None:
    try:
        code = run_cli()
    except AuthError as exc:
        print(f"AUTH ERROR: {redact_secrets(str(exc))}", file=sys.stderr)
        raise SystemExit(EXIT_AUTH) from None
    except StateLockError as exc:
        print(f"LOCK ERROR: {redact_secrets(str(exc))}", file=sys.stderr)
        raise SystemExit(EXIT_PARTIAL) from None
    except Exception as exc:
        print(f"ERROR: {redact_secrets(str(exc))}", file=sys.stderr)
        raise SystemExit(EXIT_PARTIAL) from None
    raise SystemExit(code)


if __name__ == "__main__":
    main()
