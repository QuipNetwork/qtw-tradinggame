"""MTM scheduler publishes live valuation updates for active holdings only."""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.api.schemas import AgentConfig, QpuBudgetStatus, SliderValues
from backend.events.bus import EventBus
from backend.financial.prices.base import SpotSnapshot
from backend.notifications import email as email_mod
from backend.orchestration import scheduler
from backend.orchestration.scheduler import run_mtm_loop, run_scheduled_rebalance_loop
from backend.persistence.agents import AgentStore
from backend.persistence.qpu_budget import QpuBudgetExceeded


class MovingSpot:
    def __init__(self) -> None:
        self.requested: list[str] = []

    def spot_snapshot(self, tickers: list[str]) -> SpotSnapshot:
        self.requested = tickers
        return SpotSnapshot(
            prices={"BTC": 60_000.0, "ETH": 5_000.0},
            as_of="2026-06-17T12:00:00+00:00",
            stale=False,
        )


class GatedSpot(MovingSpot):
    """A spot source whose fetch blocks its thread until the test opens the gate."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.gate = threading.Event()

    def spot_snapshot(self, tickers: list[str]) -> SpotSnapshot:
        self.entered.set()
        self.gate.wait(timeout=2.0)
        return super().spot_snapshot(tickers)


class RecordingStore(AgentStore):
    """Records each batch of valuation snapshots; can block or fail the write."""

    def __init__(self) -> None:
        super().__init__()
        self.batches: list[set[str]] = []
        self.fail_next = 0
        self.entered = threading.Event()
        self.gate: threading.Event | None = None

    def record_valuation_snapshots(self, updates):
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(timeout=2.0)
        self.batches.append(set(updates))
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("database unavailable")
        super().record_valuation_snapshots(updates)


def _held_agent(agents: AgentStore, name: str) -> str:
    record = agents.create(
        AgentConfig(
            name=name,
            email=f"{name.lower()}@example.com",
            sliders=SliderValues(rebalanceFrequency=50, riskPreference=70, maxPositionSize=50),
            assets=["BTC", "ETH"],
        ),
        bankroll=10_000.0,
    )
    agents.apply_solve(
        record.id, holdings_units={"BTC": 0.1, "ETH": 1.0}, total=10_000.0, provider_type="CPU"
    )
    return record.id


@pytest.mark.asyncio
async def test_mtm_loop_requests_held_tickers_and_publishes_holdings():
    agents = AgentStore()
    record = agents.create(
        AgentConfig(
            name="Neo",
            email="neo@example.com",
            sliders=SliderValues(
                rebalanceFrequency=50,
                riskPreference=70,
                maxPositionSize=50,
            ),
            assets=["BTC", "ETH"],
        ),
        bankroll=10_000.0,
    )
    agents.apply_solve(
        record.id,
        holdings_units={"BTC": 0.1, "ETH": 1.0},
        total=10_000.0,
        provider_type="CPU",
    )

    bus = EventBus()
    queue = bus.subscribe(f"agent:{record.id}")
    stop = asyncio.Event()
    market = MovingSpot()

    task = asyncio.create_task(run_mtm_loop(bus, stop, agents=agents, market=market, tick_s=60.0))
    payload = await asyncio.wait_for(queue.get(), timeout=1.0)
    stop.set()
    await task

    assert market.requested == ["BTC", "ETH"]
    assert payload["total"] == pytest.approx(11_000.0)
    assert payload["asOf"] == "2026-06-17T12:00:00+00:00"
    assert payload["stale"] is False
    assert payload["nextRebalanceAt"] == agents.get(record.id).next_rebalance_at
    assert payload["rebalanceIntervalHours"] == 4
    assert {h["ticker"] for h in payload["holdings"]} == {"BTC", "ETH"}


@pytest.mark.asyncio
async def test_mtm_loop_isolates_a_failing_agent():
    # A persistently-failing agent (e.g. a bad DB write) must not starve the rest of the tick:
    # the healthy agent still gets its MTM update even though an earlier agent raised.
    class FailOneStore(AgentStore):
        bad_id: str | None = None

        def set_valuation(self, agent_id, update):
            if agent_id == self.bad_id:
                raise RuntimeError("boom")
            super().set_valuation(agent_id, update)

    sliders = SliderValues(rebalanceFrequency=50, riskPreference=70, maxPositionSize=50)
    agents = FailOneStore()
    bad = agents.create(
        AgentConfig(name="Bad", email="b@x.io", sliders=sliders, assets=["BTC", "ETH"]),
        bankroll=10_000.0,
    )
    good = agents.create(
        AgentConfig(name="Good", email="g@x.io", sliders=sliders, assets=["BTC", "ETH"]),
        bankroll=10_000.0,
    )
    for r in (bad, good):
        agents.apply_solve(
            r.id, holdings_units={"BTC": 0.1, "ETH": 1.0}, total=10_000.0, provider_type="CPU"
        )
    agents.bad_id = bad.id  # set after setup so only the MTM tick trips it

    bus = EventBus()
    good_q = bus.subscribe(f"agent:{good.id}")
    stop = asyncio.Event()
    task = asyncio.create_task(
        run_mtm_loop(bus, stop, agents=agents, market=MovingSpot(), tick_s=60.0)
    )
    # `bad` is processed first (insertion order) and raises; `good` must still be published.
    payload = await asyncio.wait_for(good_q.get(), timeout=1.0)
    stop.set()
    await task
    assert payload["total"] == pytest.approx(11_000.0)


@pytest.mark.asyncio
async def test_scheduled_rebalance_loop_runs_due_agent_and_publishes(monkeypatch):
    agents = AgentStore()
    record = agents.create(
        AgentConfig(
            name="Due",
            email="due@example.com",
            sliders=SliderValues(
                rebalanceFrequency=100,
                riskPreference=70,
                maxPositionSize=50,
            ),
            assets=["BTC", "ETH"],
        ),
        bankroll=10_000.0,
    )
    agents.apply_solve(
        record.id,
        holdings_units={"BTC": 0.1, "ETH": 1.0},
        total=10_000.0,
        provider_type="QPU",
    )
    record.next_rebalance_at = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()

    def fake_optimization(agent_id, *, agents, jobs, market, source):
        assert source == "scheduled"
        agents.apply_solve(
            agent_id,
            holdings_units={"BTC": 0.11, "ETH": 0.9},
            total=10_250.0,
            provider_type="QPU",
        )
        return SimpleNamespace(
            events=[
                SimpleNamespace(
                    channel=f"agent:{agent_id}",
                    payload={
                        "type": "scheduled-rebalance",
                        "nextRebalanceAt": agents.get(agent_id).next_rebalance_at,
                    },
                )
            ]
        )

    monkeypatch.setattr(scheduler, "run_optimization", fake_optimization)

    bus = EventBus()
    queue = bus.subscribe(f"agent:{record.id}")
    stop = asyncio.Event()
    task = asyncio.create_task(
        run_scheduled_rebalance_loop(
            bus,
            stop,
            agents=agents,
            jobs=SimpleNamespace(),
            market=MovingSpot(),
            tick_s=60.0,
        )
    )
    payload = await asyncio.wait_for(queue.get(), timeout=1.0)
    stop.set()
    await task

    assert payload["type"] == "scheduled-rebalance"
    assert agents.get(record.id).jobs_solved == 2
    assert datetime.fromisoformat(agents.get(record.id).next_rebalance_at) > datetime.now(UTC)


@pytest.mark.asyncio
async def test_scheduled_rebalance_loop_skips_agents_with_cadence_off(monkeypatch):
    agents = AgentStore()
    record = agents.create(
        AgentConfig(
            name="Off",
            email="off@example.com",
            sliders=SliderValues(
                rebalanceFrequency=0,
                riskPreference=70,
                maxPositionSize=50,
            ),
            assets=["BTC", "ETH"],
        ),
        bankroll=10_000.0,
    )
    agents.apply_solve(
        record.id,
        holdings_units={"BTC": 0.1, "ETH": 1.0},
        total=10_000.0,
        provider_type="QPU",
    )
    last_solved_at = record.last_solved_at
    called = False

    def fake_optimization(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("off cadence should not schedule optimization")

    monkeypatch.setattr(scheduler, "run_optimization", fake_optimization)

    stop = asyncio.Event()
    task = asyncio.create_task(
        run_scheduled_rebalance_loop(
            EventBus(),
            stop,
            agents=agents,
            jobs=SimpleNamespace(),
            market=MovingSpot(),
            tick_s=0.01,
        )
    )
    await asyncio.sleep(0.03)
    stop.set()
    await task

    updated = agents.get(record.id)
    assert called is False
    assert updated.jobs_solved == 1
    assert updated.last_solved_at == last_solved_at
    assert updated.next_rebalance_at is None
    assert updated.rebalance_interval_hours is None


@pytest.mark.asyncio
async def test_scheduled_rebalance_defers_when_qpu_budget_is_exhausted(monkeypatch):
    agents = AgentStore()
    record = agents.create(
        AgentConfig(
            name="Deferred",
            email="deferred@example.com",
            sliders=SliderValues(
                rebalanceFrequency=100,
                riskPreference=70,
                maxPositionSize=50,
            ),
            assets=["BTC", "ETH"],
        ),
        bankroll=10_000.0,
    )
    agents.apply_solve(
        record.id,
        holdings_units={"BTC": 0.1, "ETH": 1.0},
        total=10_000.0,
        provider_type="QPU",
    )
    record.next_rebalance_at = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    next_available = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    status = QpuBudgetStatus(
        used=3,
        limit=3,
        windowSeconds=600,
        retryAfterSeconds=300,
        nextAvailableAt=next_available,
    )

    def fake_optimization(agent_id, *, agents, jobs, market, source):
        raise QpuBudgetExceeded(status)

    monkeypatch.setattr(scheduler, "run_optimization", fake_optimization)

    bus = EventBus()
    queue = bus.subscribe(f"agent:{record.id}")
    stop = asyncio.Event()
    task = asyncio.create_task(
        run_scheduled_rebalance_loop(
            bus,
            stop,
            agents=agents,
            jobs=SimpleNamespace(),
            market=MovingSpot(),
            tick_s=60.0,
        )
    )
    payload = await asyncio.wait_for(queue.get(), timeout=1.0)
    stop.set()
    await task

    assert agents.get(record.id).jobs_solved == 1
    assert agents.get(record.id).next_rebalance_at == next_available
    assert payload["nextRebalanceAt"] == next_available
    assert payload["qpuBudget"]["retryAfterSeconds"] == 300


@pytest.mark.asyncio
async def test_scheduled_rebalance_sends_throttled_result_email(monkeypatch):
    agents = AgentStore()
    record = agents.create(
        AgentConfig(
            name="Mailer",
            email="mailer@example.com",
            updatesOptIn=True,
            updateFrequency="hourly",
            sliders=SliderValues(rebalanceFrequency=100, riskPreference=70, maxPositionSize=50),
            assets=["BTC", "ETH"],
        ),
        bankroll=10_000.0,
    )
    agents.apply_solve(
        record.id, holdings_units={"BTC": 0.1, "ETH": 1.0}, total=10_000.0, provider_type="QPU"
    )
    record.next_rebalance_at = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    record.last_update_email_at = None  # force "due"

    def fake_optimization(agent_id, *, agents, jobs, market, source):
        agents.apply_solve(
            agent_id, holdings_units={"BTC": 0.11, "ETH": 0.9}, total=10_250.0, provider_type="QPU"
        )
        return SimpleNamespace(
            events=[
                SimpleNamespace(
                    channel=f"agent:{agent_id}", payload={"type": "scheduled-rebalance"}
                )
            ]
        )

    monkeypatch.setattr(scheduler, "run_optimization", fake_optimization)

    sent: list[str] = []

    class CaptureProvider:
        def send(self, *, to, subject, html, text):
            sent.append(to)

    email_mod.set_email_provider(CaptureProvider())
    bus = EventBus()
    queue = bus.subscribe(f"agent:{record.id}")
    stop = asyncio.Event()
    task = asyncio.create_task(
        run_scheduled_rebalance_loop(
            bus, stop, agents=agents, jobs=SimpleNamespace(), market=MovingSpot(), tick_s=60.0
        )
    )
    try:
        await asyncio.wait_for(queue.get(), timeout=1.0)
        for _ in range(50):  # email dispatches just after the publish
            if sent:
                break
            await asyncio.sleep(0.01)
    finally:
        stop.set()
        await task
        email_mod.set_email_provider(email_mod.NoopEmailProvider())

    assert sent == ["mailer@example.com"]
    assert agents.get(record.id).last_update_email_at is not None


@pytest.mark.asyncio
async def test_mtm_loop_keeps_the_event_loop_free_during_a_slow_price_fetch():
    # QUI-2681: a blocking fetch on the event loop froze every request until it returned.
    agents = AgentStore()
    agent_id = _held_agent(agents, "Slow")
    bus = EventBus()
    queue = bus.subscribe(f"agent:{agent_id}")
    stop = asyncio.Event()
    market = GatedSpot()

    started = time.monotonic()
    task = asyncio.create_task(run_mtm_loop(bus, stop, agents=agents, market=market, tick_s=60.0))
    await asyncio.sleep(0.05)
    elapsed = time.monotonic() - started
    assert market.entered.wait(timeout=1.0)
    market.gate.set()
    payload = await asyncio.wait_for(queue.get(), timeout=1.0)
    stop.set()
    await task

    assert elapsed < 1.0
    assert payload["total"] == pytest.approx(11_000.0)


@pytest.mark.asyncio
async def test_mtm_loop_publishes_before_a_slow_snapshot_write_and_keeps_the_loop_free():
    agents = RecordingStore()
    agents.gate = threading.Event()
    agent_id = _held_agent(agents, "Write")
    bus = EventBus()
    queue = bus.subscribe(f"agent:{agent_id}")
    stop = asyncio.Event()

    task = asyncio.create_task(
        run_mtm_loop(bus, stop, agents=agents, market=MovingSpot(), tick_s=60.0)
    )
    payload = await asyncio.wait_for(queue.get(), timeout=1.0)
    assert agents.entered.wait(timeout=1.0)
    started = time.monotonic()
    await asyncio.sleep(0.05)
    elapsed = time.monotonic() - started
    agents.gate.set()
    stop.set()
    await task

    assert payload["total"] == pytest.approx(11_000.0)
    assert elapsed < 1.0
    assert agents.batches == [{agent_id}]


@pytest.mark.asyncio
async def test_mtm_loop_writes_one_snapshot_batch_per_tick():
    agents = RecordingStore()
    ids = {_held_agent(agents, "One"), _held_agent(agents, "Two")}
    stop = asyncio.Event()

    task = asyncio.create_task(
        run_mtm_loop(EventBus(), stop, agents=agents, market=MovingSpot(), tick_s=60.0)
    )
    for _ in range(100):
        if agents.batches:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await task

    assert agents.batches == [ids]
    assert all(len(agents.valuation_history(agent_id)) >= 1 for agent_id in ids)


@pytest.mark.asyncio
async def test_mtm_loop_retries_a_failed_snapshot_batch_next_tick():
    agents = RecordingStore()
    agents.fail_next = 1
    agent_id = _held_agent(agents, "Retry")
    bus = EventBus()
    queue = bus.subscribe(f"agent:{agent_id}")
    stop = asyncio.Event()

    task = asyncio.create_task(
        run_mtm_loop(bus, stop, agents=agents, market=MovingSpot(), tick_s=0.01)
    )
    first = await asyncio.wait_for(queue.get(), timeout=1.0)
    for _ in range(100):
        if len(agents.batches) >= 2:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await task

    # The failed write neither held back the live update nor marked the agent as sampled.
    assert first["total"] == pytest.approx(11_000.0)
    assert agents.batches[:2] == [{agent_id}, {agent_id}]


@pytest.mark.asyncio
async def test_schedulers_run_first_tick_when_monotonic_uptime_is_below_interval(monkeypatch):
    # Freshly booted microVMs have time.monotonic() < 60s; the first tick must still
    # write valuation snapshots and run due rebalances rather than waiting for uptime >= 60s.
    real_monotonic = time.monotonic
    base = real_monotonic()
    monkeypatch.setattr(scheduler.time, "monotonic", lambda: 5.0 + (real_monotonic() - base))
    agents = RecordingStore()
    agent_id = _held_agent(agents, "FreshBoot")
    record = agents.get(agent_id)
    assert record is not None
    record.next_rebalance_at = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()

    ran: list[str] = []

    def fake_optimization(aid, *, agents, jobs, market, source):
        ran.append(aid)
        agents.apply_solve(
            aid, holdings_units={"BTC": 0.1, "ETH": 1.0}, total=10_500.0, provider_type="QPU"
        )
        return SimpleNamespace(events=[])

    monkeypatch.setattr(scheduler, "run_optimization", fake_optimization)

    stop_mtm = asyncio.Event()
    mtm_task = asyncio.create_task(
        run_mtm_loop(EventBus(), stop_mtm, agents=agents, market=MovingSpot(), tick_s=60.0)
    )
    for _ in range(100):
        if agents.batches:
            break
        await asyncio.sleep(0.01)
    stop_mtm.set()
    await mtm_task
    assert agents.batches == [{agent_id}]

    stop_reb = asyncio.Event()
    reb_task = asyncio.create_task(
        run_scheduled_rebalance_loop(
            EventBus(),
            stop_reb,
            agents=agents,
            jobs=SimpleNamespace(),
            market=MovingSpot(),
            tick_s=60.0,
        )
    )
    for _ in range(100):
        if ran:
            break
        await asyncio.sleep(0.01)
    stop_reb.set()
    await reb_task
    assert ran == [agent_id]
