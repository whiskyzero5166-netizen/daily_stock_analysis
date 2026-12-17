"""Offline replay of original creation times, independent of the runner clock."""
from datetime import datetime, timedelta

import pytest
import yaml

from scripts.check_us_schedule import CRON, NY, WORKFLOW_PATH, decide
from src.core import trading_calendar

ENV = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_RUN_ID": "19", "GITHUB_RUN_ATTEMPT": "1",
       "GITHUB_SHA": "abc", "SCHEDULE_CRON": CRON}


def replay(stamp, *, already=False, queued=0, env=ENV, claim_reader=None):
    created = datetime.fromisoformat(stamp)
    now = created + timedelta(minutes=queued)

    def read(path):
        if path.startswith("runs/"):
            return {"id": int(path.split("/")[1]), "head_branch": "main", "event": "schedule",
                    "head_sha": "abc", "path": WORKFLOW_PATH, "run_attempt": int(env["GITHUB_RUN_ATTEMPT"]),
                    "created_at": created.isoformat(), "run_started_at": now.isoformat()}
        assert path.startswith("artifacts?name=us-session-")
        if claim_reader:
            return claim_reader(path)
        rows = [{"name": path.split("=")[1].split("&")[0], "expired": False,
                 "workflow_run": {"id": 14, "head_branch": "main", "head_repository_id": 2,
                                  "repository_id": 2}}] if already else []
        return {"total_count": len(rows), "artifacts": rows}

    return decide(now, env, read)


@pytest.mark.parametrize("stamp,day,phase", [
    ("2026-11-23T23:30:00Z", "2026-11-23", "postmarket"),
    ("2026-11-24T05:30:00Z", "2026-11-23", "premarket"),
    ("2026-11-24T13:30:00Z", "2026-11-23", "premarket"),
    ("2026-11-24T07:02:28Z", "2026-11-23", "premarket"),  # 78
    ("2026-11-25T05:37:01Z", "2026-11-24", "premarket"),  # 79
    ("2026-11-26T05:21:00Z", "2026-11-25", "non_trading"),  # 80
    ("2026-11-27T23:30:00Z", "2026-11-27", "postmarket"),  # early close
    ("2026-11-28T05:30:00Z", "2026-11-27", "non_trading"),
])
def test_scheduled_slot(stamp, day, phase):
    result = replay(stamp)
    assert result["should_run"] and result["target_session_date"] == day == result["latest_completed_session"]
    assert result["market_phase"] == phase
    assert result["scheduled_at"] == day + "T18:30:00-05:00"
    close_hour = 18 if day == "2026-11-27" else 21
    assert datetime.fromisoformat(result["regular_close_at"]).hour == close_hour


@pytest.mark.parametrize("stamp", ["2026-11-26T23:30:00Z", "2026-11-27T05:16:23Z"])  # 81
def test_holiday_never_rolls_back(stamp):
    result = replay(stamp)
    assert not result["should_run"] and result["skip_reason"] == "us_market_holiday"
    assert result["target_session_date"] is None and result["latest_completed_session"] == "2026-11-25"


def test_duplicate_and_queue_delay():
    result = replay("2026-11-27T23:31:00Z", already=True, queued=400)
    assert result["target_session_date"] == "2026-11-27"
    assert result["skip_reason"] == "session_already_claimed" and not result["should_run"]
    assert replay("2026-11-27T23:31:00Z", queued=1510)["error"] == "outside_schedule_window"


@pytest.mark.parametrize("stamp", ["2026-11-29T01:00:00Z", "2026-11-30T13:00:00Z", "2026-11-24T14:30:00Z",
                                   "2026-11-27T18:05:00Z", "2026-11-25T23:29:00Z"])
def test_missing_or_ambiguous_slot_fails(stamp):
    assert replay(stamp)["error"] == "outside_schedule_window"


@pytest.mark.parametrize("day,hour", [("03-06", 23), ("03-09", 22), ("10-30", 22), ("11-02", 23)])
def test_dst(day, hour):
    plan = replay(f"2026-{day}T{hour}:30:00Z")
    assert plan["should_run"]
    assert datetime.fromisoformat(plan["scheduled_at"]).astimezone(NY).hour == 18


def test_unavailable_calendar_and_manual(monkeypatch):
    monkeypatch.setattr(trading_calendar, "_XCALS_AVAILABLE", False)
    assert replay("2026-11-23T23:30:00Z")["error"] == "us_calendar_unavailable"
    assert replay("2026-11-23T23:30:00Z", env={"GITHUB_EVENT_NAME": "workflow_dispatch"})["should_run"]


def test_unavailable_evidence_is_not_a_holiday():
    now = datetime.fromisoformat("2026-11-23T23:30:00Z")
    assert decide(now, ENV, lambda path: {})["error"] == "schedule_metadata_unavailable"
    assert replay(now.isoformat(), env={**ENV, "GITHUB_SHA": "other"})["error"] == "schedule_identity_mismatch"
    assert replay(now.isoformat(), env={**ENV, "SCHEDULE_CRON": "unknown"})["error"] == "unknown_cron"


def test_missing_claim_evidence_stops_analysis():
    def timeout(path):
        raise TimeoutError()

    stamp = "2026-11-23T23:30:00Z"
    for reader in (timeout, lambda path: {}, lambda path: {"artifacts": [], "total_count": 1}):
        result = replay(stamp, claim_reader=reader)
        assert not result["should_run"] and result["error"] == "session_claim_unavailable"
    retry = {**ENV, "GITHUB_RUN_ATTEMPT": "2"}
    assert replay(stamp, env=retry)["error"] == "unconfirmed_schedule_retry"
    assert replay(stamp, env=retry, already=True)["skip_reason"] == "session_already_claimed"


def test_action_contract():
    from pathlib import Path

    workflow = yaml.load(Path(WORKFLOW_PATH).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert workflow["on"]["schedule"] == [{"cron": CRON, "timezone": "America/New_York"}]
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert inputs["mode"]["options"] == ["full", "market-only", "stocks-only"] and "force_run" in inputs
    assert workflow["permissions"] == {"contents": "read", "actions": "read"}
    assert workflow["concurrency"]["cancel-in-progress"] == "false"
    steps = workflow["jobs"]["analyze"]["steps"]
    claim = next(s for s in steps if s.get("id") == "claim")
    analysis = next(s for s in steps if s.get("id") == "analysis")
    assert steps.index(claim) < steps.index(analysis) and "steps.claim.outcome == 'success'" in analysis["if"]
    assert claim["with"]["name"].startswith("us-session-")
    for key, default in (("REPORT_TYPE", "full"), ("MARKET_REVIEW_REGION", "us"), ("REPORT_LANGUAGE", "zh")):
        assert f"vars.{key} || secrets.{key} || '{default}'" in analysis["env"][key]
    assert "vars.STOCK_LIST || secrets.STOCK_LIST" in analysis["env"]["STOCK_LIST_CONFIG"]
    assert steps[-2]["if"] == steps[-1]["if"] == "always()"
    upload = steps[-1]["with"]
    assert upload["name"] == "analysis-reports-${{ github.run_number }}"
    assert upload["retention-days"] == "30" and upload["path"].endswith("/analysis-bundle/")
