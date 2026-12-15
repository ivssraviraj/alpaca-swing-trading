from __future__ import annotations

import base64
import json
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .calendar import NY
from .diagnostics import emit, error_details, traced
from .models import Candidate
from .providers import BoundedSession

SHEET_TITLE = "Alpaca Paper Fills"
SHEET_HEADER = [
    "event_key",
    "portfolio",
    "symbol",
    "side",
    "quantity",
    "fill_price",
    "fill_time_utc",
    "order_id",
    "setup",
    "realized_pnl",
    "ai_reason",
    "stop",
    "target",
]
CANDIDATE_TAB = "Alpaca Daily Candidates"
CANDIDATE_HEADER = [
    "session_symbol_key",
    "session_date_et",
    "symbol",
    "setups",
    "unique_signals",
    "risk_approved_signals",
    "rejection_reasons",
]
CANDIDATE_PLAN_HEADER = [
    "planned_entry_low",
    "planned_entry_high",
    "planned_stop",
    "planned_target",
    "plan_signal_at_utc",
]


class Reporter:
    def __init__(self, settings, store, http=None):
        self.cfg, self.store = settings, store
        self.http = http or BoundedSession(
            settings.request_timeout_seconds, settings.request_interval_seconds
        )

    def _sheet_book(self):
        import gspread

        secret = self.cfg.google_sa_json_base64.get_secret_value().strip()
        if not self.cfg.google_sheet_id or not secret:
            raise ValueError("Missing Sheets configuration")
        try:
            payload = secret if secret.startswith("{") else base64.b64decode(secret, validate=True)
            credentials = json.loads(payload)
        except ValueError:
            raise ValueError("Sheets credentials must be raw JSON or base64-encoded JSON") from None
        if not isinstance(credentials, dict):
            raise ValueError("Sheets credentials must be a JSON object")
        return gspread.service_account_from_dict(credentials).open_by_key(self.cfg.google_sheet_id)

    @traced("reporting.notify")
    def notify(self, kind, message, key):
        if kind not in {"fill", "weekly", "safety"}:
            return False
        if self.store.get("notified:" + key):
            emit("notification_deduplicated", kind=kind, event_key=key)
            return True
        url = self.cfg.alert_webhook_url.get_secret_value()
        if not url:
            emit("notification_skipped", kind=kind, reason="destination_not_configured")
            return False
        if not url.startswith("https://"):
            raise ValueError("Notification webhook requires HTTPS")
        field = "text" if self.cfg.alert_webhook_kind == "slack" else "content"
        try:
            response = self.http.post(url, json={field: message[:1900]})
            response.raise_for_status()
            self.store.put("notified:" + key, True)
            emit("notification_sent", "INFO", kind=kind, event_key=key)
            return True
        except Exception as exc:
            self.store.audit("notification_failure", {"kind": kind, **error_details(exc)})
            return False

    @traced("reporting.fills")
    def fills(self):
        if not self.cfg.alert_webhook_url.get_secret_value():
            emit("notification_skipped", kind="fill", reason="destination_not_configured")
            return
        for event in self.store.events("fill"):
            f = event["payload"]
            local_time = (
                datetime.fromisoformat(f["fill_time"])
                .astimezone(ZoneInfo("America/New_York"))
                .strftime("%Y-%m-%d %H:%M:%S %Z")
            )
            message = (
                f"PAPER TRADE {f['side'].upper()} {f['symbol']} | {f['quantity']:g} shares "
                f"@ ${f['fill_price']:.4f} | {local_time} | {f['setup']} | "
                f"stop={f['stop']} target={f['target']} | realized P&L={f['realized_pnl']} | "
                f"AI: {f['ai_reason']} | broker={f['order_id']} | event={event['id']}"
            )
            self.notify("fill", message, event["id"])

    @traced("reporting.sheet")
    def sheet(self, book=None):
        if not self.cfg.sheets_enabled:
            emit("sheets_skipped", reason="disabled")
            return "DISABLED"
        try:
            import gspread

            if book is None:
                book = self._sheet_book()
            # Only the dedicated broker-fill tab is inspected or modified.
            try:
                tab = book.worksheet(SHEET_TITLE)
            except gspread.WorksheetNotFound:
                tab = book.add_worksheet(title=SHEET_TITLE, rows=1000, cols=len(SHEET_HEADER))
                tab.append_row(SHEET_HEADER, value_input_option="RAW")
            if tab.row_values(1) != SHEET_HEADER:
                raise ValueError("Dedicated Alpaca ledger schema mismatch; no writes")
            existing = set(tab.col_values(1))
            rows = []
            for event in self.store.events("fill"):
                if event["id"] in existing:
                    continue
                f = event["payload"]
                rows.append(
                    [
                        event["id"],
                        "ALPACA_PAPER",
                        f["symbol"],
                        f["side"],
                        f["quantity"],
                        f["fill_price"],
                        f["fill_time"],
                        f["order_id"],
                        f["setup"],
                        f["realized_pnl"],
                        f["ai_reason"],
                        f["stop"],
                        f["target"],
                    ]
                )
            if rows:
                tab.append_rows(rows, value_input_option="RAW")
            self.store.audit("sheets_sync", {"rows": len(rows), "status": "SUCCESS"})
            return "SUCCESS"
        except Exception as exc:
            self.store.audit("sheets_failure", error_details(exc))
            return "FAILED"

    @traced("reporting.scan_candidates")
    def sync_scan_candidates(self, now, book=None):
        self.store.require_lock()
        if book is None and (
            not self.cfg.google_sheet_id or not self.cfg.google_sa_json_base64.get_secret_value()
        ):
            emit("candidate_sheet_skipped", reason="destination_not_configured")
            return {"status": "UNCONFIGURED"}
        try:
            return self._report_scan_candidates(now, book)
        except Exception as exc:
            self.store.audit("candidate_sheet_failure", error_details(exc), now)
            return {"status": "FAILED"}

    def _report_scan_candidates(self, now, book):
        local = ZoneInfo(NY)
        day = now.astimezone(local).date()
        start = datetime.combine(day, time.min, local)
        window = {
            "start": start.astimezone(timezone.utc).isoformat(),
            "end": (start + timedelta(days=1)).astimezone(timezone.utc).isoformat(),
        }
        candidates = defaultdict(dict)
        for event in self.store.events("signal", **window):
            candidate = Candidate.model_validate(event["payload"])
            candidates[candidate.symbol][candidate.signal_id] = candidate

        pattern_setups, plan_rejections = defaultdict(set), defaultdict(set)
        for event in self.store.events("candidate_setup_matched", **window):
            payload = event["payload"]
            pattern_setups[payload["symbol"]].update(payload["setups"])
            plan_rejections[payload["symbol"]].update(payload["reasons"])
        approvals = {
            e["payload"]["signal_id"] for e in self.store.events("risk_approved", **window)
        }
        rejections = defaultdict(set)
        for event in self.store.events("candidate_rejected", **window):
            payload = event["payload"]
            rejections[payload["signal_id"]].add(payload["reason"])
        rows = []
        for symbol in sorted(candidates.keys() | pattern_setups.keys()):
            signals = candidates[symbol]
            setups = {c.setup for c in signals.values()} | pattern_setups[symbol]
            plan = max(
                signals.values(), key=lambda c: (c.signal_at, c.score, c.signal_id), default=None
            )
            reasons = plan_rejections[symbol] | {
                reason for key in signals for reason in rejections[key]
            }
            rows.append(
                [
                    f"{day}:{symbol}",
                    day.isoformat(),
                    symbol,
                    ", ".join(sorted(setups)),
                    len(signals),
                    len(signals.keys() & approvals),
                    " | ".join(sorted(reasons)),
                    *(
                        [
                            plan.entry_low,
                            plan.entry_high,
                            plan.stop,
                            plan.target,
                            plan.signal_at.astimezone(timezone.utc).isoformat(),
                        ]
                        if plan
                        else [""] * len(CANDIDATE_PLAN_HEADER)
                    ),
                ]
            )
        if rows:
            self._sync_candidates(book if book is not None else self._sheet_book(), rows)
        result = {"status": "SUCCESS", "session_date": day.isoformat(), "symbols": len(rows)}
        self.store.audit("daily_candidates_sync", result, now)
        return result

    def _sync_candidates(self, book, rows):
        import gspread

        try:
            tab = book.worksheet(CANDIDATE_TAB)
        except gspread.WorksheetNotFound:
            tab = book.add_worksheet(
                title=CANDIDATE_TAB, rows=1000, cols=len(CANDIDATE_HEADER + CANDIDATE_PLAN_HEADER)
            )
        values = tab.get_all_values()
        header = CANDIDATE_HEADER + CANDIDATE_PLAN_HEADER
        if not values or values[0] == CANDIDATE_HEADER:
            if tab.col_count < len(header):
                tab.add_cols(len(header) - tab.col_count)
            if not values:
                tab.append_row(header, value_input_option="RAW")
            else:
                tab.update(
                    range_name="H1:L1", values=[CANDIDATE_PLAN_HEADER], value_input_option="RAW"
                )
        elif values[0] != header:
            raise ValueError("Daily candidates sheet schema mismatch")

        existing = {}
        for index, cells in enumerate(values[1:], start=2):
            if cells and cells[0]:
                if cells[0] in existing:
                    raise ValueError("Duplicate daily candidate keys in sheet")
                existing[cells[0]] = (index, cells)
        updates, additions = [], []
        for row in rows:
            if row[0] not in existing:
                additions.append(row)
                continue
            index, cells = existing[row[0]]
            if list(map(str, row)) != (cells + [""] * len(row))[: len(row)]:
                updates.append({"range": f"A{index}:L{index}", "values": [row]})
        if updates:
            tab.batch_update(updates, value_input_option="RAW")
        if additions:
            tab.append_rows(additions, value_input_option="RAW")

    @traced("reporting.weekly")
    def weekly(self, now):
        start = (now - timedelta(days=7)).isoformat()
        counts = dict(
            self.store.execute(
                "SELECT kind, count(*) FROM audit WHERE at>=? GROUP BY kind", (start,)
            ).fetchall()
        )
        fill_events = self.store.events("fill")
        recent = [e for e in fill_events if e["at"] >= start]
        for kind in counts:
            if kind in {"ai_decision", "forward_markout"} or "failure" in kind:
                recent.extend(self.store.events(kind, start=start))
        recent.sort(key=lambda e: (e["at"], e["id"]))
        fills = [e["payload"] for e in recent if e["kind"] == "fill"]
        sells = [f for f in fills if f["side"] == "sell"]
        snapshots = [e["payload"] for e in self.store.events("portfolio")]
        decisions = [e["payload"] for e in recent if e["kind"] == "ai_decision"]
        markouts = [e["payload"] for e in recent if e["kind"] == "forward_markout"]
        peak, drawdown = 0.0, 0.0
        for p in snapshots:
            marked = p.get("strategy_marked_equity") or p["equity"]
            peak = max(peak, marked)
            drawdown = max(drawdown, (peak - marked) / peak if peak else 0)
        cycles, closed = {}, []
        all_fills = sorted(
            [e["payload"] for e in fill_events],
            key=lambda f: (f["fill_time"], f["side"] != "buy"),
        )
        for f in all_fills:
            cycle = cycles.setdefault(f["symbol"], {"qty": 0.0, "pnl": 0.0, "setup": f["setup"]})
            cycle["qty"] += f["quantity"] * (1 if f["side"] == "buy" else -1)
            cycle["pnl"] += f.get("realized_pnl") or 0
            if f["side"] == "sell" and abs(cycle["qty"]) < 1e-6:
                if datetime.fromisoformat(f["fill_time"]) >= now - timedelta(days=7):
                    closed.append(
                        {"symbol": f["symbol"], "setup": cycle["setup"], "pnl": cycle["pnl"]}
                    )
                del cycles[f["symbol"]]
        by_setup = {}
        for f in sells:
            by_setup[f["setup"]] = by_setup.get(f["setup"], 0) + (f["realized_pnl"] or 0)
        report = {
            "period_end": now.isoformat(),
            "portfolio": "ALPACA_PAPER_ONLY",
            "latest_portfolio": snapshots[-1] if snapshots else None,
            "realized_pnl_week": sum(f["realized_pnl"] or 0 for f in sells),
            "new_positions": sorted({f["symbol"] for f in fills if f["side"] == "buy"}),
            "sell_fills": len(sells),
            "closed_positions": closed,
            "closed_trade_win_rate": sum(c["pnl"] > 0 for c in closed) / len(closed)
            if closed
            else None,
            "performance_by_setup": by_setup,
            "winning_sell_fill_fraction": sum((f["realized_pnl"] or 0) > 0 for f in sells)
            / len(sells)
            if sells
            else None,
            "drawdown_snapshot_estimate": drawdown,
            "ai_decisions": dict(Counter(d["decision"]["decision"] for d in decisions)),
            "estimated_api_cost": sum(d.get("estimated_usd") or 0 for d in decisions),
            "funnel": counts,
            "incidents": [e for e in recent if "failure" in e["kind"]],
            "missed_opportunities": {
                "forward_price_markouts": markouts,
                "positive_markout_count": sum(m["gross_price_return"] > 0 for m in markouts),
                "caveat": "Rejected-candidate 5/15-session price changes, not realizable trades or foregone P&L; empty means not yet observed",
            },
            "next_improvements": [
                "Collect forward point-in-time evidence",
                "Validate execution recovery against paper service",
            ],
            "caveat": "Fill-based metrics; partial fills are not independent closed trades. Snapshot drawdown can miss intraday losses.",
        }
        self.cfg.reports_dir.mkdir(parents=True, exist_ok=True)
        (self.cfg.reports_dir / "weekly_report.json").write_text(json.dumps(report, indent=2))
        local = now.astimezone(ZoneInfo("America/New_York"))
        if local.weekday() == 5:
            self.notify(
                "weekly",
                "PAPER WEEKLY REPORT " + json.dumps(report, default=str),
                "weekly:" + local.date().isoformat(),
            )
        return report
