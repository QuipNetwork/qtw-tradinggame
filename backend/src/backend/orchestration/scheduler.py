"""Background schedulers — MTM and scheduled rebalances.

`run_mtm_loop` is an async task started by the API lifespan. Every `MTM_TICK_S`
it revalues every agent's holdings against a fresh spot snapshot, updates the
in-memory hot path, publishes an AgentUpdate per agent, and then records the
sampled valuation snapshots that are due as one batch. The spot fetch and the
batch write run in worker threads: the server has one event loop, so blocking
I/O on it would hold every request until it returned (QUI-2681). The valuation
math and the publishes stay on the loop, which owns the event bus queues.

`run_scheduled_rebalance_loop` is a separate task so QPU-capable optimization
work cannot stall the valuation loop.

"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime

from .. import config
from ..api.schemas import AgentUpdate
from ..events.bus import EventBus
from ..financial.pnl import mark_to_market
from ..financial.prices.base import MarketDataSource, SpotSnapshot
from ..financial.prices.source import get_source
from ..financial.slider_map import rebalance_every_hours
from ..notifications.dispatch import maybe_send_update_email
from ..orchestration.job import run_optimization
from ..persistence.agents import AgentStore, get_agent_store
from ..persistence.jobs import JobStore, get_job_store
from ..persistence.qpu_budget import QpuBudgetExceeded


async def run_mtm_loop(
    bus: EventBus,
    stop: asyncio.Event,
    *,
    agents: AgentStore | None = None,
    market: MarketDataSource | None = None,
    tick_s: float | None = None,
) -> None:
    """Revalue holdings and push AgentUpdates until ``stop`` is set."""
    agents = agents if agents is not None else get_agent_store()
    market = market if market is not None else get_source()
    tick = tick_s if tick_s is not None else config.MTM_TICK_S

    log = logging.getLogger(__name__)
    last_error_log: float | None = None
    last_snapshot_at: dict[str, float] = {}
    while not stop.is_set():
        try:
            records = agents.all()
            tickers = sorted({t for agent in records for t in agent.holdings_units})
            if tickers:
                snapshot = await asyncio.to_thread(_spot_snapshot, market, tickers)
                now = time.monotonic()
                due: dict[str, AgentUpdate] = {}
                for agent in records:
                    if not agent.holdings_units:
                        continue
                    try:
                        update = mark_to_market(
                            agent.holdings_units,
                            snapshot.prices,
                            agent.bankroll,
                            as_of=snapshot.as_of,
                            stale=snapshot.stale,
                        )
                        update.next_rebalance_at = agent.next_rebalance_at
                        update.rebalance_interval_hours = agent.rebalance_interval_hours
                        agents.set_valuation(agent.id, update)
                        if _snapshot_due(agent.id, now, last_snapshot_at):
                            due[agent.id] = update
                        bus.publish(f"agent:{agent.id}", update.model_dump(by_alias=True))
                    except Exception as exc:  # noqa: BLE001 — isolate one agent's failure
                        # A single agent's failure must not starve the rest of the tick — a
                        # persistently-bad agent would otherwise freeze every agent ordered
                        # after it (stale P&L on the live feed). Skip just this one.
                        if (
                            last_error_log is None
                            or now - last_error_log >= config.MTM_ERROR_LOG_INTERVAL_S
                        ):
                            log.warning(
                                "MTM update failed for agent %s; skipping: %s", agent.id, exc
                            )
                            last_error_log = now
                if due:
                    try:
                        await asyncio.to_thread(agents.record_valuation_snapshots, due)
                    except Exception as exc:  # noqa: BLE001 — retry the batch next tick
                        # The live updates already went out; these agents stay due, so the
                        # next tick writes their snapshots again.
                        if (
                            last_error_log is None
                            or now - last_error_log >= config.MTM_ERROR_LOG_INTERVAL_S
                        ):
                            log.warning(
                                "valuation snapshots failed for %d agents; retrying: %s",
                                len(due),
                                exc,
                            )
                            last_error_log = now
                    else:
                        for agent_id in due:
                            last_snapshot_at[agent_id] = now
        except Exception as exc:
            # A flaky data source must not kill the loop; skip this tick.
            now = time.monotonic()
            if (
                last_error_log is None
                or now - last_error_log >= config.MTM_ERROR_LOG_INTERVAL_S
            ):
                log.warning("MTM tick failed; skipping update: %s", exc)
                last_error_log = now
        # Sleep one tick, but wake immediately when asked to stop.
        try:
            await asyncio.wait_for(stop.wait(), timeout=tick)
        except TimeoutError:
            pass


def _spot_snapshot(market: MarketDataSource, tickers: list[str]) -> SpotSnapshot:
    snapshot = getattr(market, "spot_snapshot", None)
    if callable(snapshot):
        return snapshot(tickers)
    return SpotSnapshot(prices=market.spot_prices(tickers))


def _snapshot_due(agent_id: str, now: float, last_snapshot_at: dict[str, float]) -> bool:
    interval = config.VALUATION_SNAPSHOT_INTERVAL_S
    if interval <= 0:
        return False
    last = last_snapshot_at.get(agent_id)
    return last is None or now - last >= interval


async def run_scheduled_rebalance_loop(
    bus: EventBus,
    stop: asyncio.Event,
    *,
    agents: AgentStore | None = None,
    jobs: JobStore | None = None,
    market: MarketDataSource | None = None,
    tick_s: float | None = None,
) -> None:
    """Run due background rebalances through the normal QPU-capable optimizer."""
    agents = agents if agents is not None else get_agent_store()
    jobs = jobs if jobs is not None else get_job_store()
    market = market if market is not None else get_source()
    tick = tick_s if tick_s is not None else config.REBALANCE_CHECK_TICK_S

    log = logging.getLogger(__name__)
    last_attempt_at: dict[str, float] = {}
    while not stop.is_set():
        records = agents.all()
        now = datetime.now(UTC)
        monotonic_now = time.monotonic()
        for agent in records:
            if stop.is_set():
                break
            if agent.disabled:  # admin-disabled: no scheduled rebalances (no QPU hits)
                continue
            if not agent.holdings_units:
                continue
            if not agent.next_rebalance_at:
                if rebalance_every_hours(agent.sliders.rebalance_frequency) is None:
                    if not agent.last_solved_at or agent.rebalance_interval_hours is not None:
                        agents.ensure_rebalance_schedule(agent.id)
                    continue
                agents.ensure_rebalance_schedule(agent.id)
                continue
            due_at = _parse_iso(agent.next_rebalance_at)
            if due_at is None or due_at > now:
                continue
            last_attempt = last_attempt_at.get(agent.id)
            if (
                last_attempt is not None
                and monotonic_now - last_attempt < config.REBALANCE_RETRY_BACKOFF_S
            ):
                continue
            last_attempt_at[agent.id] = monotonic_now
            try:
                outcome = await asyncio.to_thread(
                    run_optimization,
                    agent.id,
                    agents=agents,
                    jobs=jobs,
                    market=market,
                    source="scheduled",
                )
            except QpuBudgetExceeded as exc:
                if exc.status.next_available_at:
                    agents.defer_rebalance(agent.id, exc.status.next_available_at)
                refreshed = agents.get(agent.id)
                if refreshed is not None:
                    update = AgentUpdate(
                        plUSD=refreshed.pl_usd,
                        plPct=refreshed.pl_pct,
                        total=refreshed.total,
                        nextRebalanceAt=refreshed.next_rebalance_at,
                        rebalanceIntervalHours=refreshed.rebalance_interval_hours,
                        qpuBudget=exc.status,
                    )
                    bus.publish(f"agent:{agent.id}", update.model_dump(by_alias=True))
                log.info("scheduled rebalance deferred by QPU budget for %s", agent.id)
                continue
            except Exception as exc:
                log.warning("scheduled rebalance failed for %s: %s", agent.id, exc)
                continue
            for event in outcome.events:
                bus.publish(event.channel, event.payload)
            refreshed = agents.get(agent.id)
            if refreshed is not None:
                await asyncio.to_thread(maybe_send_update_email, refreshed, now=now, store=agents)
        try:
            await asyncio.wait_for(stop.wait(), timeout=tick)
        except TimeoutError:
            pass


def _parse_iso(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
