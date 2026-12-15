from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pandas as pd
import pytest
import requests
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.historical.news import NewsClient
from alpaca.data.models.news import NewsSet
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame

from trading_bot.evidence import EvidenceService
from trading_bot.providers import BoundedSession, MarketData, read_call
from trading_bot.state import Store
from trading_bot.universe import Universe

from .helpers import NOW, cfg, frames


def test_sdk_market_data_paginates_both_symbols(monkeypatch):
    client = StockHistoricalDataClient("fixture", "fixture")
    calls = []
    bar = {
        "t": "2026-11-09T15:00:00Z",
        "o": 10,
        "h": 12,
        "l": 9,
        "c": 11,
        "v": 100,
        "n": 10,
        "vw": 11,
    }

    def page(path, data):
        calls.append(dict(data))
        if data.get("page_token") is None:
            return {"bars": {"AAPL": [bar]}, "next_page_token": "next"}
        return {"bars": {"MSFT": [bar]}, "next_page_token": None}

    monkeypatch.setattr(client, "get", page)
    result = client.get_stock_bars(
        StockBarsRequest(symbol_or_symbols=["AAPL", "MSFT"], timeframe=TimeFrame.Day)
    )
    assert set(result.data) == {"AAPL", "MSFT"} and len(calls) == 2
    assert calls[1]["page_token"] == "next"


def test_extended_check_requires_a_recent_completed_bar():
    client = Mock()
    data = MarketData(client, None, None)
    opened = NOW.replace(minute=0, second=0, microsecond=0)
    closed = opened + timedelta(hours=1)
    assert (
        data.extended_prices({"AAPL"}, opened, closed, "boats", opened + timedelta(minutes=18))
        == {}
    )
    client.get_stock_bars.assert_not_called()

    now = opened + timedelta(minutes=33)
    client.get_stock_bars.return_value = NS(
        data={
            "AAPL": [
                NS(timestamp=opened + timedelta(minutes=15), close=200),
                NS(timestamp=opened + timedelta(minutes=10), close=180),
            ],
            "SPY": [NS(timestamp=opened + timedelta(minutes=10), close=500)],
        }
    )
    assert data.extended_prices({"AAPL"}, opened, closed, "boats", now) == {"AAPL": 180}
    request = client.get_stock_bars.call_args.args[0]
    assert request.feed.value == "boats"
    assert request.symbol_or_symbols == ["AAPL"]


def test_sdk_news_response_contract(tmp_path):
    settings = cfg(tmp_path)
    raw = {
        "news": [
            {
                "id": 1,
                "headline": "Company reports earnings",
                "source": "fixture",
                "url": "https://example.com/test",
                "symbols": ["AAPL"],
                "summary": "Synthetic fixture content",
                "created_at": "2026-11-10T18:00:00Z",
                "updated_at": "2026-11-10T18:00:00Z",
                "author": "fixture",
                "content": "Synthetic",
                "images": [],
            }
        ],
        "next_page_token": None,
    }
    client = Mock(spec=NewsClient)
    client.get_news.return_value = NewsSet(raw)
    store = Store(settings.state_path)
    with store.writer():
        result = EvidenceService(client, settings, store).news("AAPL", NOW)
    assert len(result) == 1 and result[0].source == "fixture"

    settings = cfg(tmp_path, finnhub_api_key="fixture-finnhub")
    service = EvidenceService(client, settings, store)
    item = {
        "id": 2,
        "related": "AAPL",
        "headline": "Apple announces guidance",
        "summary": "<p>Synthetic guidance</p>",
        "source": "second publisher",
        "url": "https://example.com/guidance",
        "datetime": int(NOW.timestamp()) - 60,
    }
    response = Mock()
    response.json.return_value = [
        item,
        dict(item, id=3, headline="Duplicate", related="MSFT"),
        dict(item, id=4, headline="Future", datetime=int(NOW.timestamp()) + 3600),
        dict(item, id=5, headline="Syndicated copy", url=raw["news"][0]["url"]),
    ]
    with store.writer():
        service.http = Mock()
        service.http.get.return_value = response
        result = service.news("AAPL", NOW)
    assert [(article.provider, article.id) for article in result] == [
        ("finnhub", "finnhub-2"),
        ("alpaca", "1"),
    ]


@pytest.mark.parametrize("failure", [requests.Timeout(), requests.ConnectionError()])
def test_transient_read_retry(monkeypatch, failure):
    monkeypatch.setattr("trading_bot.providers.time.sleep", lambda _: None)
    fn = Mock(side_effect=[failure, "ok"])
    assert read_call(fn) == "ok" and fn.call_count == 2


def test_rate_limit_retry_and_permanent_no_retry(monkeypatch):
    monkeypatch.setattr("trading_bot.providers.time.sleep", lambda _: None)
    response = requests.Response()
    response.status_code = 429
    response.headers["Retry-After"] = "1"
    fn = Mock(side_effect=[requests.HTTPError(response=response), "ok"])
    assert read_call(fn) == "ok"
    response.status_code = 403
    fn = Mock(side_effect=requests.HTTPError(response=response))
    with pytest.raises(requests.HTTPError):
        read_call(fn)
    assert fn.call_count == 1


def test_transport_timeout_and_redirects(monkeypatch):
    call = Mock(return_value="ok")
    monkeypatch.setattr(requests.Session, "request", call)
    session = BoundedSession(5, 0)
    session.get("https://example.com")
    assert call.call_args.kwargs["timeout"] == 5
    assert not call.call_args.kwargs["allow_redirects"]


def test_data_failure_explicit_no_frames(tmp_path):
    settings = cfg(tmp_path)
    store = Store(settings.state_path)
    client = Mock()
    client.get_stock_bars.side_effect = ValueError("unavailable")
    with store.writer():
        result = MarketData(client, settings, store).bars(["AAPL"], NOW - timedelta(days=5), NOW)
        assert not result
        assert store.events("data_failure")
        assert store.events("coverage")[-1]["payload"]["missing"] == ["AAPL"]


def test_universe_daily_reuse_liquidity_and_snapshot(tmp_path):
    settings = cfg(tmp_path, universe_size=100)
    store = Store(settings.state_path)
    broker = Mock()
    broker.get_all_assets.return_value = [
        NS(
            symbol=s,
            name=s,
            status="active",
            asset_class="us_equity",
            tradable=True,
            exchange="NASDAQ",
        )
        for s in ["AAPL", "LOW", "SPY", "ZZZZ"]
    ]
    _, frame = frames()
    low = frame.copy()
    low.volume = 1
    data = Mock()
    data.daily.return_value = {"AAPL": frame, "LOW": low, "SPY": frame, "ZZZZ": frame}
    service = Universe(broker, data, settings, store)
    with store.writer():
        selected = service.build(NOW)
        assert [s["symbol"] for s in selected] == ["AAPL"]
        data.daily.assert_called_once_with(["AAPL", "LOW"], NOW)
        assert service.build(NOW) == selected
        assert broker.get_all_assets.call_count == 1
        assert (settings.reports_dir / "universe.json").exists()


def test_completed_daily_sip_and_intraday_iex_requests(tmp_path):
    settings = cfg(tmp_path, data_feed="iex", daily_data_feed="sip")
    store = Store(settings.state_path)
    client = Mock()
    now = NOW.replace(hour=5, minute=5, second=0)  # 00:05 ET
    index = pd.MultiIndex.from_tuples(
        [("AAPL", pd.Timestamp("2026-11-09T05:00:00Z"))],
        names=["symbol", "timestamp"],
    )
    client.get_stock_bars.return_value = NS(
        df=pd.DataFrame(
            {"open": [10], "high": [12], "low": [9], "close": [11], "volume": [100]},
            index=index,
        )
    )
    data = MarketData(client, settings, store)
    with store.writer():
        assert len(data.daily(["AAPL"], now)["AAPL"]) == 1
        assert len(data.daily(["AAPL"], now)["AAPL"]) == 1
        client.get_stock_bars.assert_called_once()
        daily_request = client.get_stock_bars.call_args.args[0]
        assert daily_request.feed.value == "sip"
        assert str(daily_request.timeframe) == "1Day"
        assert daily_request.end == (now - timedelta(minutes=16)).replace(tzinfo=None)
        assert store.get_bars("daily:iex", "2026-11-10", ["AAPL"]) == {}

        data.bars(["AAPL"], now - timedelta(days=7), now)
        intraday_request = client.get_stock_bars.call_args.args[0]
        assert intraday_request.feed.value == "iex"
        assert intraday_request.end == now.replace(tzinfo=None)


def test_intraday_reuses_history_with_rolling_cutoff_and_revisions(tmp_path):
    from trading_bot.providers import encode_frame

    settings = cfg(tmp_path, data_feed="iex")
    store = Store(settings.state_path)
    data = MarketData(Mock(), settings, store)
    base = pd.DataFrame(
        {"close": [1.0, 2.0, 3.0]},
        index=pd.to_datetime([NOW - timedelta(days=7), NOW - timedelta(days=1), NOW], utc=True),
    )

    def refresh(minutes, values):
        return pd.DataFrame(
            {"close": values},
            index=pd.to_datetime([NOW + timedelta(minutes=m) for m in minutes], utc=True),
        )

    data.bars = Mock(
        side_effect=[{"ABC": refresh([0, 5], [4.0, 5.0])}, {"ABC": refresh([5, 10], [6.0, 7.0])}]
    )
    with store.writer():
        store.put_bars("intraday:iex", "2026-11-10", {"ABC": encode_frame(base)})
        first = data.intraday(["ABC"], NOW + timedelta(minutes=5))["ABC"]
        assert first.close.tolist() == [2.0, 4.0, 5.0]
        writes = []
        store.db.set_trace_callback(writes.append)
        second = data.intraday(["ABC"], NOW + timedelta(minutes=10))["ABC"]
        assert second.close.tolist() == [2.0, 4.0, 6.0, 7.0]
        changes = [sql for sql in writes if sql.startswith("INSERT INTO bar_cache")]
        assert len(changes) == 1 and "intraday:iex:today" in changes[0]
        assert data.bars.call_args.args[1] == NOW - timedelta(minutes=5)
    store.close()
