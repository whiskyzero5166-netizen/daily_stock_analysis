"""Offline producer-to-publisher regression for reused market-review artifacts."""
import json
import os
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import main
from scripts.publish_analysis_artifact import publish_reports, report_exit_code
from src.config import Config
from src.core.market_review import MarketReviewRunResult, run_market_review
from src.analyzer import AnalysisResult
from src.services.report_run_context import write_analysis_summary, write_market_summary

UNIVERSE = "MRVL,MVLL,MSFT,NOW,TSM,ANET,AMZN,GOOGL,TMO,REGN,HUBB,CEG,TT,PWR,GEV".split(",")
DAY = "2026-10-28"


def make_result(code):
    result = AnalysisResult(code=code, name="Synthetic", sentiment_score=50, trend_prediction="flat",
                            operation_advice="watch", analysis_summary="fixture")
    result.diagnostic_context_snapshot = {
        "realtime_quote_raw": {"price": 110, "pre_close": 100, "change_pct": 10, "source": "yfinance",
                               "currency": "USD", "quote_date": DAY, "data_quality": "partial",
                               "missing_fields": ["amount"], "fetched_at": "2026-10-29T00:31:00Z"},
        "analysis_completed_at": "2026-10-29T00:33:00Z",
        "private_context": "PRIVATE_SENTINEL",
    }
    return result


def write_fixture(reports, count=15):
    stock = reports / "report_20261028.md"
    market = reports / "market_review_20261028.md"
    if count:
        stock.write_text("# Synthetic stocks", encoding="utf-8")
    market.write_text("# Synthetic review", encoding="utf-8")
    write_market_summary(market, {"date": DAY, "region": "us", "indices": [{"code": "SPX", "quote_date": DAY}]})
    return write_analysis_summary(stock, [make_result(c) for c in UNIVERSE[:count]], UNIVERSE,
                                  {code: "rate_limited" for code in UNIVERSE[count:]})


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        stamp = datetime(2026, 10, 29, 0, 30, tzinfo=timezone.utc)
        return stamp.astimezone(tz) if tz else stamp.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def report_environment(monkeypatch, tmp_path):
    class ReportTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 29, 0, 45, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr("src.services.report_run_context.datetime", ReportTime)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setenv("GITHUB_WORKFLOW_REF", "owner/repo/.github/workflows/00-daily-analysis.yml@refs/heads/main")
    (tmp_path / "us-session.json").write_text(json.dumps({
        "reference_time": "2026-10-29T00:30:00+00:00", "target_session_date": DAY,
        "schedule_basis": "inferred_from_created_at_and_ny_cron",
        "regular_close_at": DAY + "T20:00:00+00:00",
        "scheduled_at": DAY + "T18:30:00-04:00", "latest_completed_session": DAY, "should_run": True,
    }), encoding="utf-8")
    monkeypatch.setenv("GITHUB_RUN_ID", "offline-market-summary")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    monkeypatch.setenv("GITHUB_SHA", "offline-commit")


def validation_env():
    return {
        **{key: os.environ[key] for key in (
            "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_REF_NAME", "GITHUB_SHA", "GITHUB_WORKFLOW_REF",
            "GITHUB_EVENT_NAME", "RUNNER_TEMP",
        )},
        "PREFLIGHT_OUTCOME": "success", "CLAIM_OUTCOME": "success", "ANALYSIS_STEP_OUTCOME": "success",
        "STOCK_LIST_CONFIG": ",".join(UNIVERSE), "MARKET_REVIEW_REGION": "us",
    }


@pytest.mark.parametrize("route", ["during_stocks", "lock_fallback", "fresh_review"])
def test_full_analysis_produces_market_sidecar_before_artifact_validation(tmp_path, route):
    write_fixture(tmp_path)
    (tmp_path / "market_review_20261028.md").unlink()
    (tmp_path / "market_review_20261028.json").unlink()
    report = "## Synthetic US market review\n\nCompleted-session analysis."
    payload = {
        "region": "us", "language": "zh", "date": "2026-10-28",
        "indices": [{"code": "SPX", "quote_date": DAY, "current": 110, "prev_close": 100, "change_pct": 10}],
        "news": [{"title": "Synthetic news", "url": "https://example.org/news"}],
        "sections": [{"key": "overview", "title": "Overview", "markdown": report}],
        "markdown_report": report,
        "numeric_validation": {"equity_mean_pct": 10},
        "private_account": "PRIVATE_SENTINEL",
    }
    config = Config(
        stock_list=list(UNIVERSE), market_review_region="us",
        market_review_enabled=True, daily_market_context_enabled=True,
        trading_day_check_enabled=False, merge_email_notification=False,
        single_stock_notify=False, analysis_delay=0, backtest_enabled=False,
    )
    args = SimpleNamespace(
        workers=1, dry_run=False, no_notify=True, no_market_review=False,
        force_run=False, single_notify=False, no_context_snapshot=False,
        schedule=False, portfolio=None,
    )
    notifier = MagicMock()
    notifier.is_available.return_value = False

    def save_report(content, filename):
        path = tmp_path / filename
        path.write_text(content, encoding="utf-8")
        return str(path)

    notifier.save_report_to_file.side_effect = save_report
    pipeline = MagicMock()
    pipeline.notifier = notifier
    pipeline.db.get_analysis_history.return_value = []
    pipeline._daily_market_context_service = None
    pipeline._last_local_report_path = str(tmp_path / "report_20261028.md")
    results = [make_result(code) for code in UNIVERSE]
    contexts = []

    def build_pipeline(**kwargs):
        pipeline.query_id = kwargs["query_id"]
        return pipeline

    def generate_context():
        context = pipeline._daily_market_context_service.get_context(
            region="us", config=config, notifier=notifier,
            allow_generate=True, persist_market_review_history=False,
            target_date=date(2026, 10, 28), current_query_id=pipeline.query_id,
        )
        assert context is not None
        contexts.append(context)

    def analyze_stocks(**kwargs):
        if route == "during_stocks":
            generate_context()
        return results

    pipeline.run.side_effect = analyze_stocks

    def review_after_stocks(*args, **kwargs):
        if route == "lock_fallback":
            generate_context()
            return None
        return run_market_review(
            notifier, config=config, send_notification=False, persist_history=False,
        )

    review_result = MarketReviewRunResult(report, payload)
    with (
        patch("main.datetime", FrozenDateTime),
        patch("main._resolve_portfolio_stock_codes", return_value=None),
        patch("main._refresh_stock_index_cache_for_analysis"),
        patch("main.record_analysis_run_marker"),
        patch("main._run_auto_backtest"),
        patch("src.core.pipeline.StockAnalysisPipeline", side_effect=build_pipeline),
        patch("main._run_market_review_with_shared_lock", side_effect=review_after_stocks) as fresh,
        patch("src.services.daily_market_context.try_acquire_market_review_lock", return_value=object()),
        patch("src.services.daily_market_context.release_market_review_lock"),
        patch("src.services.daily_market_context.run_market_review", return_value=review_result) as generated,
        patch("src.core.market_review.MarketAnalyzer") as analyzer,
        patch("src.core.market_review.datetime", FrozenDateTime),
        patch("src.feishu_doc.FeishuDocManager") as docs,
    ):
        analyzer.return_value.run_daily_review_with_snapshot.return_value = SimpleNamespace(
            report=report, structured_payload=payload, market_light_snapshot={},
        )
        docs.return_value.is_configured.return_value = False
        assert main.run_full_analysis(
            config, args, stock_codes=list(UNIVERSE), raise_errors=True,
            refresh_watchlist=False,
        )

    assert generated.call_count == (0 if route == "fresh_review" else 1)
    assert fresh.call_count == (0 if route == "during_stocks" else 1)
    assert analyzer.call_count == (1 if route == "fresh_review" else 0)
    notifier.send.assert_not_called()
    for context in contexts:
        assert context.market_review_payload["indices"] == payload["indices"]
        assert "market_review_payload" not in context.to_safe_dict()

    # File date is the UTC generation date, not the completed US session date.
    sidecar = tmp_path / "market_review_20261029.json"
    assert sidecar.is_file()
    public = json.loads(sidecar.read_text(encoding="utf-8"))
    assert public["date"] == "2026-10-28"
    assert public["indices"] == payload["indices"]
    assert public["news"] == payload["news"]
    assert public["numeric_validation"] == payload["numeric_validation"]
    assert public["workflow_run_id"] == "offline-market-summary"
    assert "PRIVATE_SENTINEL" not in sidecar.read_text(encoding="utf-8")
    outcome = publish_reports(tmp_path, validation_env())
    assert outcome["status"] == "complete" and outcome["issues"] == []
    assert outcome["counts"] == {"requested": 15, "analyzed": 15, "failed": 0}
    assert report_exit_code(outcome) == 0
    for name in ("run.json", "summary.json", "report.md", "market_review.md", "market_review.json"):
        assert (tmp_path / "latest" / name).is_file()


@pytest.mark.parametrize("extension", ["md", "json"])
@pytest.mark.parametrize("content", [None, "", " \n\t"])
def test_missing_or_blank_market_artifacts_remain_failures(tmp_path, extension, content):
    write_fixture(tmp_path)
    path = tmp_path / f"market_review_20261028.{extension}"
    if content is None:
        path.unlink()
    else:
        path.write_text(content, encoding="utf-8")
    outcome = publish_reports(tmp_path, validation_env())
    assert outcome["status"] == "failed"
    assert outcome["issues"]
    assert report_exit_code(outcome) == 1


def test_reused_summary_export_failure_does_not_bypass_validation(tmp_path):
    write_fixture(tmp_path)
    (tmp_path / "market_review_20261028.json").unlink()
    notifier = MagicMock()
    notifier.save_report_to_file.return_value = str(tmp_path / "market_review_20261028.md")
    with patch("src.services.report_run_context.write_market_summary", side_effect=OSError("synthetic disk error")):
        main._save_reused_market_review_report(
            notifier, "# Synthetic complete market report", config=SimpleNamespace(report_language="zh"),
            trigger_source="cli", region="us", market_review_payload={"region": "us", "date": "2026-10-28"},
        )
    outcome = publish_reports(tmp_path, validation_env())
    assert outcome["status"] == "failed"
    assert "market_summary_missing" in outcome["issues"]
    assert report_exit_code(outcome) == 1


@pytest.mark.parametrize("count,status", [(15, "complete"), (12, "partial"), (0, "failed")])
def test_coverage_and_report_only_zip_tree(tmp_path, count, status):
    from scripts.publish_analysis_artifact import stage_bundle

    write_fixture(tmp_path, count)
    (tmp_path / "internal.log").write_text("PRIVATE_SENTINEL")
    run = publish_reports(tmp_path, validation_env())
    assert run["status"] == status
    assert run["counts"] == {"requested": 15, "analyzed": count, "failed": 15 - count}
    assert run["failed_codes"] == UNIVERSE[count:]
    assert bool(run["issues"]) == (count < 15)
    assert report_exit_code(run) == int(count == 0)
    bundle = tmp_path / "bundle"
    stage_bundle(tmp_path, bundle, run)
    assert {p.name for p in bundle.iterdir()} == {"reports"}
    latest = bundle / "reports/latest"
    assert {p.name for p in latest.iterdir()} == {"run.json", *run["files"]}
    assert json.loads((latest / "run.json").read_text(encoding="utf-8")) == run
    for alias, source in run["files"].items():
        assert (latest / alias).read_bytes() == (bundle / "reports" / source).read_bytes()
        assert b"PRIVATE_SENTINEL" not in (latest / alias).read_bytes()
    if count:
        item = json.loads((latest / "summary.json").read_text(encoding="utf-8"))["stocks"][0]
        assert item["quote"]["provider_timestamp"] is None
        assert "provider_timestamp" in item["quote"]["missing_fields"]
        assert item["quote"]["fetched_at"] and item["quote"]["quote_session"] == "daily"
        assert item["price_change_validation"]["status"] == "passed"
        assert run["quote_session_dates"] == [DAY]


@pytest.mark.parametrize("error", [
    "extra", "duplicate", "missing", "duplicate_config", "counts", "missing_md", "missing_json",
    "stale_day", "stale_quote", "stale_index", "different_provider_date", "arithmetic",
    "workflow_run_id", "workflow_run_attempt", "head_sha", "reference_time", "generated_at",
    "claim", "step", "no_preflight", "empty_stock_pool", "intraday", "invalid_timestamp", "regular_close_at",
])
def test_publisher_rejects_invalid_outputs(tmp_path, error):
    summary = write_fixture(tmp_path)
    env = validation_env()
    stock = tmp_path / "report_20261028.json"
    if error == "extra":
        summary["requested_codes"].append("EXTRA")
    elif error == "duplicate":
        summary["stocks"][1] = summary["stocks"][0]
    elif error == "missing":
        summary["analyzed_codes"].pop()
    elif error == "duplicate_config":
        env["STOCK_LIST_CONFIG"] += ",MSFT"
    elif error == "counts":
        summary["counts"]["failed"] = 1
    elif error == "missing_md":
        stock.with_suffix(".md").unlink()
    elif error == "missing_json":
        stock.unlink()
    elif error == "stale_day":
        summary["trading_session_date"] = "2026-10-27"
    elif error == "stale_quote":
        summary["stocks"][0]["quote"]["quote_session_date"] = "2026-10-27"
    elif error == "different_provider_date":
        summary["stocks"][0]["quote"]["provider_timestamp"] = "2026-10-27T20:00:00Z"
    elif error in {"intraday", "invalid_timestamp"}:
        summary["stocks"][0]["quote"]["provider_timestamp"] = (
            "2026-10-28T17:00:00Z" if error == "intraday" else "bad"
        )
    elif error == "stale_index":
        write_market_summary(tmp_path / "market_review_20261028.md", {
            "region": "us", "date": DAY, "indices": [{"code": "SPX", "quote_date": "2026-10-27"}],
        })
    elif error == "arithmetic":
        summary["stocks"][0]["quote"]["pct_chg"] = 12
    elif error == "claim":
        env["CLAIM_OUTCOME"] = "failure"
    elif error == "step":
        env["ANALYSIS_STEP_OUTCOME"] = "failure"
    elif error == "no_preflight":
        (tmp_path / "us-session.json").unlink()
    elif error == "empty_stock_pool":
        env["STOCK_LIST_CONFIG"] = " , "
    else:
        summary[error] = "wrong"
    if stock.exists():
        stock.write_text(json.dumps(summary), encoding="utf-8")
    run = publish_reports(tmp_path, env)
    assert run["status"] == "failed" and run["issues"]
    assert report_exit_code(run) == 1


@pytest.mark.parametrize("reason,status", [
    ("us_market_holiday", "skipped"), ("session_already_claimed", "skipped"),
    ("before_regular_close", "failed"), ("session_claim_unavailable", "failed"),
])
def test_no_report_on_skip_or_preflight_failure(tmp_path, reason, status):
    env = validation_env()
    env["ANALYSIS_STEP_OUTCOME"] = "skipped"
    path = tmp_path / "us-session.json"
    plan = json.loads(path.read_text())
    plan.update(should_run=False, skip_reason=reason)
    if reason == "session_claim_unavailable":
        plan["error"] = reason
        env["PREFLIGHT_OUTCOME"] = "failure"
    path.write_text(json.dumps(plan))
    run = publish_reports(tmp_path, env)
    assert run["status"] == status and run["counts"]["requested"] == 0
    assert run["files"] == {} and report_exit_code(run) == int(status == "failed")
    assert run["issues"] if status == "failed" else run["skip_reason"] == reason


@pytest.mark.parametrize("mode", ["stocks-only", "market-only", "full"])
def test_manual_modes(tmp_path, mode, monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    path = tmp_path / "us-session.json"
    plan = json.loads(path.read_text())
    plan.update(target_session_date=None, schedule_basis="manual")
    path.write_text(json.dumps(plan))
    write_fixture(tmp_path)
    env = dict(validation_env(), ANALYSIS_MODE=mode, FORCE_RUN="true", CLAIM_OUTCOME="skipped")
    run = publish_reports(tmp_path, env)
    assert run["status"] == "complete"
    assert ("summary.json" in run["files"]) == (mode != "market-only")
    assert ("market_review.md" in run["files"]) == (mode != "stocks-only")


def test_scheduled_filter_does_not_drop_us_on_saturday():
    config = SimpleNamespace(trading_day_check_enabled=True, market_review_enabled=True, market_review_region="us")
    with patch("src.core.trading_calendar.get_open_markets_today", return_value=set()):
        assert main._compute_trading_day_filter(config, SimpleNamespace(), UNIVERSE) == (UNIVERSE, "us", False)


def test_real_batch_writes_quote_and_failure_without_raw_context(tmp_path):
    from src.core.pipeline import StockAnalysisPipeline

    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.config = SimpleNamespace(per_stock_timeout_seconds=0, report_type="full")
    pipeline.max_workers = 1
    pipeline._prefetch_batch_data = MagicMock()
    pipeline.notifier = MagicMock()
    pipeline.notifier.save_report_to_file.return_value = str(tmp_path / "report_20261028.md")
    failed = make_result("NOW")
    failed.success = False
    failed.error_message = "429 PRIVATE_SENTINEL"
    pipeline.process_single_stock = MagicMock(side_effect=[make_result("MSFT"), failed, None])
    pipeline.run(stock_codes=["MSFT", "NOW", "TT"], send_notification=False)
    raw = (tmp_path / "report_20261028.json").read_text(encoding="utf-8")
    assert "PRIVATE_SENTINEL" not in raw
    summary = json.loads(raw)
    assert summary["status"] == "partial" and summary["stocks"][0]["quote"]["prev_close"] == 100
    assert [s["failure_reason"] for s in summary["stocks"][1:]] == ["rate_limited", "no_result"]


def test_yahoo_daily_bar_reaches_public_export_and_does_not_append_a_premarket_bar():
    import pandas as pd

    from data_provider.yfinance_fetcher import YfinanceFetcher
    from src.core.pipeline import StockAnalysisPipeline
    from src.services.report_run_context import public_quote

    ticker = MagicMock()
    ticker.info = {"currency": "USD", "regularMarketTime": 1720000000}
    ticker.history.return_value = pd.DataFrame({
        "Open": [98, 101], "Close": [100, 110], "High": [101, 112], "Low": [96, 99], "Volume": [7, 8],
    }, index=pd.DatetimeIndex(["2026-10-27", DAY]))
    with patch("yfinance.Ticker", return_value=ticker):
        quote = YfinanceFetcher().get_realtime_quote("MSFT")
    quote.fetched_at = "2026-10-29T00:32:00Z"
    pipe = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipe.analysis_skills = None
    pipe.config = SimpleNamespace()
    result = make_result("MSFT")
    result.diagnostic_context_snapshot = pipe._build_context_snapshot({}, None, quote, None)
    public = public_quote(result, DAY)
    assert public["quote_date"] == DAY and public["provider_timestamp"] is None
    assert public["source"] == "yfinance" and public["prev_close"] == 100 and public["price"] == 110
    history = pd.DataFrame({"date": [date.fromisoformat(DAY)], "close": [110.0]})
    with patch("src.core.pipeline.get_market_now", return_value=datetime.fromisoformat("2026-10-29T05:59:00-04:00")):
        bars = pipe._augment_historical_with_realtime(history, quote, "MSFT", market="us")
        assert list(bars["date"]) == [date.fromisoformat(DAY)]
        quote.quote_date = "2026-10-27"
        assert pipe._augment_historical_with_realtime(history, quote, "MSFT", market="us") is history


def test_market_index_date_reaches_structured_review():
    import pandas as pd

    from data_provider.yfinance_fetcher import YfinanceFetcher
    from src.market_analyzer import MarketAnalyzer

    yf = MagicMock()
    yf.Ticker.return_value.history.return_value = pd.DataFrame({
        "Open": [98, 101], "Close": [100, 110], "High": [101, 112], "Low": [96, 99], "Volume": [7, 8],
    }, index=pd.DatetimeIndex(["2026-10-27", DAY]))
    index = YfinanceFetcher()._fetch_yf_ticker_data(yf, "^GSPC", "S&P", "SPX")
    assert index["quote_date"] == DAY
    with patch("src.market_analyzer.DataFetcherManager") as manager:
        analyzer = MarketAnalyzer(region="us", config=SimpleNamespace(report_language="zh"))
        manager.return_value.get_main_indices.return_value = [
            index, dict(index, code="DJI", quote_date="2026-10-29"),
        ]
        overview = analyzer.get_market_overview()
        assert overview.date == DAY
        payload = analyzer.build_market_review_payload(overview, [], "# Synthetic review")
        assert len(payload["indices"]) == 1 and payload["indices"][0]["quote_date"] == DAY
        manager.return_value.get_main_indices.return_value = [dict(index, quote_date="2026-10-27")]
        assert analyzer.get_market_overview().date == "unknown"
