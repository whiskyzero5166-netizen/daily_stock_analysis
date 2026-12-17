# -*- coding: utf-8 -*-
"""Publish run-scoped report aliases and validate explicit partial outcomes.

This script reads outputs only. It never starts analysis, sends notifications,
loads portfolio snapshots, or copies the process environment into artifacts.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.services.report_run_context import aware_timestamp, execution_plan, identity_issues, report_run_context
from src.services.report_validation import validate_price_change
from src.services.stock_list_parser import split_stock_list


def expected_outputs(env, tokens):
    from main import _classify_stock_list_tokens, _compute_trading_day_filter

    mode = env.get("ANALYSIS_MODE", "full")
    classified = _classify_stock_list_tokens(tokens, entry_label="Artifact validation")
    if classified is None:
        raise ValueError("unsupported_stock_list")
    codes = [] if mode == "market-only" else classified[0]
    config = SimpleNamespace(
        trading_day_check_enabled=env.get("TRADING_DAY_CHECK_ENABLED", "true").lower() == "true",
        market_review_enabled=mode == "market-only" or env.get("MARKET_REVIEW_ENABLED", "true").lower() == "true",
        market_review_region=env.get("MARKET_REVIEW_REGION", "us"),
    )
    args = SimpleNamespace(force_run=env.get("FORCE_RUN", "false").lower() == "true",
                           no_market_review=mode == "stocks-only")
    codes, region, skip = _compute_trading_day_filter(config, args, codes)
    review = config.market_review_enabled and not args.no_market_review and region != ""
    return codes, review, skip


def validate_stocks(summary, run, codes):
    from src.core.trading_calendar import get_market_for_stock, get_market_now

    issues = run["issues"]
    requested = summary["requested_codes"]
    analyzed = summary["analyzed_codes"]
    failed = summary["failed_codes"]
    records = summary["stocks"]
    run.update({key: summary[key] for key in ("requested_codes", "analyzed_codes", "failed_codes", "counts")})
    run["data_quality"] = summary.get("data_quality")
    if set(requested) != set(codes) or summary.get("expected_codes") != requested:
        issues.append("stock_universe_mismatch")
    expected_status = "complete" if not failed else "partial" if analyzed else "failed"
    record_codes = [item["code"] for item in records]
    if (summary.get("status") != expected_status
            or sorted(requested) != sorted(analyzed + failed)
            or len(requested) != len(set(requested)) or sorted(record_codes) != sorted(requested)
            or summary["counts"] != {"requested": len(requested), "analyzed": len(analyzed), "failed": len(failed)}
            or any(item["status"] != ("analyzed" if item["code"] in analyzed else "failed") for item in records)
            or any(item.get("score") is not None or item.get("failure_reason") not in {
                "rate_limited", "provider_unavailable", "timeout", "analysis_failed", "no_result"
            } for item in records if item["code"] in failed)):
        issues.append("stock_summary_inconsistent")
    elif failed:
        issues.append("stock_coverage_incomplete" if analyzed else "all_stocks_failed")
    close = aware_timestamp(run["regular_close_at"]) if run["event"] == "schedule" else None
    dates = set()
    for item in records:
        if item["status"] != "analyzed":
            continue
        quote = item["quote"]
        if not isinstance(item.get("data_quality"), dict) or not isinstance(quote, dict):
            issues.append("stock_quality_missing")
            continue
        validation = validate_price_change(quote)
        if validation["status"] == "mismatch":
            issues.append("stock_price_arithmetic_mismatch")
        if get_market_for_stock(item["code"]) != "us":
            continue
        day = quote.get("quote_session_date")
        if day:
            dates.add(day)
        observed = aware_timestamp(quote.get("provider_timestamp"))
        fetched = aware_timestamp(quote.get("fetched_at"))
        if close and ((observed and observed < close) or (not observed and not quote.get("quote_date"))):
            issues.append("stock_close_unconfirmed")
        if (not day or day != run["trading_session_date"] or quote.get("date") != day
                or (quote.get("quote_date") and quote["quote_date"] != day)
                or (observed and get_market_now("us", current_time=observed).date().isoformat() != day)
                or quote.get("is_stale") is True):
            issues.append("stock_quote_stale_or_undated")
        if (validation["status"] == "unverified" or not quote.get("source") or not quote.get("currency")
                or quote.get("data_quality") not in {"partial", "ok"}
                or not quote.get("quote_session") or not isinstance(quote.get("missing_fields"), list)
                or not {"provider_timestamp", "is_stale", "freshness"}.issubset(quote)
                or (quote.get("provider_timestamp") is not None and observed is None)
                or not fetched or fetched < aware_timestamp(run["reference_time"])
                or fetched > aware_timestamp(summary["generated_at"])
                or not quote.get("price") or not quote.get("prev_close")
                or quote.get("pct_chg") is None or (observed and observed > fetched)
                or (not observed and "provider_timestamp" not in quote["missing_fields"])):
            issues.append("stock_quality_missing")
    run["quote_session_dates"] = sorted(dates)


def collect_reports(reports, latest, run, codes, review, region):
    issues = run["issues"]
    for stem, alias in (("report", "summary.json"), ("market_review", "market_review.json")):
        stock = stem == "report"
        if not (codes if stock else review):
            continue
        prefix = "stock" if stock else "market"
        # A clean runner should produce exactly one aggregate per type. Never
        # borrow a different day's JSON to fill an incomplete pair.
        paths = list(reports.glob(stem + "_????????.md"))
        if len(paths) > 1:
            issues.append(prefix + "_report_ambiguous")
            continue
        if paths and paths[0].read_text(encoding="utf-8").strip():
            shutil.copyfile(paths[0], latest / (stem + ".md"))
            run["files"][stem + ".md"] = paths[0].name
        else:
            issues.append("stock_report_missing" if stock else "market_review_missing")
        summaries = [paths[0].with_suffix(".json")] if paths else list(reports.glob(stem + "_????????.json"))
        if len(summaries) != 1 or not summaries[0].is_file():
            issues.append(prefix + "_summary_missing")
            continue
        summary = json.loads(summaries[0].read_text(encoding="utf-8"))
        issues.extend(identity_issues(summary, run))
        if summary.get("schema_version") != 1:
            issues.append(prefix + "_summary_schema_mismatch")
        if stock:
            validate_stocks(summary, run, codes)
        elif region == "us":
            session = run["trading_session_date"]
            indices = summary.get("indices")
            if (summary.get("region") != "us" or summary.get("date") != session
                    or not indices or any(idx.get("quote_date") != session for idx in indices)):
                issues.append("market_bar_date_mismatch")
        shutil.copyfile(summaries[0], latest / alias)
        run["files"][alias] = summaries[0].name


def validate_run(reports, latest, run, env, plan):
    issues = run["issues"]
    scheduled = run["event"] == "schedule"
    if not plan or plan.get("error") or env.get("PREFLIGHT_OUTCOME") != "success":
        issues.append(plan.get("error") or "preflight_failed")
        return
    if scheduled and (not run["scheduled_at"] or not run["schedule_basis"]
                      or run["source_branch"] != "main" or not aware_timestamp(plan.get("reference_time"))):
        issues.append("schedule_metadata_invalid")
        return
    if not plan.get("should_run"):
        reason = plan.get("skip_reason")
        if (scheduled and env.get("ANALYSIS_STEP_OUTCOME") == "skipped"
                and reason in {"us_market_holiday", "session_already_claimed"}):
            run.update(status="skipped", skip_reason=reason)
        else:
            issues.append("unexpected_skip")
        return
    if scheduled:
        if env.get("CLAIM_OUTCOME") != "success":
            issues.append("session_claim_failed")
            return
        close = aware_timestamp(run["regular_close_at"])
        if not close or close > aware_timestamp(run["reference_time"]):
            issues.append("target_close_unconfirmed")
        if not run["target_session_date"] or run["target_session_date"] != run["trading_session_date"]:
            issues.append("target_session_mismatch")
    if not all(run.get(key) for key in ("workflow_run_id", "workflow_run_attempt", "head_sha", "source_branch")):
        issues.append("run_identity_missing")
    if env.get("ANALYSIS_STEP_OUTCOME") != "success":
        issues.append("analysis_step_failed")
    expected = run["expected_codes"]
    codes, review, skip = expected_outputs(env, expected)
    if skip and not scheduled and not issues:
        run.update(status="skipped", skip_reason="non_trading_day")
        return
    if run["mode"] != "market-only" and (
        not codes or sorted(codes) != sorted(expected) or len(set(expected)) != len(expected)
    ):
        issues.append("stock_universe_mismatch")
    if run["mode"] == "full" and not review:
        issues.append("full_market_review_unavailable")
    if not codes and not review:
        issues.append("no_analysis_targets")
    collect_reports(reports, latest, run, codes, review, env.get("MARKET_REVIEW_REGION", "us"))
    if not issues:
        run["status"] = "complete"
    elif set(issues) == {"stock_coverage_incomplete"}:
        run["status"] = "partial"


def publish_reports(reports_dir=None, env=None):
    env = os.environ if env is None else env
    reports = Path(reports_dir) if reports_dir is not None else ROOT / "reports"
    latest = reports / "latest"
    latest.mkdir(parents=True, exist_ok=True)
    for alias in ("report.md", "market_review.md", "market_review.json", "summary.json", "run.json"):
        (latest / alias).unlink(missing_ok=True)
    fallback = "" if env.get("GITHUB_EVENT_NAME") == "schedule" else "600519"
    tokens = split_stock_list(env.get("STOCK_LIST_CONFIG") or env.get("STOCK_LIST") or fallback)
    run = {
        "schema_version": 1, "mode": env.get("ANALYSIS_MODE", "full"), "status": "failed",
        "issues": [], "files": {}, "expected_codes": [token.upper() for token in tokens],
        "requested_codes": [], "analyzed_codes": [], "failed_codes": [], "quote_session_dates": [],
        "counts": {"requested": 0, "analyzed": 0, "failed": 0},
    }
    try:
        run.update(report_run_context(env))
        validate_run(reports, latest, run, env, execution_plan(env))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        run["issues"].append("report_validation_error")
    run["issues"] = list(dict.fromkeys(run["issues"]))
    (latest / "run.json").write_text(json.dumps(run, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    line = f"Report status: {run['status']}, details: {run.get('skip_reason') or ', '.join(run['issues']) or 'none'}.\n"
    print(line.strip())
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
            handle.write("## Analysis artifact validation\n\n" + line)
    return run


def stage_bundle(reports, destination, run):
    """Preserve the reports/ ZIP prefix without uploading logs or other files."""
    root = destination / "reports"
    (root / "latest").mkdir(parents=True)
    shutil.copyfile(reports / "latest/run.json", root / "latest/run.json")
    for alias, source in run["files"].items():
        shutil.copyfile(reports / "latest" / alias, root / "latest" / alias)
        shutil.copyfile(reports / source, root / source)


def report_exit_code(outcome):
    return int(outcome["status"] == "failed")


if __name__ == "__main__":
    result = publish_reports()
    stage_bundle(ROOT / "reports", Path(os.environ["RUNNER_TEMP"]) / "analysis-bundle", result)
    raise SystemExit(report_exit_code(result))
