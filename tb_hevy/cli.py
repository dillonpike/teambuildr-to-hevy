"""CLI entrypoint for TeamBuildr -> Hevy sync."""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

from tb_hevy.auth import (
    HEVY_LOGIN_URL,
    SUPPORTED_BROWSERS,
    TEAMBUILDR_LOGIN_URL,
    prompt_browser_login,
)
from tb_hevy.hevy import HevyClient
from tb_hevy.sync import purge_teambuildr_workouts, sync_range
from tb_hevy.teambuildr import TeambuildrClient, prior_week_monday_sunday
from tb_hevy.transform import DEFAULT_TZ


def main() -> None:
    p = argparse.ArgumentParser(
        description="Sync completed TeamBuildr lifting workouts to Hevy (skips jump sessions)."
    )
    p.add_argument("--last-week", action="store_true", help="Sync prior calendar week (Mon–Sun)")
    p.add_argument("--from", dest="date_from", type=str, help="Start assignment date (YYYY-MM-DD)")
    p.add_argument("--to", dest="date_to", type=str, help="End assignment date (YYYY-MM-DD)")
    p.add_argument("--all-history", action="store_true", help="Sync all history from 2026-07-01 to today")
    p.add_argument("--dry-run", action="store_true", help="Preview without posting to Hevy")
    p.add_argument("--offline", action="store_true", help="Dry-run using local tb-cache & catalog only")
    p.add_argument("--refresh-tb", action="store_true", help="Re-fetch TeamBuildr JSON even if cached")
    p.add_argument("--purge", action="store_true", help="Delete all Hevy workouts tagged Synced from Teambuildr")
    p.add_argument("--login", action="store_true", help="Open TeamBuildr and Hevy in your browser to refresh sessions")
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
    args = p.parse_args()

    tz = ZoneInfo(args.timezone)
    today = datetime.now(tz).date()
    interactive = not args.no_prompt

    if args.login:
        prompt_browser_login("TeamBuildr", TEAMBUILDR_LOGIN_URL)
        prompt_browser_login("Hevy", HEVY_LOGIN_URL)
        tb = TeambuildrClient.from_browser(browser=args.browser, interactive_login=False)
        hevy = HevyClient.authenticate(browser=args.browser, allow_refresh=True, interactive_login=False)
        print(json.dumps({"teambuildr_account": tb.account_code, "hevy_user": hevy.username}, indent=2))
        if not (args.last_week or args.date_from or args.all_history or args.purge):
            return

    hevy: HevyClient | None = None
    if not args.offline:
        hevy = HevyClient.authenticate(
            browser=args.browser,
            allow_refresh=True,
            interactive_login=interactive,
        )

    if args.purge:
        if hevy is None:
            raise SystemExit("--purge requires Hevy auth (cannot use with --offline)")
        print(json.dumps(purge_teambuildr_workouts(hevy, dry_run=args.dry_run), indent=2))
        if not (args.last_week or args.date_from or args.all_history):
            return

    if args.all_history:
        start, end = date(2026, 7, 1), today
    elif args.date_from:
        start = date.fromisoformat(args.date_from)
        end = date.fromisoformat(args.date_to) if args.date_to else today
    elif args.last_week:
        start, end = prior_week_monday_sunday(today)
    else:
        p.error("Specify one of --last-week, --from YYYY-MM-DD, --all-history, --purge, or --login")

    tb = (
        None
        if args.offline
        else TeambuildrClient.from_browser(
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
        dry_run=args.dry_run or args.offline,
        refresh_tb=args.refresh_tb,
        offline_cache_only=args.offline,
        workout_name=args.workout_name,
    )
    print(json.dumps({"range": [start.isoformat(), end.isoformat()], "results": results}, indent=2))


if __name__ == "__main__":
    main()
