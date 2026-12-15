import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from trading_bot.evidence import EvidenceService
from trading_bot.research import fixture_frames, replay
from trading_bot.state import Store

from .helpers import NOW, cfg


def test_bar_cache_reads_only_requested_symbols_and_expires_old_sessions(tmp_path):
    store = Store(tmp_path / "state.db")
    frame = {"index": [NOW.isoformat()], "data": {"close": [42.0]}}
    with store.writer():
        store.put_bars("daily:iex", "2026-12-02", {"AAPL": frame, "MSFT": frame})
        assert store.get_bars("daily:iex", "2026-12-02", ["AAPL", "OTHER"]) == {"AAPL": frame}
        assert store.get_bars("daily:sip", "2026-12-02", ["AAPL"]) == {}
        store.put_bars("daily:iex", "2026-12-03", {"AAPL": frame})
        assert store.get_bars("daily:iex", "2026-12-02", ["AAPL", "MSFT"]) == {}
    store.close()


def test_export_includes_only_committed_events_from_this_store(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path)
    with store.writer():
        store.audit("calendar_snapshot", {"past": True}, NOW, key="past")
    store.close()

    store = Store(path)
    with store.writer():
        store.audit("calendar_snapshot", {"duplicate": True}, NOW, key="past")
        store.execute("BEGIN")
        store.audit("fill", {}, NOW, key="rolled-back")
        store.execute("ROLLBACK")
        store.audit("calendar_snapshot", {"late": True}, NOW - timedelta(days=1), key="late")
    store.export(tmp_path)
    rows = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert [row["id"] for row in rows] == ["late"]
    assert json.loads((tmp_path / "forward_archive.json").read_text())["calendar_snapshots"] == [
        {"late": True}
    ]
    assert {row["id"] for row in store.events()} == {"past", "late"}
    store.close()


@pytest.mark.parametrize("rows", [[], [{"symbol": "AAPL", "date": "2026-11-24"}]])
def test_cached_calendar_export_preserves_original_coverage_for_replay(tmp_path, rows):
    settings = cfg(tmp_path, finnhub_api_key="fixture", debug_traces_enabled=False)
    fetched_at = NOW - timedelta(minutes=15)
    http = Mock()
    http.get.return_value.json.return_value = {"earningsCalendar": rows}
    store = Store(settings.state_path, debug_traces_enabled=False)
    service = EvidenceService(NS(), settings, store)
    service.http = http
    with store.writer():
        original_events, available = service.calendar(fetched_at)
        assert available
        store.audit("unrelated_history", {}, fetched_at)
    store.export(tmp_path / "first-run")
    original_archive = json.loads((tmp_path / "first-run/forward_archive.json").read_text())
    store.close()

    # A separate invocation must carry the cache's provenance into its own export.
    store = Store(settings.state_path, debug_traces_enabled=False)
    service = EvidenceService(NS(), settings, store)
    service.http = http
    with store.writer():
        cached_events, available = service.calendar(NOW)
        assert available and cached_events == original_events
    store.export(settings.reports_dir)
    archive = json.loads((settings.reports_dir / "forward_archive.json").read_text())
    audit = [
        json.loads(line) for line in (settings.reports_dir / "audit.jsonl").read_text().splitlines()
    ]
    store.close()

    assert http.get.call_count == 1
    assert archive["calendar_snapshots"] == original_archive["calendar_snapshots"]
    assert archive["calendar_snapshots"] == [
        {
            "known_at": fetched_at.isoformat(),
            "valid_until": (fetched_at + timedelta(hours=1)).isoformat(),
            "source": "Finnhub earnings calendar",
        }
    ]
    assert [row["kind"] for row in audit] == ["calendar_snapshot"]
    assert audit[0]["at"] == NOW.isoformat()
    intra, daily = fixture_frames(Path(__file__).parent / "fixtures/market.json")
    result = replay(intra, daily, settings, archive=archive)
    assert result["entries"] == 2
    assert result["funnel"].get("Upcoming earnings calendar unavailable", 0) == 0


def test_legacy_calendar_cache_is_refetched_without_inventing_provenance(tmp_path):
    settings = cfg(tmp_path, finnhub_api_key="fixture")
    store = Store(settings.state_path)
    service = EvidenceService(NS(), settings, store)
    service.http = Mock()
    service.http.get.return_value.json.return_value = {"earningsCalendar": []}
    with store.writer():
        # Pre-upgrade caches contain only events, with no snapshot for an empty list.
        store.put("earnings-calendar:2026-11-10T14", [])
        events, available = service.calendar(NOW)
    store.export(settings.reports_dir)
    store.close()
    assert available and events == []
    service.http.get.assert_called_once()
    archive = json.loads((settings.reports_dir / "forward_archive.json").read_text())
    assert archive["calendar_snapshots"][0]["known_at"] == NOW.isoformat()


def test_compact_reconciliation_and_full_submission_are_distinct(tmp_path):
    store = Store(tmp_path / "state.db")
    payload = {
        "candidate": {"symbol": "ABC"},
        "monitor_until": "later",
        "ai_reason": "ok",
        "events": [{"body": "x" * 10000}],
        "news": [],
        "approval": {"id": "1"},
    }
    with store.writer():
        assert store.intent("abc", "ABC", payload)
        assert store.intents(compact=True)[0]["payload"] == {
            "candidate": {"symbol": "ABC"},
            "monitor_until": "later",
            "ai_reason": "ok",
        }
        assert store.submission_intent("abc")["payload"] == payload
        assert store.submission_intent("missing") is None
        store.mark_intent("abc", "filled")
        assert store.intents(compact=True)[0]["state"] == "filled"
    store.close()


def test_bulk_checkpoint_reads_are_bounded_and_preserve_missing_keys(tmp_path):
    store = Store(tmp_path / "state.db")
    with store.writer():
        store.put("0", {"qty": 1})
        store.put("500", True)
        queries = []
        store.db.set_trace_callback(queries.append)
        assert store.get_many([]) == {}
        assert store.get_many([str(i) for i in range(501)] + ["0"]) == {
            "0": {"qty": 1},
            "500": True,
        }
        assert len(queries) == 2
    store.close()


def test_steady_reconcile_reads_intents_and_ledger_once_and_skips_unchanged_updates(tmp_path):
    from .helpers import environment

    e = environment(tmp_path)
    with e.store.writer():
        e.pipeline.run("paper-execute")
        statements = []
        e.store.db.set_trace_callback(statements.append)
        assert e.broker.reconcile(NOW).safe
        assert sum("FROM intents" in q for q in statements) == 1
        assert sum("FROM audit WHERE kind='fill'" in q for q in statements) == 1
        assert not any(q.startswith("UPDATE intents") for q in statements)
        e.trading.exit("win")
        assert e.broker.reconcile(NOW + timedelta(minutes=5)).safe
        assert len(e.store.events("fill")) == 2
    e.store.close()
