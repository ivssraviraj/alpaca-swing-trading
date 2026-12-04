import json
from datetime import timedelta

from trading_bot.state import Store

from .helpers import NOW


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
