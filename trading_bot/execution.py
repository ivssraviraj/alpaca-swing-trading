"""Paper-only broker adapter. Broker reads are authoritative; no submission retries."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from math import isfinite
from time import monotonic, sleep
from zoneinfo import ZoneInfo

from alpaca.trading.enums import OrderClass, OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import (
    GetOrdersRequest,
    LimitOrderRequest,
    MarketOrderRequest,
    StopLossRequest,
    TakeProfitRequest,
)

from .calendar import NY
from .config import PAPER_URL
from .diagnostics import emit, error_details, traced
from .models import Approval, Candidate, Event, News, Portfolio, fingerprint
from .providers import read_call
from .risk import plan_order
from .universe import text

TERMINAL = {"filled", "canceled", "expired", "rejected", "replaced"}
ENTRY_FILL_SECONDS = 10
ENTRY_POLL_SECONDS = 1
PROTECTIVE = {"new", "accepted", "partially_filled"}
PROTECTION_ACTIVATION_GRACE = timedelta(seconds=60)
MAX_PROTECTION_ATTEMPTS = 3
EXIT_SETTLEMENT_POLLS = 5


def active(order):
    return text(order.status) not in TERMINAL


def flatten(orders):
    found = {}

    def visit(order):
        found[str(order.id)] = order
        for leg in getattr(order, "legs", None) or []:
            visit(leg)

    for order in orders:
        visit(order)
    return list(found.values())


class Broker:
    def __init__(self, client, settings, store, mode, notify):
        self.client, self.cfg, self.store, self.mode, self.notify = (
            client,
            settings,
            store,
            mode,
            notify,
        )
        if str(getattr(client, "_base_url", "")) != PAPER_URL:
            raise ValueError("Wrong trading endpoint: PAPER required")

    @traced("broker.mutation_gate")
    def mutation_gate(self):
        emit(
            "mutation_gate",
            mode=self.mode,
            paper_orders_enabled=self.cfg.paper_orders_enabled,
            kill_switch=self.cfg.kill_switch,
            writer_locked=self.store.locked,
        )
        self.cfg.execution_gate(self.mode)
        self.store.require_lock()
        if str(self.client._base_url) != PAPER_URL:
            raise ValueError("Wrong trading endpoint")

    def by_client_id(self, identifier):
        try:
            return read_call(self.client.get_order_by_client_id, identifier)
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                return None
            raise

    @traced("broker.cancel_order")
    def cancel_order(self, identifier):
        emit("paper_order_cancellation", "INFO", order_id=str(identifier))
        return self.client.cancel_order_by_id(identifier)

    @traced("broker.order_history")
    def orders(self, intents=None):
        from alpaca.common.enums import Sort

        recent, until = [], None
        for _ in range(50):
            page = read_call(
                self.client.get_orders,
                filter=GetOrdersRequest(
                    status=QueryOrderStatus.ALL,
                    limit=500,
                    nested=True,
                    until=until,
                    direction=Sort.DESC,
                ),
            )
            recent.extend(page)
            emit("order_history_page", page_number=_ + 1, returned=len(page), until=until)
            if len(page) < 500:
                break
            oldest = min(o.submitted_at for o in page)
            if until is not None and oldest >= until:
                raise ValueError("Order pagination cannot advance across timestamp ties")
            until = oldest
        else:
            raise ValueError("Order history exceeds bounded recovery window")
        opened = read_call(
            self.client.get_orders,
            filter=GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500, nested=True),
        )
        if len(opened) >= 500:
            raise ValueError("Open order page saturated; refuse ambiguous exposure")
        known = []
        if intents is None:
            intents = self.store.intents(compact=True)
        for intent in intents:
            if intent["state"] not in TERMINAL:
                order = self.by_client_id(intent["id"])
                if order is not None:
                    known.append(order)
        return flatten([*recent, *opened, *known])

    @traced("broker.reconcile")
    def reconcile(self, now):
        self.store.require_lock()
        account = read_call(self.client.get_account)
        positions = read_call(self.client.get_all_positions)
        intents = self.store.intents(compact=True)
        orders = self.orders(intents)
        by_client = {str(o.client_order_id): o for o in orders}
        ownership, candidates, owned_ids = {}, {}, set()
        reasons = []
        for intent in intents:
            order = by_client.get(intent["id"])
            if order is None:
                if intent["state"] not in TERMINAL:
                    reasons.append("Unresolved submission " + intent["id"])
                continue
            if intent["state"] != text(order.status):
                self.store.mark_intent(intent["id"], text(order.status))
            group = flatten([order])
            owned_ids.update(str(o.id) for o in group)
            payload = intent["payload"]
            c = Candidate.model_validate(payload["candidate"])
            previous_candidate = candidates.get(intent["symbol"])
            if previous_candidate is None or previous_candidate.signal_at <= c.signal_at:
                candidates[intent["symbol"]] = c
            for o in group:
                ownership[str(o.id)] = (c, payload)
        # Cumulative fill deltas are processed BUY before SELL to preserve cost basis.
        owned = [o for o in orders if str(o.id) in owned_ids]
        checkpoints = self.store.get_many(
            "fill:" + str(o.id) for o in owned if float(o.filled_qty or 0) > 0
        )
        for order in sorted(owned, key=lambda o: (text(o.side) != "buy", str(o.id))):
            c, payload = ownership[str(order.id)]
            self.record_fill(order, c, payload, now, checkpoints)
        owned_quantity = {}
        for o in owned:
            owned_quantity[o.symbol] = owned_quantity.get(o.symbol, 0) + (
                1 if text(o.side) == "buy" else -1
            ) * float(o.filled_qty or 0)
        # Include old closed orders from durable fill checkpoints, not truncated history.
        ledger_qty = {}
        fills = self.store.events("fill")
        for e in fills:
            f = e["payload"]
            ledger_qty[f["symbol"]] = (
                ledger_qty.get(f["symbol"], 0) + (1 if f["side"] == "buy" else -1) * f["quantity"]
            )
        exposure, risk, sectors, quantities = 0.0, 0.0, {}, {}
        self.positions, self.last_orders, self.candidates = positions, orders, candidates
        self.owned_ids, self.ledger_qty = owned_ids, ledger_qty
        for pos in positions:
            qty = float(pos.qty)
            c = candidates.get(pos.symbol)
            if text(pos.side) != "long" or not c or abs(ledger_qty.get(pos.symbol, 0) - qty) > 1e-6:
                reasons.append("Unowned or mixed/manual position " + pos.symbol)
                continue
            quantities[pos.symbol] = qty
            exposure += qty * max(float(pos.current_price), float(pos.avg_entry_price))
            sectors[c.sector] = sectors.get(c.sector, 0) + 1
            # A linked stop can be held until triggered under either an OCO
            # target or a fully filled buy bracket. Verify its active sibling.
            exit_groups = [
                (target, target.legs or [])
                for target in owned
                if target.symbol == pos.symbol and text(getattr(target, "order_class", "")) == "oco"
            ]
            for entry in owned:
                if (
                    entry.symbol == pos.symbol
                    and str(entry.client_order_id) == c.signal_id
                    and text(getattr(entry, "order_class", "")) == "bracket"
                    and text(entry.side) == "buy"
                    and text(entry.status) == "filled"
                ):
                    legs = entry.legs or []
                    exit_groups.extend((target, legs) for target in legs)
            held_stops = {
                str(leg.id)
                for target, legs in exit_groups
                if str(target.id) in owned_ids
                and target.symbol == pos.symbol
                and text(target.side) == "sell"
                and text(target.type) == "limit"
                and text(target.status) in PROTECTIVE
                and target.limit_price is not None
                and float(target.limit_price) == c.target
                for leg in legs
                if str(leg.id) in owned_ids
                and leg.symbol == pos.symbol
                and text(leg.side) == "sell"
                and text(leg.type) in {"stop", "stop_limit"}
                and leg.stop_price is not None
                and float(leg.stop_price) == c.stop
                and abs(
                    (float(leg.qty) - float(leg.filled_qty or 0))
                    - (float(target.qty) - float(target.filled_qty or 0))
                )
                <= 1e-6
            }
            stops = [
                o
                for o in owned
                if o.symbol == pos.symbol
                and text(o.side) == "sell"
                and text(o.type) in {"stop", "stop_limit"}
                and (
                    text(o.status) in PROTECTIVE
                    or (text(o.status) == "held" and str(o.id) in held_stops)
                )
            ]
            covered = sum(max(0.0, float(o.qty) - float(o.filled_qty or 0)) for o in stops)
            targets = [
                o
                for o in owned
                if o.symbol == pos.symbol
                and text(o.side) == "sell"
                and text(o.type) == "limit"
                and text(o.status) in PROTECTIVE
            ]
            target_covered = sum(max(0.0, float(o.qty) - float(o.filled_qty or 0)) for o in targets)
            if abs(covered - qty) > 1e-6 or abs(target_covered - qty) > 1e-6:
                reasons.append("Missing/mismatched protective exit " + pos.symbol)
                emit(
                    "protective_exit_coverage",
                    "WARNING",
                    symbol=pos.symbol,
                    position_qty=qty,
                    stop_qty=covered,
                    target_qty=target_covered,
                    exits=[
                        {
                            "id": str(order.id),
                            "type": text(order.type),
                            "status": text(order.status),
                            "quantity": order.qty,
                            "stop": order.stop_price,
                            "limit": order.limit_price,
                        }
                        for order in owned
                        if order.symbol == pos.symbol
                        and text(order.side) == "sell"
                        and active(order)
                    ],
                )
            stop = min((float(o.stop_price) for o in stops), default=c.stop)
            risk += qty * (
                max(0.0, float(pos.current_price) - stop) + float(pos.current_price) * 0.005
            )
        actual_symbols = {p.symbol for p in positions}
        for symbol, qty in ledger_qty.items():
            if qty > 1e-6 and symbol not in actual_symbols:
                reasons.append("Broker/ledger position mismatch " + symbol)
        pending = []
        for o in orders:
            if not active(o):
                continue
            if str(o.id) not in owned_ids:
                reasons.append("Unowned open order " + o.symbol)
            if text(o.side) == "buy":
                pending.append(o.symbol)
                unfilled = max(0.0, float(o.qty) - float(o.filled_qty or 0))
                if not o.limit_price:
                    reasons.append("Unbounded pending BUY " + o.symbol)
                else:
                    price = float(o.limit_price)
                    exposure += unfilled * price
                    c = candidates.get(o.symbol)
                    risk += unfilled * (price - c.stop + price * 0.005) if c else unfilled * price
        if text(account.status) != "active" or account.trading_blocked or account.account_blocked:
            reasons.append("Account blocked/inactive")
        realized = sum(e["payload"].get("realized_pnl", 0) or 0 for e in fills)
        unrealized = sum(float(p.unrealized_pl) for p in positions if p.symbol in quantities)
        equity = min(
            float(account.equity),
            self.cfg.strategy_capital_usd,
            self.cfg.strategy_capital_usd + realized + unrealized,
        )
        snapshot = Portfolio(
            equity=equity,
            broker_equity=float(account.equity),
            strategy_marked_equity=self.cfg.strategy_capital_usd + realized + unrealized,
            realized_pnl=realized,
            unrealized_pnl=unrealized,
            cash=float(account.cash),
            buying_power=float(account.buying_power),
            exposure=exposure,
            stop_risk=risk,
            positions=quantities,
            pending_symbols=sorted(set(pending)),
            sector_counts=sectors,
            safe=not reasons,
            reasons=sorted(set(reasons)),
        )
        self.store.audit("portfolio", snapshot.model_dump(mode="json"), now)
        return snapshot

    @traced("broker.record_fill")
    def record_fill(self, order, candidate, payload, now, checkpoints):
        qty, avg = float(order.filled_qty or 0), float(order.filled_avg_price or 0)
        if qty <= 0:
            return
        if avg <= 0:
            raise ValueError("Confirmed fill has invalid price")
        previous = checkpoints.get("fill:" + str(order.id), {"qty": 0.0, "notional": 0.0})
        if qty < previous["qty"]:
            raise ValueError("Broker fill quantity regressed")
        if qty == previous["qty"]:
            return
        delta = qty - previous["qty"]
        price = (qty * avg - previous["notional"]) / delta
        side = text(order.side)
        basis_key = "basis:" + candidate.symbol
        basis = self.store.get(basis_key, {"qty": 0.0, "cost": 0.0})
        pnl = None
        if side == "buy":
            basis["qty"] += delta
            basis["cost"] += delta * price
        else:
            if basis["qty"] + 1e-6 < delta:
                raise ValueError("Exit fill exceeds owned cost basis")
            unit_cost = basis["cost"] / basis["qty"]
            pnl = delta * (price - unit_cost)
            basis["qty"] -= delta
            basis["cost"] -= delta * unit_cost
        fill_time = getattr(order, "filled_at", None) or getattr(order, "updated_at", None)
        if fill_time is None:
            raise ValueError("Fill timestamp unavailable")
        event = dict(
            label="ALPACA PAPER FILL",
            symbol=order.symbol,
            side=side,
            quantity=delta,
            fill_price=price,
            fill_time=fill_time.isoformat(),
            captured_at=now.isoformat(),
            order_id=str(order.id),
            setup=candidate.setup,
            stop=candidate.stop,
            target=candidate.target,
            realized_pnl=pnl,
            ai_reason=payload.get("ai_reason", "protective exit"),
        )
        # Transaction makes fill checkpoint, cost basis and audit atomic across crashes.
        self.store.execute("BEGIN")
        try:
            self.store.audit("fill", event, now, key=f"fill:{order.id}:{qty}")
            self.store.put("fill:" + str(order.id), {"qty": qty, "notional": qty * avg})
            self.store.put(basis_key, basis)
            self.store.execute("COMMIT")
        except Exception:
            self.store.execute("ROLLBACK")
            raise

    @traced("broker.execute")
    def execute(
        self,
        candidate,
        approval,
        news,
        market,
        now,
        events,
        calendar_ok,
        correlations,
        *,
        clock=None,
        recheck_setup=None,
    ):
        emit(
            "execution_requested",
            "INFO",
            symbol=candidate.symbol,
            signal_id=candidate.signal_id,
            setup=candidate.setup,
        )
        self.mutation_gate()
        if self.cfg.data_feed == "iex" and self.cfg.iex_execution_ack != "I_ACCEPT_IEX_LIMITATIONS":
            raise ValueError("IEX execution limitations must be explicitly acknowledged")
        current = self.reconcile(now)
        broker_clock = read_call(self.client.get_clock)
        quote = market.quote(candidate.symbol)
        now = clock() if clock is not None else now
        emit(
            "broker_clock",
            open=broker_clock.is_open,
            timestamp=broker_clock.timestamp,
            next_close=broker_clock.next_close,
            as_of=now,
        )
        if (
            not broker_clock.is_open
            or abs((broker_clock.timestamp - now).total_seconds()) > 90
            or (broker_clock.next_close - now).total_seconds()
            < self.cfg.entry_close_buffer_minutes * 60
        ):
            raise ValueError("Broker clock closed/stale")
        if not calendar_ok:
            raise ValueError("Upcoming earnings calendar unavailable")
        plan = plan_order(
            candidate,
            approval,
            news,
            quote,
            current,
            self.cfg,
            now,
            events,
            calendar_ok,
            correlations,
        )
        payload = {
            "candidate": candidate.model_dump(mode="json"),
            "kind": "entry",
            "monitor_until": (now + timedelta(seconds=ENTRY_FILL_SECONDS)).isoformat(),
            "ai_reason": approval.decision.reasoning_summary if approval else "",
            "quantity": plan.quantity,
            "approval": approval.model_dump(mode="json") if approval else None,
            "news": [n.model_dump(mode="json") for n in news],
            "events": [e.model_dump(mode="json") for e in events],
        }
        if self.by_client_id(candidate.signal_id) is not None:
            emit(
                "entry_duplicate_skipped",
                "INFO",
                symbol=candidate.symbol,
                signal_id=candidate.signal_id,
                source="broker",
            )
            return None
        if not self.store.intent(candidate.signal_id, candidate.symbol, payload):
            emit(
                "entry_duplicate_skipped",
                "INFO",
                symbol=candidate.symbol,
                signal_id=candidate.signal_id,
                source="durable_intent",
            )
            return None
        request = LimitOrderRequest(
            symbol=candidate.symbol,
            qty=plan.quantity,
            limit_price=plan.limit_price,
            side=OrderSide.BUY,
            time_in_force=TimeInForce.GTC,
            order_class=OrderClass.BRACKET,
            client_order_id=candidate.signal_id,
            extended_hours=False,
            stop_loss=StopLossRequest(stop_price=candidate.stop),
            take_profit=TakeProfitRequest(limit_price=candidate.target),
        )
        # GTC brackets preserve protection overnight; entry expiry is explicitly
        # canceled on each reconciliation when its signal expires.
        result = self.submit_once(request, now)
        if result is not None and active(result):

            def validate_working_entry():
                if recheck_setup is not None:
                    recheck_setup()
                quote = market.quote(candidate.symbol)
                plan_order(
                    candidate,
                    approval,
                    news,
                    quote,
                    current,
                    self.cfg,
                    clock() if clock is not None else now,
                    events,
                    calendar_ok,
                    correlations,
                )

            self.monitor_entry(candidate, validate_working_entry, clock or (lambda: now))
        self.manage(
            datetime.now(timezone.utc)
            if abs((datetime.now(timezone.utc) - now).total_seconds()) < 120
            else now
        )
        return result

    @traced("broker.monitor_entry")
    def monitor_entry(self, candidate, validate, clock):
        deadline = monotonic() + ENTRY_FILL_SECONDS
        try:
            while True:
                latest = self.by_client_id(candidate.signal_id)
                if latest is None:
                    raise ValueError("Entry acknowledgement disappeared")
                if not active(latest):
                    return
                if float(latest.filled_qty or 0) > 0:
                    reason = "partial_fill"
                    break
                if monotonic() >= deadline:
                    reason = "fill_window_elapsed"
                    break
                validate()
                remaining = deadline - monotonic()
                if remaining > 0:
                    sleep(min(ENTRY_POLL_SECONDS, remaining))
        except Exception as exc:
            reason = error_details(exc).get("reason", type(exc).__name__)
        try:
            latest = self.by_client_id(candidate.signal_id)
            if latest is None:
                raise ValueError("Entry acknowledgement disappeared")
            if active(latest):
                self.cancel_order(latest.id)
                self.store.audit(
                    "entry_cancel_requested",
                    {
                        "symbol": candidate.symbol,
                        "signal_id": candidate.signal_id,
                        "reason": reason,
                    },
                    clock(),
                )
        except Exception:
            self.notify(
                "safety",
                "PAPER entry cancellation uncertain: " + candidate.symbol,
                "cancel:" + candidate.signal_id,
            )
            raise ValueError("Entry cancellation ambiguous") from None

    @traced("broker.submit_once")
    def submit_once(self, request, now):
        self.mutation_gate()
        intent = self.store.submission_intent(request.client_order_id)
        if intent is None or intent["state"] != "RESERVED" or request.symbol != intent["symbol"]:
            raise ValueError("A fresh durable intent is required for submission")
        if text(request.side) == "buy":
            from .ai import validate_research
            from .risk import check_critical_events

            payload = intent["payload"]
            if self.cfg.kill_switch or payload.get("kind") != "entry":
                raise ValueError("New entry is frozen")
            c = Candidate.model_validate(payload["candidate"])
            events = [Event.model_validate(e) for e in payload.get("events", [])]
            check_critical_events(c.symbol, events, now, self.cfg)
            validate_research(
                Approval.model_validate(payload["approval"]) if payload.get("approval") else None,
                c,
                [News.model_validate(n) for n in payload["news"]],
                now,
                self.cfg,
                events=events,
            )
            if (
                float(request.qty) > payload["quantity"]
                or request.client_order_id != c.signal_id
                or text(request.order_class) != "bracket"
                or text(request.type) != "limit"
                or float(request.limit_price) != c.entry_high
                or request.stop_loss.stop_price != c.stop
                or request.take_profit.limit_price != c.target
            ):
                raise ValueError("Order differs from deterministic approved plan")
        try:
            emit(
                "paper_order_submission",
                "INFO",
                symbol=request.symbol,
                client_order_id=request.client_order_id,
                side=text(request.side),
                quantity=float(request.qty),
                order_type=text(request.type),
            )
            result = self.client.submit_order(order_data=request)
            self.store.mark_intent(request.client_order_id, text(result.status))
            self.store.audit(
                "order_ack",
                {
                    "client_order_id": request.client_order_id,
                    "order_id": str(result.id),
                    "status": text(result.status),
                },
                now,
            )
            return result
        except Exception as exc:
            emit(
                "paper_submission_ambiguous",
                "ERROR",
                symbol=request.symbol,
                client_order_id=request.client_order_id,
                **error_details(exc),
            )
            self.store.mark_intent(request.client_order_id, "AMBIGUOUS")
            # Read by deterministic ID before any further action. Never resubmit.
            try:
                found = self.by_client_id(request.client_order_id)
                if found is not None:
                    emit(
                        "ambiguous_submission_recovered",
                        "INFO",
                        client_order_id=request.client_order_id,
                        status=text(found.status),
                    )
                    self.store.mark_intent(request.client_order_id, text(found.status))
                    return found
            except Exception:
                pass
            self.notify(
                "safety",
                "Ambiguous PAPER order; inspect broker: " + request.client_order_id,
                "ambiguous:" + request.client_order_id,
            )
            raise ValueError("Ambiguous paper submission; entries frozen") from None

    @traced("broker.manage_positions")
    def manage(self, now, events=(), daily=None):
        snapshot = self.reconcile(now)
        if self.mode != "paper-execute":
            emit("position_mutations_skipped", mode=self.mode, reason="non_execution_mode")
            return snapshot
        self.mutation_gate()  # kill switch intentionally does not gate exits
        for reason in snapshot.reasons:
            if not reason.startswith("Missing/mismatched protective exit"):
                self.notify(
                    "safety",
                    "PAPER reconciliation requires intervention: " + reason,
                    "unsafe-state:" + fingerprint(reason),
                )
        self.cancel_expired_entries(now)
        for pos in self.positions:
            c = self.candidates.get(pos.symbol)
            if not c or abs(self.ledger_qty.get(pos.symbol, 0) - float(pos.qty)) > 1e-6:
                continue
            missing = any("protective exit " + pos.symbol in r for r in snapshot.reasons)
            reason = self.position_exit_reason(c, now, events, daily)
            if reason:
                self.store.put("managed_exit:" + c.signal_id, reason)
            if missing or reason:
                if missing:
                    self.notify(
                        "safety",
                        "Missing PAPER protection: " + pos.symbol,
                        "protection:" + c.signal_id,
                    )
                self.store.audit(
                    "exit_policy",
                    {
                        "symbol": pos.symbol,
                        "time": reason == "time",
                        "earnings": reason == "earnings",
                        "technical_breakdown": reason == "technical_breakdown",
                        "protection_missing": missing,
                    },
                    now,
                )
                self.recover(pos.symbol, c, now, close=bool(reason))
        return self.reconcile(now)

    def cancel_expired_entries(self, now):
        intents = None
        for order in self.last_orders:
            if (
                str(order.id) not in self.owned_ids
                or text(order.side) != "buy"
                or not active(order)
            ):
                continue
            if intents is None:
                intents = {i["id"]: i["payload"] for i in self.store.intents(compact=True)}
            payload = intents.get(str(order.client_order_id))
            if payload is None:
                continue
            candidate = Candidate.model_validate(payload["candidate"])
            deadline = candidate.expires_at
            if payload.get("monitor_until"):
                deadline = min(deadline, datetime.fromisoformat(payload["monitor_until"]))
            if now >= deadline:
                self.mutation_gate()
                self.cancel_order(order.id)
                self.store.audit(
                    "entry_cancel_requested",
                    {"symbol": order.symbol, "signal_id": candidate.signal_id, "reason": "expired"},
                    now,
                )

    def position_exit_reason(self, c, now, events, daily):
        from .exits import managed_exit
        from .signals import prior_daily

        reason = self.store.get("managed_exit:" + c.signal_id)
        if reason:
            return reason
        entries = [
            o
            for o in self.last_orders
            if str(o.id) in self.owned_ids
            and o.symbol == c.symbol
            and text(o.side) == "buy"
            and float(o.filled_qty or 0) > 0
            and str(o.client_order_id) == c.signal_id
        ]
        opened = min(
            (getattr(o, "filled_at", None) or getattr(o, "created_at", now) for o in entries),
            default=now,
        )
        history = prior_daily(daily[c.symbol], now) if daily and c.symbol in daily else None
        return managed_exit(c, opened, now, events, history, self.cfg)

    def monitor_extended(self, market, evidence, window, clock):
        now = clock()
        opened, closed, feed = window
        self.reconcile(now)
        if self.mode == "paper-execute":
            self.cancel_expired_entries(now)
        symbols = {p.symbol for p in self.positions}
        summary = {
            "status": "EXTENDED_DATA_OK",
            "scanned": 0,
            "positions": len(symbols),
            "exit_signals": 0,
            "unavailable": 0,
            "without_fresh_quote": 0,
        }
        if not symbols:
            return summary
        owned = {
            p.symbol
            for p in self.positions
            if text(p.side) == "long"
            and p.symbol in self.candidates
            and float(p.qty) > 0
            and abs(self.ledger_qty.get(p.symbol, 0) - float(p.qty)) <= 1e-6
        }
        try:
            prices = market.extended_prices(symbols, opened, closed, feed, now)
        except Exception as exc:
            self.store.audit("extended_bars_unavailable", error_details(exc), now)
            prices = {}
        daily = (
            market.daily(sorted(owned), now) if owned and self.cfg.technical_exit_enabled else {}
        )
        events = []
        if owned and self.cfg.earnings_exit_enabled:
            try:
                events, _ = evidence.calendar(now)
            except Exception as exc:
                self.store.audit("extended_earnings_unavailable", error_details(exc), now)
        # Alpaca serves indicative overnight quotes separately from delayed BOATS bars.
        quote_feed = "overnight" if feed == "boats" else feed
        quote_request_failed = False
        for symbol in sorted(symbols):
            quote = None
            try:
                quote = market.quote(symbol, feed=quote_feed)
            except Exception as exc:
                quote_request_failed = True
                self.store.audit(
                    "extended_quote_unavailable",
                    {"symbol": symbol, "feed": quote_feed, **error_details(exc)},
                    now,
                )
            checked_at = clock()
            quote_age_seconds = (checked_at - quote.at).total_seconds() if quote else None
            if quote and not self.fresh_exit_quote(quote, checked_at, opened, closed):
                quote = None
            if quote is None:
                summary["without_fresh_quote"] += 1
            price = quote.bid if quote else prices.get(symbol)
            if price is None:
                summary["unavailable"] += 1
            candidate = self.candidates.get(symbol) if symbol in owned else None
            reason = self.position_exit_reason(candidate, now, events, daily) if candidate else None
            if candidate and reason is None and price is not None:
                if 0 < price <= candidate.stop:
                    reason = "stop"
                elif price >= candidate.target:
                    reason = "target"
            self.store.audit(
                "extended_position_check",
                {
                    "symbol": symbol,
                    "price": price,
                    "fresh_quote": quote is not None,
                    "quote_feed": quote_feed,
                    "quote_age_seconds": quote_age_seconds,
                    "exit_reason": reason,
                },
                now,
            )
            if not reason:
                continue
            summary["exit_signals"] += 1
            if self.mode != "paper-execute":
                continue
            # Delayed prices can flag a breach, but only current evidence can trigger a price exit.
            if quote is None:
                self.notify(
                    "safety",
                    "Fresh extended-hours exit quote unavailable: " + symbol,
                    "extended-quote:" + candidate.signal_id,
                )
                continue
            self.mutation_gate()
            self.store.put("managed_exit:" + candidate.signal_id, reason)
            self.recover(
                symbol, candidate, now, close=True, extended=(quote, opened, closed, clock)
            )
        if summary["without_fresh_quote"]:
            if now < opened + timedelta(minutes=21):
                summary["status"] = "EXTENDED_DATA_PENDING"
            elif quote_request_failed and summary["unavailable"]:
                summary["status"] = "EXTENDED_DATA_MISSING"
            else:
                summary["status"] = "EXTENDED_DATA_DEGRADED"
        return summary

    def fresh_exit_quote(self, quote, now, opened, closed):
        return (
            opened <= quote.at <= now < closed
            and (now - quote.at).total_seconds() <= self.cfg.max_quote_age_seconds
            and isfinite(quote.bid)
            and isfinite(quote.ask)
            and 0 < quote.bid <= quote.ask
        )

    @traced("broker.recover_position")
    def recover(self, symbol, candidate, now, close=False, *, extended=None):
        """Cancel group, wait for terminal state, reread actual position; never oversell."""
        emit("position_recovery_requested", "WARNING", symbol=symbol, close=close)
        self.mutation_gate()
        if extended:
            quote, opened, closed, clock = extended
            tick = Decimal("0.01") if quote.bid >= 1 else Decimal("0.0001")
            limit = Decimal(str(quote.bid)).quantize(tick, rounding=ROUND_DOWN)
            if not close or limit <= 0 or not self.fresh_exit_quote(quote, clock(), opened, closed):
                return
        if not extended and not read_call(self.client.get_clock).is_open:
            self.notify(
                "safety",
                "PAPER exit recovery waiting for market open: " + symbol,
                "closed-recovery:" + candidate.signal_id,
            )
            return
        if not extended and not close:
            snapshot = self.reconcile(now)
            if "Missing/mismatched protective exit " + symbol not in snapshot.reasons:
                return
            for order in self.last_orders:
                if (
                    str(order.id) in self.owned_ids
                    and order.symbol == symbol
                    and text(order.side) == "sell"
                    and text(order.status) == "pending_new"
                ):
                    submitted = getattr(order, "submitted_at", None) or order.created_at
                    if now < submitted + PROTECTION_ACTIVATION_GRACE:
                        emit("paper_protection_activation_pending", "INFO", symbol=symbol)
                        return
        owned_open = [o for o in self.last_orders if o.symbol == symbol and active(o)]
        if any(str(o.id) not in self.owned_ids for o in owned_open):
            raise ValueError("Manual order prevents exit recovery")
        if extended:
            if any(
                text(o.side) == "buy" or getattr(o, "extended_hours", False) for o in owned_open
            ):
                return
            if any(
                i["symbol"] == symbol and i["state"] in {"RESERVED", "AMBIGUOUS"}
                for i in self.store.intents(compact=True)
            ):
                return
            if opened.astimezone(ZoneInfo(NY)).hour in {20, 21}:
                asset = read_call(self.client.get_asset, symbol)
                if not (asset.tradable and "overnight_tradable" in (asset.attributes or ())):
                    return
        # A canceled OCO target can coincide with the stop activating. Give
        # the broker a chance to fill it before attempting a cancel/repair.
        if not extended and not close and len(owned_open) == 1:
            stop = owned_open[0]
            if (
                text(stop.side) == "sell"
                and text(stop.type) == "stop"
                and text(stop.status) in PROTECTIVE
                and stop.stop_price is not None
                and float(stop.stop_price) == candidate.stop
                and abs(
                    float(stop.qty) - float(stop.filled_qty or 0) - self.ledger_qty.get(symbol, 0)
                )
                <= 1e-6
            ):
                emit("waiting_for_stop_fill", symbol=symbol, order_id=str(stop.id))
                for _ in range(EXIT_SETTLEMENT_POLLS):
                    sleep(1)
                    current = read_call(self.client.get_order_by_id, stop.id)
                    if not active(current) or text(current.status) == "pending_cancel":
                        break
                snapshot = self.reconcile(now)
                if "Missing/mismatched protective exit " + symbol not in snapshot.reasons:
                    return
                owned_open = [o for o in self.last_orders if o.symbol == symbol and active(o)]
                if any(
                    str(o.id) != str(stop.id) or str(o.id) not in self.owned_ids for o in owned_open
                ):
                    return
        pending_ids = []
        for order in owned_open:
            current = read_call(self.client.get_order_by_id, order.id)
            if active(current):
                pending_ids.append(order.id)
                if text(current.status) != "pending_cancel":
                    self.cancel_order(current.id)
        # Cancellation is asynchronous. A single stale read previously left
        # positions without either exit until the next scheduler slot.
        for attempt in range(EXIT_SETTLEMENT_POLLS + 1):
            if not pending_ids:
                break
            if attempt:
                sleep(1)
            pending_ids = [
                oid for oid in pending_ids if active(read_call(self.client.get_order_by_id, oid))
            ]
        if pending_ids:
            emit("exit_cancellation_unconfirmed", "WARNING", symbol=symbol)
            return
        self.reconcile(now)
        pos = next((p for p in self.positions if p.symbol == symbol), None)
        if pos is None:
            return
        qty = float(pos.qty)
        if any(o.symbol == symbol and active(o) for o in self.last_orders):
            return
        if text(pos.side) != "long" or qty <= 0 or abs(self.ledger_qty.get(symbol, 0) - qty) > 1e-6:
            raise ValueError("Ownership changed during cancellation")
        close = (
            close
            or float(pos.current_price) <= candidate.stop
            or float(pos.current_price) >= candidate.target
        )
        kind = "close" if close else "protect"
        identity = [candidate.signal_id, kind]
        if extended:
            if not self.fresh_exit_quote(quote, clock(), opened, closed):
                return
            identity.extend(
                [
                    "extended",
                    str(
                        sum(
                            i["symbol"] == symbol and i["payload"].get("extended_exit", False)
                            for i in self.store.intents(compact=True)
                        )
                    ),
                ]
            )
        identifier = self.recovery_identifier(identity, retry_protection=kind == "protect")
        if identifier is None:
            self.notify(
                "safety",
                "PAPER protection recovery attempts exhausted: " + symbol,
                "recovery-exhausted:" + candidate.signal_id,
            )
            return
        if self.by_client_id(identifier) is not None:
            self.notify(
                "safety",
                "Recovery order needs inspection: " + symbol,
                "recovery-stuck:" + identifier,
            )
            return
        if not self.store.intent(
            identifier,
            symbol,
            {
                "candidate": candidate.model_dump(mode="json"),
                "kind": kind,
                "extended_exit": bool(extended),
            },
        ):
            return
        if extended:
            request = LimitOrderRequest(
                symbol=symbol,
                qty=qty,
                side=OrderSide.SELL,
                time_in_force=TimeInForce.DAY,
                limit_price=float(limit),
                client_order_id=identifier,
                extended_hours=True,
            )
        elif close:
            request = MarketOrderRequest(
                symbol=symbol,
                qty=qty,
                side=OrderSide.SELL,
                time_in_force=TimeInForce.DAY,
                client_order_id=identifier,
            )
        else:
            request = LimitOrderRequest(
                symbol=symbol,
                qty=qty,
                side=OrderSide.SELL,
                time_in_force=TimeInForce.GTC,
                order_class=OrderClass.OCO,
                client_order_id=identifier,
                take_profit=TakeProfitRequest(limit_price=candidate.target),
                stop_loss=StopLossRequest(stop_price=candidate.stop),
            )
        self.submit_once(request, now)

    def recovery_identifier(self, identity, *, retry_protection):
        identifier = "ax-" + fingerprint(identity)[:32]
        if not retry_protection:
            return identifier
        for attempt in range(MAX_PROTECTION_ATTEMPTS):
            if attempt:
                identifier = "ax-" + fingerprint([*identity, "retry", attempt])[:32]
            order = self.by_client_id(identifier)
            if order is None or text(order.status) not in {"canceled", "expired"}:
                return identifier
            if float(order.filled_qty or 0) > 0:
                return identifier
        return None
