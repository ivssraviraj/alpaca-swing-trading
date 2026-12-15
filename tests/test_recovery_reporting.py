import base64
import json
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
import requests
from pydantic import SecretStr

from trading_bot.execution import Broker
from trading_bot.reporting import (
    CANDIDATE_HEADER,
    CANDIDATE_PLAN_HEADER,
    CANDIDATE_TAB,
    SHEET_HEADER,
    SHEET_TITLE,
    Reporter,
)

from .helpers import NOW, candidate, environment


@pytest.mark.parametrize("encode", [False, True])
def test_sheet_book_accepts_service_account_json(monkeypatch, encode):
    credentials = {"type": "service_account", "private_key": "synthetic"}
    raw = json.dumps(credentials, indent=2)
    secret = base64.b64encode(raw.encode()).decode() if encode else f"\n{raw}\n"
    settings = NS(google_sheet_id="test-sheet", google_sa_json_base64=SecretStr(secret))
    factory = Mock()
    monkeypatch.setattr("gspread.service_account_from_dict", factory)

    book = Reporter(settings, None, http=Mock())._sheet_book()

    factory.assert_called_once_with(credentials)
    factory.return_value.open_by_key.assert_called_once_with("test-sheet")
    assert book is factory.return_value.open_by_key.return_value


def filled_env(tmp_path):
    e = environment(tmp_path)
    with e.store.writer():
        e.pipeline.run("paper-execute")
    return e


def test_extended_empty_portfolio_does_not_request_market_data(tmp_path):
    e = environment(tmp_path)
    market, evidence = Mock(), Mock()
    with e.store.writer():
        result = e.broker.monitor_extended(market, evidence, (NOW, NOW, "sip"), lambda: NOW)
    assert result["positions"] == 0
    assert not market.mock_calls
    assert not evidence.mock_calls


def test_extended_stale_quote_without_bars_degrades_but_provider_failure_still_fails(tmp_path):
    e = filled_env(tmp_path)
    market, evidence = Mock(), Mock()
    market.extended_prices.return_value = {}
    evidence.calendar.return_value = ([], True)
    window = (NOW - timedelta(hours=1), NOW + timedelta(hours=1), "boats")
    market.quote.return_value = NS(at=NOW - timedelta(minutes=2), bid=90, ask=91)
    with e.store.writer():
        result = e.broker.monitor_extended(market, evidence, window, lambda: NOW)
        assert result["status"] == "EXTENDED_DATA_DEGRADED"
        market.quote.side_effect = requests.ConnectionError()
        result = e.broker.monitor_extended(market, evidence, window, lambda: NOW)
        assert result["status"] == "EXTENDED_DATA_MISSING"
    assert len(e.trading.submissions) == 1
    assert not e.trading.cancellations


@pytest.mark.parametrize(("bar_feed", "quote_feed"), [("sip", "sip"), ("boats", "overnight")])
def test_extended_stop_exit_sells_only_owned_position(tmp_path, bar_feed, quote_feed):
    e = filled_env(tmp_path)
    position = e.trading.current_positions[0]
    e.trading.get_clock = Mock(return_value=NS(is_open=False))
    now = NOW.replace(hour=22)
    market = Mock()
    market.extended_prices.return_value = {position.symbol: 90}
    market.daily.return_value = {}
    evidence = Mock()
    evidence.calendar.return_value = ([], True)
    window = (now.replace(hour=21), now.replace(hour=23), bar_feed)
    with e.store.writer():
        e.broker.reconcile(now)
        position_candidate = e.broker.candidates[position.symbol]
        bid = position_candidate.stop - 0.10
        market.quote.return_value = NS(at=now - timedelta(minutes=2), bid=bid, ask=bid + 0.01)
        e.broker.monitor_extended(market, evidence, window, lambda: now)
        assert not e.trading.cancellations
        assert len(e.trading.submissions) == 1
        market.quote.return_value.at = now
        result = e.broker.monitor_extended(market, evidence, window, lambda: now)
    assert result["exit_signals"] == 1
    market.extended_prices.assert_called_with({position.symbol}, *window, now)
    market.quote.assert_called_with(position.symbol, feed=quote_feed)
    order = e.trading.submissions[-1]
    assert order.symbol == position.symbol and order.extended_hours
    assert order.side.value == "sell" and order.type.value == "limit"
    assert order.qty == float(position.qty)
    assert e.trading.cancellations


def test_missing_protection_recovery_with_kill_switch_and_ai_off(tmp_path):
    e = filled_env(tmp_path)
    e.trading.roots[0].legs[0].status = "canceled"
    settings = e.cfg.model_copy(update={"kill_switch": True, "ai_enabled": False})
    broker = Broker(e.trading, settings, e.store, "paper-execute", e.reporter.notify)
    with e.store.writer():
        snapshot = broker.manage(NOW)
    assert snapshot.safe
    assert len(e.trading.submissions) == 2
    assert e.trading.submissions[-1].order_class.value == "oco"


def test_time_exit_cancel_then_close_owned_quantity(tmp_path):
    e = filled_env(tmp_path)
    e.trading.roots[0].filled_at = NOW - timedelta(days=30)
    with e.store.writer():
        e.broker.manage(NOW)
    assert e.trading.cancellations
    assert e.trading.submissions[-1].side.value == "sell"
    assert e.trading.submissions[-1].qty == e.trading.submissions[0].qty
    assert not e.trading.current_positions


def test_cancel_pending_never_submits_exit(tmp_path, monkeypatch):
    monkeypatch.setattr("trading_bot.execution.sleep", lambda seconds: None)
    e = filled_env(tmp_path)
    e.trading.roots[0].filled_at = NOW - timedelta(days=30)
    e.trading.pending_cancel = True
    with e.store.writer():
        e.broker.manage(NOW)
    assert len(e.trading.submissions) == 1


def test_bracket_fills_during_cancel_no_double_sell(tmp_path):
    e = filled_env(tmp_path)
    e.trading.roots[0].filled_at = NOW - timedelta(days=30)

    def cancel(identifier):
        e.trading.exit("win")

    e.trading.cancel_order_by_id = cancel
    with e.store.writer():
        e.broker.manage(NOW)
    assert len(e.trading.submissions) == 1
    assert len(e.store.events("fill")) == 2


def test_manual_addition_to_owned_symbol_not_modified(tmp_path):
    e = filled_env(tmp_path)
    e.trading.current_positions[0].qty = str(float(e.trading.current_positions[0].qty) + 1)
    e.trading.roots[0].filled_at = NOW - timedelta(days=30)
    with e.store.writer():
        assert not e.broker.manage(NOW).safe
    assert len(e.trading.submissions) == 1 and not e.trading.cancellations


def test_notifications_only_fills_weekly_safety_and_dedup(tmp_path):
    e = filled_env(tmp_path)
    http = Mock()
    http.post.return_value = NS(raise_for_status=lambda: None)
    settings = e.cfg.model_copy(
        update={"alert_webhook_url": __import__("pydantic").SecretStr("https://example.com/hook")}
    )
    reporter = Reporter(settings, e.store, http)
    with e.store.writer():
        assert not reporter.notify("submission", "no", "bad")
        reporter.fills()
        reporter.fills()
        assert http.post.call_count == 1
        assert "PAPER TRADE BUY" in str(http.post.call_args)


def test_sheet_schema_failure_no_writes_and_sync_dedup(tmp_path):
    e = filled_env(tmp_path)
    reporter = Reporter(e.cfg.model_copy(update={"sheets_enabled": True}), e.store)
    book, tab = Mock(), Mock()
    book.worksheet.return_value = tab
    tab.row_values.return_value = ["old schema"]
    with e.store.writer():
        assert reporter.sheet(book) == "FAILED"
        tab.append_rows.assert_not_called()
        tab.row_values.return_value = SHEET_HEADER
        tab.col_values.return_value = ["event_key"]
        assert reporter.sheet(book) == "SUCCESS"
        row = tab.append_rows.call_args.args[0][0]
        assert row[1] == "ALPACA_PAPER"
        tab.col_values.return_value = ["event_key", row[0]]
        assert reporter.sheet(book) == "SUCCESS"
        assert tab.append_rows.call_count == 1
    assert all(c.args == (SHEET_TITLE,) for c in book.worksheet.call_args_list)


def test_failed_notification_not_marked_sent(tmp_path):
    e = filled_env(tmp_path)
    settings = e.cfg.model_copy(
        update={"alert_webhook_url": __import__("pydantic").SecretStr("https://example.com/hook")}
    )
    http = Mock()
    http.post.side_effect = requests.Timeout()
    reporter = Reporter(settings, e.store, http)
    with e.store.writer():
        assert not reporter.notify("safety", "test", "id")
        assert not e.store.get("notified:id")
        assert e.store.events("notification_failure")


def test_daily_candidates_upsert_by_session_and_symbol(tmp_path):
    e = environment(tmp_path)
    signal = candidate(e.cfg)
    book, tab = Mock(), Mock()
    book.worksheet.return_value = tab
    tab.col_count = len(CANDIDATE_HEADER)
    tab.get_all_values.return_value = [CANDIDATE_HEADER]
    report_at = NOW + timedelta(minutes=16)
    with e.store.writer():
        for at in (NOW, NOW + timedelta(minutes=15), NOW - timedelta(days=1)):
            e.store.audit("signal", signal.model_dump(mode="json"), at)
        e.store.audit(
            "candidate_rejected",
            {
                "signal_id": signal.signal_id,
                "reason": "Spread too wide",
            },
            NOW,
        )
        e.store.audit(
            "candidate_setup_matched",
            {
                "symbol": "MSFT",
                "setups": ["breakout"],
                "reasons": ["net_reward_risk_below_minimum"],
            },
            NOW,
        )
        result = e.reporter.sync_scan_candidates(report_at, book=book)
        assert result == {"status": "SUCCESS", "session_date": "2026-11-10", "symbols": 2}
        row = [
            "2026-11-10:AAPL",
            "2026-11-10",
            "AAPL",
            signal.setup,
            1,
            0,
            "Spread too wide",
            signal.entry_low,
            signal.entry_high,
            signal.stop,
            signal.target,
            signal.signal_at.isoformat(),
        ]
        tab.update.assert_called_once_with(
            range_name="H1:L1", values=[CANDIDATE_PLAN_HEADER], value_input_option="RAW"
        )
        match = [
            "2026-11-10:MSFT",
            "2026-11-10",
            "MSFT",
            "breakout",
            0,
            0,
            "net_reward_risk_below_minimum",
            *([""] * len(CANDIDATE_PLAN_HEADER)),
        ]
        tab.append_rows.assert_called_once_with([row, match], value_input_option="RAW")
        tab.get_all_values.return_value = [
            CANDIDATE_HEADER + CANDIDATE_PLAN_HEADER,
            list(map(str, row)),
            list(map(str, match)),
        ]
        e.reporter.sync_scan_candidates(report_at, book=book)
        tab.batch_update.assert_not_called()
        e.store.audit("risk_approved", {"signal_id": signal.signal_id}, NOW)
        e.reporter.sync_scan_candidates(report_at, book=book)
        row[5] = 1
        tab.batch_update.assert_called_once_with(
            [{"range": "A2:L2", "values": [row]}], value_input_option="RAW"
        )
        assert tab.append_rows.call_count == 1
    assert all(call.args == (CANDIDATE_TAB,) for call in book.worksheet.call_args_list)


def test_pending_protection_is_not_canceled_and_canceled_recovery_can_retry(tmp_path):
    e = filled_env(tmp_path)
    entry = e.trading.roots[0]
    entry.legs[0].status = "pending_new"
    with e.store.writer():
        snapshot = e.broker.manage(NOW)
        assert not snapshot.safe
        assert not e.trading.cancellations
        assert len(e.trading.submissions) == 1

        for leg in entry.legs:
            leg.status = "canceled"
        assert e.broker.manage(NOW).safe
        recovery = e.trading.roots[-1]
        recovery.status = recovery.legs[0].status = "canceled"
        assert e.broker.manage(NOW).safe

    assert len(e.trading.submissions) == 3
    assert e.trading.submissions[-1].client_order_id != recovery.client_order_id
    assert e.trading.submissions[-1].qty == float(entry.filled_qty)


def test_held_oco_stop_requires_matching_active_parent_and_full_coverage(tmp_path):
    e = filled_env(tmp_path)
    entry = e.trading.roots[0]
    for leg in entry.legs:
        leg.status = "canceled"
    with e.store.writer():
        assert e.broker.manage(NOW).safe
        target = e.trading.roots[-1]
        target.order_class = "oco"
        target.status = "accepted"
        stop = target.legs[0]
        stop.status = "held"
        assert e.broker.reconcile(NOW).safe

        expected_qty = stop.qty
        stop.qty = str(float(expected_qty) - 1)
        assert not e.broker.reconcile(NOW).safe
        stop.qty = expected_qty
        target.status = "canceled"
        assert not e.broker.reconcile(NOW).safe


def test_filled_bracket_held_stop_preserves_original_protection(tmp_path):
    e = filled_env(tmp_path)
    entry = e.trading.roots[0]
    entry.order_class = "bracket"
    stop, target = entry.legs
    stop.status = "held"

    with e.store.writer():
        assert e.broker.manage(NOW).safe
        assert not e.trading.cancellations
        assert len(e.trading.submissions) == 1

        target_price = target.limit_price
        target.limit_price = float(target_price) + 1
        assert not e.broker.reconcile(NOW).safe
        target.limit_price = target_price
        target.status = "canceled"
        assert not e.broker.reconcile(NOW).safe


@pytest.mark.parametrize("breached", [False, True])
def test_lone_stop_async_cancel_recovers_in_same_run(tmp_path, monkeypatch, breached):
    e = filled_env(tmp_path)
    for leg in e.trading.roots[0].legs:
        leg.status = "canceled"
    with e.store.writer():
        assert e.broker.manage(NOW).safe
    target = e.trading.roots[-1]
    target.order_class = "oco"
    stop = target.legs[0]
    target.status = "canceled"
    if breached:
        e.trading.current_positions[0].current_price = str(float(stop.stop_price) - 0.1)
    e.trading.pending_cancel = True

    def settle(seconds):
        if stop.status == "pending_cancel":
            assert len(e.trading.submissions) == 2
            stop.status = target.status = "canceled"

    monkeypatch.setattr("trading_bot.execution.sleep", settle)
    with e.store.writer():
        assert e.broker.manage(NOW).safe
    assert e.trading.cancellations == [stop.id]
    assert len(e.trading.submissions) == 3
    replacement = e.trading.submissions[-1]
    assert replacement.qty == float(stop.qty)
    if breached:
        assert replacement.type.value == "market"
    else:
        assert replacement.order_class.value == "oco"
        assert replacement.stop_loss.stop_price == float(stop.stop_price)
        assert replacement.take_profit.limit_price == float(target.limit_price)


def test_lone_stop_fills_before_repair(tmp_path, monkeypatch):
    e = filled_env(tmp_path)
    e.trading.roots[0].legs[1].status = "canceled"
    monkeypatch.setattr("trading_bot.execution.sleep", lambda seconds: e.trading.exit("loss"))
    with e.store.writer():
        assert e.broker.manage(NOW).safe
    assert not e.trading.cancellations
    assert len(e.trading.submissions) == 1
    assert len(e.store.events("fill")) == 2


def test_target_returns_during_stop_wait_without_cancel(tmp_path, monkeypatch):
    e = filled_env(tmp_path)
    target = e.trading.roots[0].legs[1]
    target.status = "canceled"
    monkeypatch.setattr(
        "trading_bot.execution.sleep", lambda seconds: setattr(target, "status", "new")
    )
    with e.store.writer():
        assert e.broker.manage(NOW).safe
    assert not e.trading.cancellations
    assert len(e.trading.submissions) == 1
