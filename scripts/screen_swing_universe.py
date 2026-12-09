"""Read-only Alpaca daily screen. Run with python3 -m scripts.screen_swing_universe."""

import argparse
import csv
import json
import math
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
PAPER = "https://paper-api.alpaca.markets"
DATA = "https://data.alpaca.markets"
EXCHANGES = {"NASDAQ", "NYSE", "AMEX", "ARCA", "NYSEARCA", "BATS", "TXSE"}
ENV_KEYS = {"APCA_API_KEY_ID", "APCA_API_SECRET_KEY", "DAILY_DATA_FEED"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Alpaca:
    def __init__(self, env):
        if not all(env.get(k) for k in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY")):
            raise ValueError("Alpaca credentials are missing from the environment and .env")
        self.headers = {
            "APCA-API-KEY-ID": env["APCA_API_KEY_ID"],
            "APCA-API-SECRET-KEY": env["APCA_API_SECRET_KEY"],
        }
        self.opener = build_opener(NoRedirect())

    def get(self, origin, path, **params):
        request = Request(f"{origin}{path}?{urlencode(params)}", headers=self.headers)
        for attempt in range(3):
            try:
                with self.opener.open(request, timeout=20) as response:
                    return json.load(response)
            except HTTPError as exc:
                if exc.code not in {429, 500, 502, 503, 504} or attempt == 2:
                    raise RuntimeError(f"Alpaca {path} returned HTTP {exc.code}") from None
            except (URLError, TimeoutError):
                if attempt == 2:
                    raise RuntimeError(f"Could not connect to Alpaca {origin}{path}") from None
            time.sleep(2**attempt)

    def bars(self, symbols, start, end, feed):
        results = {}
        params = dict(
            symbols=",".join(symbols),
            timeframe="1Day",
            start=start,
            end=end,
            feed=feed,
            adjustment="raw",
            limit=10000,
        )
        tokens = set()
        while True:
            page = self.get(DATA, "/v2/stocks/bars", **params)
            for symbol, rows in (page["bars"] or {}).items():
                results.setdefault(symbol, []).extend(rows)
            token = page.get("next_page_token")
            if not token:
                return results
            if token in tokens:
                raise RuntimeError("Alpaca returned a repeated bars page token")
            tokens.add(token)
            params["page_token"] = token


def load_env():
    env = {}
    path = Path(".env")
    if path.is_file():
        for line in path.read_text().splitlines():
            key, _, value = line.strip().removeprefix("export ").partition("=")
            if key.strip() in ENV_KEYS:
                env[key.strip()] = value.split(" #", 1)[0].strip().strip("\"'")
    env.update({key: os.environ[key] for key in ENV_KEYS if key in os.environ})
    return env


def load_reference(path, session):
    rows = {}
    with path.open(newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        required = {"symbol", "security_type", "domicile", "market_cap_usd", "as_of"}
        if not required.issubset(reader.fieldnames or ()):
            raise ValueError("Reference requires columns: " + ", ".join(sorted(required)))
        for row in reader:
            symbol = row["symbol"].strip().upper()
            if not symbol or symbol in rows:
                raise ValueError(f"Blank or duplicate reference symbol: {symbol!r}")
            age = (session - datetime.strptime(row["as_of"], "%Y-%m-%d").date()).days
            rows[symbol] = row if 0 <= age <= 7 else None
    return rows


def screen(api, feed, reference_path, now):
    start = now.date() - timedelta(days=130)
    calendar = api.get(PAPER, "/v2/calendar", start=start, end=now.date())
    sessions = sorted(
        row["date"]
        for row in calendar
        if datetime.fromisoformat(f"{row['date']}T{row['close']}").replace(tzinfo=NY)
        + timedelta(minutes=15)
        <= now
    )
    if len(sessions) < 60:
        raise RuntimeError("Alpaca calendar returned fewer than 60 completed sessions")
    last = datetime.fromisoformat(sessions[-1]).date()
    reference = load_reference(reference_path, last) if reference_path else {}
    assets = api.get(PAPER, "/v2/assets", status="active", asset_class="us_equity")
    counts = Counter(alpaca_assets=len(assets))
    eligible = {}
    for asset in assets:
        symbol = asset["symbol"]
        if (
            asset["status"] != "active"
            or not asset["tradable"]
            or asset["exchange"] not in EXCHANGES
            or not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", symbol)
        ):
            counts["broker_or_exchange_excluded"] += 1
            continue
        info = reference.get(symbol)
        if reference_path and (
            not info
            or not all(info[key].strip() for key in ("security_type", "domicile", "market_cap_usd"))
        ):
            counts["missing_stale_or_incomplete_reference"] += 1
            continue
        cap = None
        if info:
            if info["security_type"].strip().upper() not in {"CS", "COMMON_STOCK"} or (
                info["domicile"].strip().upper() != "US"
            ):
                counts["security_type_or_domicile_excluded"] += 1
                continue
            cap = float(info["market_cap_usd"])
            if not math.isfinite(cap) or cap <= 0:
                raise ValueError(f"Invalid market cap for {symbol}")
            if cap < 1_000_000_000:
                counts["market_cap_below_1b"] += 1
                continue
        eligible[symbol] = (asset, cap)

    results = []
    symbols = sorted(eligible)
    counts["symbols_requested_for_bars"] = len(symbols)
    batch_size = 100
    end = datetime.combine(last + timedelta(days=1), datetime.min.time(), NY)
    end -= timedelta(seconds=1)
    if feed == "sip":
        end = min(end, now - timedelta(minutes=16))
    for offset in range(0, len(symbols), batch_size):
        batch = symbols[offset : offset + batch_size]
        bars = api.bars(
            batch,
            datetime.fromisoformat(sessions[-60]).replace(tzinfo=NY).isoformat(),
            end.isoformat(),
            feed,
        )
        for symbol in batch:
            by_date = {
                datetime.fromisoformat(row["t"].replace("Z", "+00:00"))
                .astimezone(NY)
                .date()
                .isoformat(): row
                for row in bars.get(symbol, [])
            }
            if any(
                day not in by_date
                or not math.isfinite(by_date[day]["c"])
                or not math.isfinite(by_date[day]["v"])
                or by_date[day]["c"] <= 0
                or by_date[day]["v"] < 0
                for day in sessions[-60:]
            ):
                counts["missing_required_daily_bars"] += 1
                continue
            latest = by_date[sessions[-1]]["c"]
            liquidity = median(by_date[day]["c"] * by_date[day]["v"] for day in sessions[-20:])
            if latest < 5:
                counts["price_below_5"] += 1
                continue
            if liquidity < 10_000_000:
                counts["median_dollar_volume_below_10m"] += 1
                continue
            asset, cap = eligible[symbol]
            status = "confirmed" if cap is not None else "reference_unverified"
            counts[status] += 1
            results.append(
                {
                    "symbol": symbol,
                    "alpaca_asset_id": asset["id"],
                    "exchange": asset["exchange"],
                    "market_cap_usd": cap,
                    "close": latest,
                    "median_20d_dollar_volume": liquidity,
                    "status": status,
                }
            )
        print(
            f"Screened {min(offset + batch_size, len(symbols))}/{len(symbols)} symbols",
            file=sys.stderr,
        )
    return {
        "session": last.isoformat(),
        "feed": feed,
        "counts": dict(counts),
        "candidates": results,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, help="Security type, domicile and market cap CSV")
    parser.add_argument("--feed", choices=("iex", "sip"))
    parser.add_argument("--output", type=Path, default=Path("reports/swing_universe.json"))
    args = parser.parse_args()
    try:
        env = load_env()
        feed = args.feed or env.get("DAILY_DATA_FEED") or "sip"
        if feed not in {"iex", "sip"}:
            raise ValueError("DAILY_DATA_FEED must be iex or sip")
        report = screen(Alpaca(env), feed, args.reference, datetime.now(NY))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report["counts"], indent=2))
        print(f"Report: {args.output}")
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"Screen failed: {exc}\n")


if __name__ == "__main__":
    main()
