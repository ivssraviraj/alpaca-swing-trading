from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from pydantic import ValidationError

from .config import Settings
from .diagnostics import configure, emit, error_details, traced
from .universe_constants import STOCK_TICKERS


def main(argv=None):
    started = time.monotonic()
    code = 1
    try:
        code = _main(argv)
        return code
    finally:
        emit(
            "run_finished",
            "INFO" if code == 0 else "ERROR",
            exit_code=code,
            elapsed_seconds=round(time.monotonic() - started, 3),
        )


def _main(argv=None):
    parser = argparse.ArgumentParser(description="Paper-only AI-reviewed swing trading")
    parser.add_argument(
        "mode",
        choices=[
            "test",
            "validate-config",
            "observe",
            "paper-dry-run",
            "paper-execute",
            "replay",
            "weekly-report",
            "check-alpaca",
            "check-ai",
            "paper-order-smoke",
        ],
    )
    parser.add_argument("--days", type=int, default=100)
    parser.add_argument("--fixture", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--strategy", choices=["technical", "event", "ai"], default="technical")
    parser.add_argument("--ack", default="")
    parser.add_argument("--price-action-matrix", action="store_true")
    parser.add_argument(
        "--every-bar", action="store_true", help="Matrix sensitivity at five-minute cadence"
    )
    parser.add_argument(
        "--boundaries",
        nargs=4,
        type=date.fromisoformat,
        metavar="NY_DATE",
        help="Start dates of development, validation, holdout, and exclusive end",
    )
    parser.add_argument("--symbols", nargs="+", help="Explicit read-only replay universe")
    parser.add_argument(
        "--compare", action="store_true", help="Compare technical/event/AI and cost sensitivity"
    )
    parser.add_argument(
        "--compare-support-bounce-rs",
        action="store_true",
        help="Replay with and without positive relative strength for support bounces",
    )
    args = parser.parse_args(argv)
    if args.compare_support_bounce_rs and (
        args.mode != "replay"
        or args.strategy != "technical"
        or args.compare
        or args.price_action_matrix
    ):
        parser.error(
            "--compare-support-bounce-rs requires a technical replay without other comparisons"
        )

    if args.mode == "test":
        configure(Settings.model_construct(), args.mode)
        return subprocess.call([sys.executable, "-m", "pytest"])
    if args.boundaries and (
        not args.price_action_matrix or sorted(set(args.boundaries)) != args.boundaries
    ):
        parser.error("--boundaries requires a matrix and four increasing dates")
    if args.price_action_matrix and (args.mode != "replay" or args.compare):
        parser.error("--price-action-matrix is an alternative replay comparison")
    configured = False

    def run_replay(intra, daily, cfg, archive):
        import pandas as pd

        from .research import compare, compare_support_bounce_rs, price_action_matrix, replay

        if args.compare_support_bounce_rs:
            return compare_support_bounce_rs(
                intra, daily, cfg, archive, scheduled=not args.every_bar
            )

        if args.price_action_matrix:
            boundaries = [pd.Timestamp(d, tz="America/New_York") for d in args.boundaries or ()]
            periods = list(
                zip(("development", "validation", "holdout"), boundaries, boundaries[1:])
            )
            return price_action_matrix(
                intra, daily, cfg, archive, periods, scheduled=not args.every_bar
            )
        if args.compare:
            return compare(intra, daily, cfg, archive)
        return replay(intra, daily, cfg, args.strategy, archive)

    try:
        cfg = Settings()
        configure(cfg, args.mode)
        configured = True
        from .scheduling import (
            claim_slot,
            finish_slot,
            publish_receipt,
            scan_window,
            scheduled_request,
        )

        admitted_at = datetime.now(timezone.utc)
        slot, schedule_skip = scheduled_request(args.mode, os.environ, admitted_at)
        if schedule_skip:
            emit("scheduled_run_skipped", "INFO", reason=schedule_skip)
            print(json.dumps({"status": schedule_skip, "scanned": 0}))
            return 0
        if args.mode == "validate-config":
            print(
                json.dumps(
                    {
                        "status": "VALID",
                        "paper_orders_enabled": cfg.paper_orders_enabled,
                        "ai_enabled": cfg.ai_enabled,
                        "feed": cfg.data_feed,
                        "daily_feed": cfg.daily_data_feed,
                        "universe_size": cfg.universe_size,
                    }
                )
            )
            return 0
        if args.mode == "replay" and args.fixture:
            from .research import fixture_frames

            intra, daily = fixture_frames(args.fixture)
            archive = json.loads(args.archive.read_text()) if args.archive else None
            result = run_replay(intra, daily, cfg, archive)
            print(json.dumps(result, default=str))
            return 0
        if args.mode == "check-ai":
            return check_ai(cfg)
        from .ai import AIService
        from .evidence import EvidenceService
        from .execution import Broker
        from .pipeline import Pipeline
        from .providers import MarketData, clients
        from .reporting import Reporter
        from .state import Store
        from .universe import Universe

        scheduled_scan = slot or (
            os.environ.get("GITHUB_EVENT_NAME") == "schedule"
            and args.mode in {"observe", "paper-dry-run", "paper-execute"}
        )
        window = (
            scan_window(slot.scheduled_for if slot else admitted_at) if scheduled_scan else None
        )
        extended = window if window and window[2] is not None else None
        if args.mode == "paper-execute" and not extended:
            cfg.execution_gate(args.mode)
        if args.mode == "paper-order-smoke":
            # Full entry and configured research gates also apply to smoke orders.
            if args.ack != "SUBMIT_TINY_PAPER_ORDER":
                raise ValueError(
                    "Smoke test requires --ack SUBMIT_TINY_PAPER_ORDER plus all execution gates"
                )
            cfg = Settings(max_order_notional=cfg.smoke_test_notional_cap, max_entries_per_scan=1)
            cfg.execution_gate("paper-execute")
            args.mode = "paper-execute"
        trading, market, news = clients(cfg)
        store = Store(
            cfg.state_path,
            cfg.database_url.get_secret_value(),
            debug_traces_enabled=cfg.debug_traces_enabled,
        )
        try:
            with store.writer():
                receipt = None
                if slot:
                    receipt = claim_slot(
                        store, slot, datetime.now(timezone.utc), durable_required=cfg.github_actions
                    )
                    if receipt is None:
                        print(json.dumps({"status": "DUPLICATE_SLOT", "scanned": 0}))
                        return 0
                    publish_receipt(receipt, cfg.reports_dir, os.environ)
                store.trace(
                    "workflow_started",
                    {
                        "mode": args.mode,
                        "feed": cfg.data_feed,
                        "daily_feed": cfg.daily_data_feed,
                        "universe_mode": "verified_stocks",
                        "universe_size": cfg.universe_size,
                        "ai_enabled": cfg.ai_enabled,
                        "paper_orders_enabled": cfg.paper_orders_enabled,
                    },
                )
                data = MarketData(market, cfg, store)
                now = datetime.now(timezone.utc)
                if args.mode == "check-alpaca":
                    account, clock = trading.get_account(), trading.get_clock()
                    frames = data.bars(["SPY"], now - timedelta(days=7), now)
                    if not frames or frames["SPY"].empty:
                        raise ValueError("No market data returned for configured feed")
                    daily = data.bars(["SPY"], now - timedelta(days=7), now, daily=True)
                    if not daily or daily["SPY"].empty:
                        raise ValueError("No market data returned for configured daily feed")
                    emit(
                        "alpaca_connectivity_passed",
                        "INFO",
                        paper=True,
                        account_status=str(account.status),
                        market_open=clock.is_open,
                        bars=len(frames["SPY"]),
                        feed=cfg.data_feed,
                        daily_feed=cfg.daily_data_feed,
                        daily_bars=len(daily["SPY"]),
                    )
                    print(
                        json.dumps(
                            {
                                "status": "PASS",
                                "paper": True,
                                "account_status": str(account.status),
                                "market_open": clock.is_open,
                                "feed_verified": cfg.data_feed,
                                "daily_feed_verified": cfg.daily_data_feed,
                                "daily_bars": len(daily["SPY"]),
                                "bars": len(frames["SPY"]),
                            }
                        )
                    )
                    return 0
                if args.mode == "replay":
                    if not 10 <= args.days <= 2000:
                        raise ValueError("Replay --days must be between 10 and 2000")
                    symbols = args.symbols or list(STOCK_TICKERS)
                    intra = data.bars(symbols, now - timedelta(days=args.days), now)
                    daily = data.bars(
                        symbols + ["SPY", "QQQ", "IWM"],
                        now - timedelta(days=args.days + 130),
                        now,
                        daily=True,
                    )
                    if not intra:
                        raise ValueError("No replay market data")
                    archive = json.loads(args.archive.read_text()) if args.archive else None
                    result = run_replay(intra, daily, cfg, archive)
                    print(json.dumps(result, default=str))
                    return 0
                if slot and datetime.now(timezone.utc) >= slot.deadline:
                    result = {"status": "STALE_SLOT", "scanned": 0}
                    receipt = finish_slot(store, receipt, result, datetime.now(timezone.utc))
                    publish_receipt(receipt, cfg.reports_dir, os.environ)
                    print(json.dumps(result))
                    return 0
                reporter = Reporter(cfg, store)
                broker = Broker(trading, cfg, store, args.mode, reporter.notify)
                if extended:
                    result = broker.monitor_extended(
                        data,
                        EvidenceService(news, cfg, store),
                        extended,
                        lambda: datetime.now(timezone.utc),
                    )
                    reporter.fills()
                    reporter.sheet()
                    level = "WARNING" if result["status"] == "EXTENDED_DATA_DEGRADED" else "INFO"
                    emit("extended_portfolio_check", level, **result)
                else:
                    pipeline = Pipeline(
                        cfg,
                        store,
                        broker,
                        data,
                        Universe(trading, data, cfg, store),
                        EvidenceService(news, cfg, store),
                        AIService(cfg, store),
                        reporter,
                    )
                    result = pipeline.run(args.mode)
                if receipt:
                    receipt = finish_slot(store, receipt, result, datetime.now(timezone.utc))
                    publish_receipt(receipt, cfg.reports_dir, os.environ)
                print(json.dumps(result, default=str))
                if result.get("status") == "EXTENDED_DATA_MISSING":
                    return 2
        finally:
            try:
                store.export(cfg.reports_dir)
            finally:
                store.close()
        return 0
    except ValidationError as exc:
        if not configured:
            # Defaults only: do not read the invalid environment again or log its values.
            configure(Settings.model_construct(), args.mode)
        emit(
            "configuration_or_schema_failure",
            "ERROR",
            fields=[".".join(map(str, e["loc"])) for e in exc.errors(include_input=False)],
        )
        # Do not print Pydantic input values: configuration may contain secrets.
        print(
            json.dumps(
                {
                    "status": "FAIL_CLOSED",
                    "error": "Invalid configuration/schema",
                    "fields": [".".join(map(str, e["loc"])) for e in exc.errors()],
                }
            )
        )
        return 2
    except Exception as exc:
        details = error_details(exc)
        emit("workflow_failed", "ERROR", **details)
        # Provider exceptions can include URLs/headers; print no exception payload.
        print(
            json.dumps(
                {
                    "status": "BLOCKED" if isinstance(exc, ValueError) else "FAIL_CLOSED",
                    "error_type": type(exc).__name__,
                    "reason": details.get(
                        "reason", "Provider/runtime failure; inspect runtime.jsonl"
                    ),
                }
            )
        )
        return 2


@traced("workflow.check_ai")
def check_ai(cfg):
    if not cfg.openai_api_key.get_secret_value():
        emit("ai_connectivity_blocked", "WARNING", reason="Missing OPENAI_API_KEY")
        print(json.dumps({"status": "BLOCKED", "reason": "Missing OPENAI_API_KEY"}))
        return 2
    if cfg.github_actions and not cfg.database_url.get_secret_value():
        raise ValueError("Scheduled AI checks require durable DATABASE_URL")
    from openai import OpenAI

    from .models import Decision
    from .state import Store

    store = Store(
        cfg.state_path,
        cfg.database_url.get_secret_value(),
        debug_traces_enabled=cfg.debug_traces_enabled,
    )
    try:
        with store.writer():
            store.trace("workflow_started", {"mode": "check-ai", "model": cfg.openai_model})
            now = datetime.now(timezone.utc)
            prompt = (
                "Connectivity test only. Synthetic ticker TEST; no verified news. "
                "Return UNCERTAIN with no evidence, missing_information explaining no verified news, confidence zero, "
                "approval_expires_at 2000-01-01T00:00:00Z. This cannot authorize any order."
            )
            reserve = (
                (
                    len(prompt.encode())
                    + len(json.dumps(Decision.model_json_schema()).encode())
                    + 4096
                )
                * cfg.ai_input_usd_per_million
                + 500 * cfg.ai_output_usd_per_million
            ) / 1000000
            if not store.reserve_ai(
                now,
                reserve,
                cfg.ai_daily_budget_usd,
                cfg.ai_max_calls_daily,
                cfg.ai_min_interval_seconds,
            ):
                raise ValueError("AI connectivity budget exhausted or throttled")
            client = OpenAI(
                api_key=cfg.openai_api_key.get_secret_value(),
                base_url="https://api.openai.com/v1",
                timeout=cfg.request_timeout_seconds,
                max_retries=0,
            )
            result = client.responses.parse(
                model=cfg.openai_model,
                text_format=Decision,
                max_output_tokens=500,
                store=False,
                input=prompt,
            )
            if (
                result.status != "completed"
                or result.output_parsed is None
                or result.output_parsed.decision != "UNCERTAIN"
            ):
                raise ValueError("AI connectivity schema/safety check failed")
            usage = result.usage.model_dump() if result.usage else None
            store.audit(
                "ai_connectivity",
                {"model": cfg.openai_model, "usage": usage, "reserved_usd": reserve},
                now,
            )
            print(json.dumps({"status": "PASS", "model": cfg.openai_model, "usage": usage}))
    finally:
        try:
            store.export(cfg.reports_dir)
        finally:
            store.close()
    return 0
