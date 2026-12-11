from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone

import pandas as pd

from .ai import validate_research
from .calendar import held_sessions, session_bounds
from .diagnostics import emit, error_details, run_id, traced
from .evidence import NEWS_OPTIONAL_ETFS, news_events
from .models import fingerprint
from .observation import capture_markouts, pending_rejections
from .risk import plan_order
from .signals import SECTOR_ETFS, rank_candidate, regime, scan


def correlations(symbol, daily, held):
    output = {}
    if symbol not in daily:
        return output
    for other in held:
        if other not in daily:
            continue
        joined = (
            pd.concat(
                [
                    daily[symbol].close.pct_change().rename("a"),
                    daily[other].close.pct_change().rename("b"),
                ],
                axis=1,
            )
            .dropna()
            .tail(60)
        )
        if len(joined) >= 30:
            value = joined.a.corr(joined.b)
            if pd.notna(value):
                output[other] = float(value)
    return output


class Pipeline:
    def __init__(self, settings, store, broker, data, universe, evidence, ai, reporter, clock=None):
        self.cfg, self.store, self.broker, self.data = settings, store, broker, data
        self.universe, self.evidence, self.ai, self.reporter = universe, evidence, ai, reporter
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    @traced("pipeline.run")
    def run(self, mode):
        self.store.require_lock()
        now = self.clock()
        self.store.trace(
            "pipeline_started",
            {
                "mode": mode,
                "ai_enabled": self.cfg.ai_enabled,
                "paper_orders_enabled": self.cfg.paper_orders_enabled,
                "feed": self.cfg.data_feed,
            },
            now,
        )
        # Every mode reconciles first; execution mode also maintains exits, even
        # if AI/news/data subsequently fail or KILL_SWITCH blocks entries.
        try:
            portfolio = self.broker.manage(now)
        except Exception as exc:
            if mode == "paper-execute":
                self.reporter.notify(
                    "safety",
                    "PAPER reconciliation failed; inspect owned positions. " + type(exc).__name__,
                    "reconciliation-failure:" + now.date().isoformat(),
                )
            raise
        self.reporter.fills()
        self.reporter.sheet()
        if mode == "weekly-report":
            watched = sorted({c.symbol for c in pending_rejections(self.store, now)})
            if watched:
                capture_markouts(self.store, self.data.daily(watched, now), now)
            return self.reporter.weekly(now)
        bounds = session_bounds(now) if mode == "paper-execute" else None
        if mode == "paper-execute" and (
            not portfolio.safe
            or self.cfg.kill_switch
            or bounds is None
            or not bounds[0] <= now < bounds[1]
        ):
            self.store.audit(
                "entry_freeze",
                {"reasons": portfolio.reasons, "kill_switch": self.cfg.kill_switch},
                now,
            )
            return {"status": "ENTRY_FREEZE", "scanned": 0}
        universe = self.universe.build(now)
        symbols = [r["symbol"] for r in universe]
        unknown = [r["symbol"] for r in universe if r.get("sector", "UNKNOWN") == "UNKNOWN"]
        if unknown:
            self.store.audit(
                "sector_mapping_warning",
                {
                    "unknown_count": len(unknown),
                    "symbols": unknown,
                    "reason": "Unclassified symbols share the UNKNOWN concentration bucket",
                    "sector_map_source": "custom" if self.cfg.sector_map_path else "bundled",
                },
                now,
            )
        all_symbols = sorted(
            set(symbols + ["SPY", "QQQ", "IWM"] + list(SECTOR_ETFS) + list(portfolio.positions))
        )
        daily = self.data.daily(all_symbols, now)
        capture_markouts(self.store, daily, now)
        intraday = self.data.intraday(symbols, now)
        try:
            events, calendar_ok = self.evidence.calendar(now)
        except Exception as exc:
            events, calendar_ok = [], False
            self.store.audit("event_failure", error_details(exc), now)
        try:
            macro_events, macro_ok = self.evidence.macro(now)
            events.extend(macro_events)
        except Exception as exc:
            macro_ok = False
            self.store.audit("macro_failure", error_details(exc), now)
        if self.cfg.entry_engine == "LEGACY":
            discovery = sorted(
                {
                    e.symbol
                    for e in events
                    if e.symbol in symbols
                    and e.event_at <= now
                    and held_sessions(e.event_at, now) <= 5
                }
            )
            for symbol in discovery[: self.cfg.event_discovery_limit]:
                try:
                    articles = self.evidence.news(symbol, now, allow_empty=True)
                    if articles:
                        events.extend(news_events(articles))
                    else:
                        self.store.audit("event_news_empty", {"symbol": symbol}, now)
                except Exception as exc:
                    self.store.audit(
                        "event_evidence_missing", {"symbol": symbol, **error_details(exc)}, now
                    )
            self.store.audit(
                "earnings_funnel",
                {
                    "calendar_candidates": len(discovery),
                    "news_attempted": min(len(discovery), self.cfg.event_discovery_limit),
                    "verified_release_events": sum(e.kind == "earnings_release" for e in events),
                    "discovery_cap": self.cfg.event_discovery_limit,
                },
                now,
            )
        weekly_context = self.cfg.entry_engine != "LEGACY"
        market_regime = regime(daily, now, events, macro_ok, weekly=weekly_context)
        self.store.audit("regime", market_regime.model_dump(mode="json"), now)
        if mode == "paper-execute":
            portfolio = self.broker.manage(now, events, daily)
            if not portfolio.safe:
                return {"status": "ENTRY_FREEZE", "scanned": 0, "reasons": portfolio.reasons}
        candidates, scanned = [], 0
        setup_matches = False
        diagnostics, failures, pattern_counts = [], Counter(), Counter()
        plan_failures = Counter()
        identities = {r["symbol"]: r for r in universe}
        for row in universe:
            symbol = row["symbol"]
            if symbol not in intraday or symbol not in daily:
                detail = {
                    "symbol": symbol,
                    "phase": "initial",
                    "outcome": "rejected",
                    "first_failure": "missing_market_data",
                    "daily_available": symbol in daily,
                    "intraday_available": symbol in intraday,
                }
                diagnostics.append(detail)
                failures["missing_market_data"] += 1
                self.store.trace("scan_diagnostic", detail, now)
                continue
            scanned += 1
            detail = {"phase": "initial"}
            found = scan(
                symbol,
                row["name"],
                intraday[symbol],
                daily[symbol],
                daily.get("SPY", pd.DataFrame()),
                events,
                market_regime,
                self.cfg,
                now,
                row["sector"],
                diagnostics=detail,
            )
            diagnostics.append(detail)
            self.store.trace("scan_diagnostic", detail, now)
            if detail.get("first_failure"):
                failures[detail["first_failure"]] += 1
            plan_failures.update(f"{k}:{v}" for k, v in detail.get("plan_failures", {}).items())
            pattern_counts.update({k: int(v) for k, v in detail.get("patterns", {}).items()})
            for c in found:
                self.store.audit("signal", c.model_dump(mode="json"), now)
            candidates.extend(found)
            matched = {name for name, passed in detail.get("patterns", {}).items() if passed}
            unplanned = matched - {c.setup for c in found}
            if unplanned:
                self.store.audit(
                    "candidate_setup_matched",
                    {
                        "symbol": symbol,
                        "setups": sorted(unplanned),
                        "reasons": sorted(
                            {
                                detail.get("plan_failures", {}).get(name)
                                or detail.get("first_failure")
                                or ""
                                for name in unplanned
                            }
                            - {""}
                        ),
                    },
                    now,
                )
                setup_matches = True
        if self.cfg.entry_engine == "LEGACY":
            recent_earnings = {
                e.symbol
                for e in events
                if e.event_at <= now and held_sessions(e.event_at, now) <= 5
            }
            candidates.sort(
                key=lambda c: (
                    -(c.score + (2 if c.symbol in recent_earnings else 0)),
                    c.symbol,
                    c.setup,
                )
            )
        else:
            candidates.sort(key=rank_candidate)
        shortlist, seen = [], set()
        for c in candidates:
            if c.symbol not in seen:
                shortlist.append(c)
                seen.add(c.symbol)
            if len(shortlist) == self.cfg.shortlist_size:
                break
        submitted, conditional_count = 0, 0
        candidate_failures, ai_reviews, risk_approved = Counter(), 0, 0
        self.store.trace(
            "shortlist_selected",
            {
                "candidate_count": len(candidates),
                "distinct_candidate_symbols": len({c.symbol for c in candidates}),
                "limit": self.cfg.shortlist_size,
                "selected": [
                    {
                        "symbol": c.symbol,
                        "setup": c.setup,
                        "score": c.score,
                        "expires_at": c.expires_at.isoformat(),
                    }
                    for c in shortlist
                ],
            },
            now,
        )
        for c in shortlist:
            stage = "signal_freshness"
            try:
                now = self.clock()
                if now >= c.expires_at:
                    raise ValueError("Historical observation only; technical signal expired")
                stage = "news_enrichment"
                news = []
                coverage_status = "not_requested"
                research_mode = self.cfg.research_mode
                if research_mode != "TECHNICAL_ONLY" and c.symbol not in NEWS_OPTIONAL_ETFS:
                    try:
                        news = self.evidence.news(
                            c.symbol,
                            now,
                            **(
                                {"allow_empty": True}
                                if research_mode != "MANDATORY_AI_APPROVAL"
                                else {}
                            ),
                        )
                        coverage_status = "available" if news else "empty"
                    except Exception:
                        coverage_status = "unknown"
                        if research_mode == "MANDATORY_AI_APPROVAL":
                            raise
                    finally:
                        self.store.audit(
                            "news_coverage",
                            {
                                "symbol": c.symbol,
                                "status": coverage_status,
                            },
                            now,
                        )
                enriched = list({e.id: e for e in events + news_events(news)}.values())
                row = identities[c.symbol]
                stage = "technical_recheck_before_ai"
                detail = {"phase": "before_ai"}
                choices = scan(
                    c.symbol,
                    c.company,
                    intraday[c.symbol],
                    daily[c.symbol],
                    daily.get("SPY", pd.DataFrame()),
                    enriched,
                    market_regime,
                    self.cfg,
                    now,
                    row["sector"],
                    diagnostics=detail,
                )
                self.store.trace("scan_diagnostic", detail, now)
                if not choices:
                    raise ValueError("Signal no longer valid before AI")
                c = (
                    max(choices, key=lambda x: (x.score, x.setup.startswith("post_earnings")))
                    if self.cfg.entry_engine == "LEGACY"
                    else min(choices, key=rank_candidate)
                )
                stage = "ai_review"
                approval = None
                if research_mode == "MANDATORY_AI_APPROVAL" or (
                    research_mode == "TECHNICAL_WITH_AI_RISK_FILTER"
                    and news
                    and self.cfg.ai_enabled
                ):
                    ai_reviews += 1
                    try:
                        approval = self.ai.evaluate(c, news, enriched, now)
                    except Exception as exc:
                        if research_mode == "MANDATORY_AI_APPROVAL":
                            raise
                        self.store.audit(
                            "optional_ai_unavailable",
                            {
                                "symbol": c.symbol,
                                **error_details(exc),
                            },
                            now,
                        )
                now = self.clock()
                stage = "approval_revalidation"
                validate_research(approval, c, news, now, self.cfg, enriched)
                stage = "technical_recheck_after_ai"

                def recheck_setup(phase):
                    refreshed = self.data.intraday([c.symbol], self.clock())
                    now = self.clock()
                    if c.symbol not in refreshed:
                        raise ValueError("Missing final technical data")
                    detail = {"phase": phase}
                    final = scan(
                        c.symbol,
                        c.company,
                        refreshed[c.symbol],
                        daily[c.symbol],
                        daily.get("SPY", pd.DataFrame()),
                        enriched,
                        market_regime,
                        self.cfg,
                        now,
                        row["sector"],
                        diagnostics=detail,
                    )
                    self.store.trace("scan_diagnostic", detail, now)
                    if not any(
                        fingerprint(x.model_dump(mode="json"))
                        == fingerprint(c.model_dump(mode="json"))
                        for x in final
                    ):
                        raise ValueError("Signal changed before execution")
                    return now

                now = recheck_setup("after_ai")
                stage = "risk_and_quote_validation"
                portfolio = self.broker.reconcile(now)
                corr = correlations(c.symbol, daily, portfolio.positions)
                quote = self.data.quote(c.symbol)
                now = self.clock()
                plan = plan_order(
                    c,
                    approval,
                    news,
                    quote,
                    portfolio,
                    self.cfg,
                    now,
                    enriched,
                    calendar_ok,
                    corr,
                )
                self.store.audit(
                    "risk_approved",
                    {"signal_id": c.signal_id, "quantity": plan.quantity, "mode": mode},
                    now,
                )
                risk_approved += 1
                if mode == "paper-execute" and submitted < self.cfg.max_entries_per_scan:
                    stage = "paper_execution"
                    result = self.broker.execute(
                        c,
                        approval,
                        news,
                        self.data,
                        self.clock(),
                        enriched,
                        calendar_ok,
                        corr,
                        clock=self.clock,
                        recheck_setup=lambda: recheck_setup("working_entry"),
                    )
                    submitted += int(result is not None)
                elif conditional_count < self.cfg.max_entries_per_scan:
                    conditional_count += 1
                    self.store.audit(
                        "conditional_setup", {"signal_id": c.signal_id, "mode": mode}, now
                    )
                else:
                    self.store.trace(
                        "candidate_capacity_reached",
                        {
                            "symbol": c.symbol,
                            "mode": mode,
                            "entry_limit": self.cfg.max_entries_per_scan,
                        },
                        now,
                    )
            except Exception as exc:
                candidate_failures[stage] += 1
                self.store.audit(
                    "candidate_rejected",
                    {
                        "symbol": c.symbol,
                        "signal_id": c.signal_id,
                        "candidate": c.model_dump(mode="json"),
                        "stage": stage,
                        "reason": error_details(exc).get("reason", type(exc).__name__),
                        **error_details(exc),
                    },
                    self.clock(),
                )
        if candidates or setup_matches:
            self.reporter.sync_scan_candidates(now)
        self.broker.manage(self.clock())
        self.reporter.fills()
        self.reporter.sheet()
        summary = {
            "run_id": run_id(),
            "status": mode,
            "universe_requested": self.cfg.universe_size,
            "universe_selected": len(symbols),
            "scanned": scanned,
            "signals": len(candidates),
            "shortlisted": len(shortlist),
            "submitted": submitted,
            "conditional_setups": conditional_count,
            "ai_review_attempts": ai_reviews,
            "risk_approved": risk_approved,
            "candidate_rejection_counts": dict(candidate_failures),
            "feed": self.cfg.data_feed,
            "event_calendar": calendar_ok,
            "rejection_counts": dict(failures),
            "plan_failure_counts": dict(plan_failures),
            "setup_pass_counts": dict(pattern_counts),
            "pattern_evaluated": sum(bool(d.get("patterns")) for d in diagnostics),
            "pattern_matched_symbols": sum(
                any(d.get("patterns", {}).values()) for d in diagnostics
            ),
            "unknown_sectors": len(unknown),
        }
        self.cfg.reports_dir.mkdir(parents=True, exist_ok=True)
        (self.cfg.reports_dir / "scan_summary.json").write_text(json.dumps(summary, indent=2))
        if self.cfg.debug_traces_enabled:
            (self.cfg.reports_dir / "scan_diagnostics.json").write_text(
                json.dumps(
                    {
                        "run_id": run_id(),
                        "as_of": now.isoformat(),
                        "summary": summary,
                        "symbols": diagnostics,
                    },
                    indent=2,
                )
            )
        if not candidates:
            emit(
                "no_signals",
                "INFO",
                explanation="First-failure counts are mutually exclusive; pattern outcomes are separate and may overlap risk failures",
                **summary,
            )
        self.store.audit("scan", summary, self.clock())
        return summary
