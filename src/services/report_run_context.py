"""Public run identity and exchange-session metadata. No credentials or accounts."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

WORKFLOW_PATH = ".github/workflows/00-daily-analysis.yml"


def aware_timestamp(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (ValueError, TypeError):
        return None


def execution_plan(env=None):
    """Private runner metadata only. Never copy credential-bearing event payloads."""
    env = os.environ if env is None else env
    if not env.get("RUNNER_TEMP"):
        return {}
    path = Path(env["RUNNER_TEMP"]) / "us-session.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def report_run_context(env=None, now=None):
    from src.core.trading_calendar import build_market_phase_context, resolve_historical_daily_bar_date

    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    # Freeze once per workflow, not once per stock; crossing UTC midnight must
    # not change a run's expected trading session or identity.
    plan = execution_plan(env)
    reference = aware_timestamp(plan.get("reference_time")) or now
    phase = build_market_phase_context(market="us", current_time=reference)
    session = resolve_historical_daily_bar_date("us", phase.session_date, phase.phase.value)
    return {
        "workflow": WORKFLOW_PATH,
        "workflow_run_id": env.get("GITHUB_RUN_ID"),
        "workflow_run_attempt": env.get("GITHUB_RUN_ATTEMPT"),
        "source_branch": env.get("GITHUB_REF_NAME"),
        "commit_sha": env.get("GITHUB_SHA"),
        "head_sha": env.get("GITHUB_SHA"),
        "event": env.get("GITHUB_EVENT_NAME"),
        "workflow_ref": env.get("GITHUB_WORKFLOW_REF"),
        "generated_at": now.astimezone(timezone.utc).isoformat(),
        "reference_time": reference.isoformat(),
        "run_started_at": plan.get("run_started_at"),
        "run_created_at": plan.get("run_created_at"),
        "scheduled_at": plan.get("scheduled_at"),
        "regular_close_at": plan.get("regular_close_at"),
        "schedule_basis": plan.get("schedule_basis"),
        "target_session_date": plan.get("target_session_date"),
        "latest_completed_session": session.isoformat() if session else None,
        "market_phase": phase.phase.value,
        "market_phase_context": phase.to_dict(),
        "trading_session_date": session.isoformat() if session else None,
        "session_market": "us",
    }


def identity_issues(document, expected):
    issues = []
    workflow_ref = expected.get("workflow_ref")
    if workflow_ref and f"/{WORKFLOW_PATH}@" not in workflow_ref:
        issues.append("actual_workflow_path_mismatch")
    if workflow_ref and expected.get("source_branch") and not workflow_ref.endswith("@refs/heads/" + expected["source_branch"]):
        issues.append("workflow_branch_mismatch")
    for key in ("workflow", "workflow_run_id", "workflow_run_attempt", "source_branch", "commit_sha",
                "head_sha", "workflow_ref", "target_session_date", "reference_time", "event",
                "schedule_basis", "scheduled_at", "regular_close_at", "latest_completed_session"):
        if expected.get(key) and str(document.get(key)) != str(expected[key]):
            issues.append("identity_mismatch:" + key)
    generated = aware_timestamp(document.get("generated_at"))
    reference = aware_timestamp(expected.get("reference_time"))
    now = aware_timestamp(expected.get("generated_at"))
    if generated is None or (reference and generated < reference) or (now and (generated - now).total_seconds() > 60):
        issues.append("generation_timestamp_invalid")
    if (expected.get("trading_session_date") is None
            or document.get("trading_session_date") != expected["trading_session_date"]):
        issues.append("trading_session_mismatch")
    return issues


def write_market_summary(report_path, payload):
    """Export only public market data; omit internal diagnostics and model bodies."""
    if not report_path or not execution_plan() or not isinstance(payload, dict) or not payload:
        return
    allowed = ("region", "language", "date", "indices", "news", "numeric_validation")
    summary = {key: payload.get(key) for key in allowed if key in payload}
    summary.update(report_run_context())
    summary["schema_version"] = 1
    Path(report_path).with_suffix(".json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8",
    )


def failure_reason(error) -> str:
    """Export categorical failure codes, never provider exception bodies or credentials."""
    text = str(error or "").lower()
    if any(marker in text for marker in ("429", "quota", "ratelimit", "rate limit")):
        return "rate_limited"
    if any(marker in text for marker in ("503", "serviceunavailable", "high demand")):
        return "provider_unavailable"
    if "timeout" in text or "timed out" in text:
        return "timeout"
    return "analysis_failed"


def public_quote(result, session):
    """Use a single provider snapshot for price, previous close and percentage."""
    from src.core.trading_calendar import get_market_for_stock, get_market_now

    context = getattr(result, "diagnostic_context_snapshot", None) or {}
    raw = context.get("realtime_quote_raw") or {}
    keys = ("source", "provider_timestamp", "fetched_at", "currency", "price", "change_amount",
            "open_price", "high", "low", "volume", "amount", "data_quality", "fallback_from",
            "is_stale", "stale_seconds", "quote_date")
    quote = {key: raw.get(key) for key in keys}
    market = get_market_for_stock(result.code)
    if not quote["currency"] and market == "us":
        quote["currency"] = "USD"
    observed = aware_timestamp(quote["provider_timestamp"])
    observed_date = get_market_now(market, current_time=observed).date().isoformat() if observed else None
    day = quote["quote_date"] or observed_date
    if day is not None:
        day = str(day)
    quote.update(date=day, quote_session_date=day, prev_close=raw.get("pre_close"),
                 pct_chg=raw.get("change_pct"), open=raw.get("open_price"),
                 quote_session=raw.get("quote_session") or ("daily" if quote["quote_date"] else "unknown"))
    missing = set(raw.get("missing_fields") or [])
    missing.update(key for key in ("source", "provider_timestamp", "fetched_at", "currency",
                                   "price", "prev_close", "pct_chg", "quote_session_date")
                   if quote.get(key) is None)
    if market == "us" and day and session and day != session:
        quote.update(is_stale=True, freshness="session_mismatch")
    elif observed_date and day != observed_date:
        quote.update(is_stale=True, freshness="conflicting_dates")
    elif observed and (not aware_timestamp(quote["fetched_at"]) or observed > aware_timestamp(quote["fetched_at"])):
        quote.update(is_stale=True, freshness="unconfirmed_timestamp")
    elif market == "us" and day and day == session and quote["quote_session"] == "daily":
        quote["freshness"] = "matching_daily_bar"
        quote["close"] = quote["price"]
    else:
        quote["freshness"] = "unknown" if quote["is_stale"] is None else "stale" if quote["is_stale"] else "within_ttl"
    quote["missing_fields"] = sorted(missing)
    if not raw:
        quote["data_quality"] = "unavailable"
    elif not quote["data_quality"] or (missing and quote["data_quality"] == "ok"):
        quote["data_quality"] = "partial"
    return quote


def write_analysis_summary(report_path, results, requested_codes, failures):
    """Export only public report fields, never raw contexts, errors or account data."""
    from src.market_phase_summary import render_market_phase_summary
    from src.schemas.decision_action import display_operation_advice_for_result
    from src.services.report_validation import validate_price_change

    path = Path(report_path)
    summary = report_run_context()
    requested = list(requested_codes)
    by_code = {result.code: result for result in results if result.success}
    if len(by_code) != len(results) or set(by_code) - set(requested):
        raise ValueError("unexpected_or_duplicate_results")
    analyzed = [code for code in requested if code in by_code]
    failed = [code for code in requested if code not in by_code]
    stocks = []
    for code in requested:
        result = by_code.get(code)
        if result is None:
            stocks.append({"code": code, "status": "failed", "failure_reason": failures.get(code, "no_result"),
                           "score": None})
            continue
        dashboard = result.dashboard or {}
        intelligence = dashboard.get("intelligence") or {}
        phase_decision = dashboard.get("phase_decision") or {}
        quote = public_quote(result, summary["trading_session_date"])
        stocks.append({
            "code": code, "status": "analyzed",
            "analysis_time": (result.diagnostic_context_snapshot or {}).get("analysis_completed_at"),
            "score": result.sentiment_score,
            "signal": display_operation_advice_for_result(result, report_language=result.report_language),
            "technical_signals": {
                "trend": result.trend_prediction, "analysis": result.technical_analysis,
                "moving_averages": result.ma_analysis,
            },
            "quote": quote,
            "market_phase": render_market_phase_summary(getattr(result, "market_phase_summary", None)),
            "risks": {"warning": result.risk_warning, "alerts": intelligence.get("risk_alerts") or []},
            "catalysts": intelligence.get("positive_catalysts") or [],
            "trigger_conditions": phase_decision.get("watch_conditions") or [],
            "price_levels": {key: ((dashboard.get("battle_plan") or {}).get("sniper_points") or {}).get(key)
                             for key in ("ideal_buy", "secondary_buy", "stop_loss", "take_profit")},
            "data_quality": {"status": quote["data_quality"], "missing_fields": quote["missing_fields"],
                             "limitations": phase_decision.get("data_limitations") or []},
            "price_change_validation": validate_price_change(quote),
        })
    summary.update({
        "schema_version": 1, "expected_codes": requested,
        "status": "complete" if requested and not failed else "partial" if analyzed else "failed",
        "requested_codes": requested, "analyzed_codes": analyzed, "failed_codes": failed,
        "counts": {"requested": len(requested), "analyzed": len(analyzed), "failed": len(failed)},
        "stocks": stocks,
        "data_quality": {
            "quote": "unavailable" if not analyzed else "partial" if any(
                item["quote"]["data_quality"] != "ok" or item["quote"]["is_stale"] is not False
                or item["quote"]["fallback_from"] for item in stocks if item["status"] == "analyzed"
            ) else "ok",
            "financial_facts": "unverified",
        },
        "disclosure": "Coverage and arithmetic do not authenticate market prices. Fetch time is not provider time.",
    })
    path.with_suffix(".json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8",
    )
    return summary
