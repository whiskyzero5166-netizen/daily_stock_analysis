"""Resolve one NY cron slot. Read Actions metadata only, never dispatch a run."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core import trading_calendar as calendar
from src.services.report_run_context import WORKFLOW_PATH, aware_timestamp

NY = ZoneInfo(calendar.MARKET_TIMEZONE["us"])
CRON = "30 18 * * 1-5"


def github_get(path):
    request = Request(
        f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/actions/{path}",
        headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"]},
    )
    with urlopen(request, timeout=15) as response:
        return json.load(response)


def session_claimed(session, get):
    # Concurrency serializes the read + upload. The marker outlives the entire
    # eligibility window, including reruns, cancellations and partial results.
    name = f"us-session-{session}"
    listing = get(f"artifacts?name={name}&per_page=100")
    artifacts = listing["artifacts"]
    if not isinstance(artifacts, list) or listing["total_count"] != len(artifacts):
        raise ValueError("claim_lookup_incomplete")
    for artifact in artifacts:
        if artifact["name"] != name or artifact["expired"]:
            raise ValueError("claim_metadata_invalid")
        owner = artifact["workflow_run"]
        if owner["head_branch"] != "main" or owner["head_repository_id"] != owner["repository_id"]:
            continue
        previous = get(f"runs/{owner['id']}")
        if (previous["event"] == "schedule" and previous["path"] == WORKFLOW_PATH
                and previous["head_branch"] == "main"):
            return True
    return False


def decide(now, env, get=github_get):
    result = {"reference_time": now.isoformat(), "should_run": False, "target_session_date": None}
    scheduled = env.get("GITHUB_EVENT_NAME") == "schedule"
    phase = calendar.build_market_phase_context(market="us", current_time=now)
    latest = calendar.resolve_historical_daily_bar_date("us", phase.session_date, phase.phase.value)
    result.update(market_phase=phase.phase.value, latest_completed_session=latest.isoformat() if latest else None)

    def fail(issue):
        return {**result, "error": issue}

    if not scheduled:
        return {**result, "should_run": True, "schedule_basis": "manual"}
    if not latest or phase.phase == calendar.MarketPhase.UNKNOWN:
        return fail("us_calendar_unavailable")
    if env.get("SCHEDULE_CRON") != CRON:
        return fail("unknown_cron")
    try:
        run = get("runs/" + env["GITHUB_RUN_ID"])
        if (run["path"] != WORKFLOW_PATH or run["head_branch"] != "main" or run["event"] != "schedule"
                or str(run["id"]) != env["GITHUB_RUN_ID"] or run["head_sha"] != env["GITHUB_SHA"]
                or str(run["run_attempt"]) != env["GITHUB_RUN_ATTEMPT"]):
            return fail("schedule_identity_mismatch")
        created = aware_timestamp(run["created_at"])
        started = aware_timestamp(run["run_started_at"])
    except (OSError, KeyError, TypeError, ValueError):
        return fail("schedule_metadata_unavailable")
    if not created or not started or not created <= started <= now:
        return fail("invalid_schedule_time")
    local = created.astimezone(NY)
    day = local.date() if local.time() >= time(18, 30) else local.date() - timedelta(days=1)
    slot = datetime.combine(day, time(18, 30), NY)
    result.update(schedule_basis="inferred_from_created_at_and_ny_cron", scheduled_at=slot.isoformat(),
                  run_created_at=created.isoformat(), run_started_at=started.isoformat())
    # Never scan back over a weekend or holiday. Accept only the evening
    # or following morning, ending at the next regular opening (also Sat).
    try:
        exchange = calendar.xcals.get_calendar("XNYS")
        tomorrow = day + timedelta(days=1)
        cutoff = (exchange.session_open(tomorrow).to_pydatetime() if exchange.is_session(tomorrow)
                  else datetime.combine(tomorrow, time(9, 30), NY))
        if day.weekday() >= 5 or now >= cutoff:
            return fail("outside_schedule_window")
        if not exchange.is_session(day):
            return {**result, "skip_reason": "us_market_holiday"}
        result["target_session_date"] = day.isoformat()
        close = exchange.session_close(day)
        result["regular_close_at"] = close.isoformat()
        if close > now or day != latest:
            return fail("target_not_latest_completed_session")
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return fail("us_calendar_unavailable")
    try:
        if session_claimed(day.isoformat(), get):
            return {**result, "skip_reason": "session_already_claimed"}
    except (OSError, KeyError, TypeError, ValueError):
        return fail("session_claim_unavailable")
    if run["run_attempt"] != 1:
        return fail("unconfirmed_schedule_retry")
    return {**result, "should_run": True}


if __name__ == "__main__":
    decision = decide(datetime.now(timezone.utc), os.environ)
    marker = Path(os.environ["RUNNER_TEMP"]) / "us-session.json"
    marker.write_text(json.dumps(decision), encoding="utf-8")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("should_run=" + str(decision["should_run"]).lower(), file=output)
        print("session=" + (decision["target_session_date"] or ""), file=output)
    print(json.dumps(decision))
    raise SystemExit(int("error" in decision))
