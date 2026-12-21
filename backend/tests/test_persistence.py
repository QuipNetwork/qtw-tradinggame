"""In-memory stores: agent lifecycle, valuation, leaderboard ranking."""

from __future__ import annotations

from datetime import datetime

import pytest

from backend import config
from backend.api.schemas import AgentConfig, AgentUpdate, SliderValues
from backend.persistence.agents import (
    AgentStore,
    EmailAlreadyRegistered,
    get_agent_store,
    set_agent_store,
)
from backend.persistence.db import (
    DbAgentStore,
    DbJobStore,
    DbQpuBudgetStore,
    solve_snapshots_table,
    valuation_snapshots_table,
)
from backend.persistence.jobs import JobStore, get_job_store, set_job_store
from backend.persistence.leaderboard import build_leaderboard
from backend.persistence.qpu_budget import (
    QpuBudgetStore,
    get_qpu_budget_store,
    set_qpu_budget_store,
)
from backend.solvers.types import ProviderProvenance


def _config(name: str) -> AgentConfig:
    return AgentConfig(
        name=name,
        handle=name.lower(),
        email=f"{name.lower()}@example.com",
        sliders=SliderValues(rebalanceFrequency=50, riskPreference=50, maxPositionSize=50),
        assets=["BTC", "ETH"],
    )


def test_create_and_get_roundtrip():
    store = get_agent_store()
    record = store.create(_config("Alice"), bankroll=10_000.0)
    assert store.get(record.id) is record
    assert record.total == 10_000.0
    assert record.to_config().assets == ["BTC", "ETH"]
    assert record.to_config().email == "alice@example.com"
    assert store.get("missing") is None


def test_apply_solve_updates_holdings_and_count():
    store = get_agent_store()
    record = store.create(_config("Bob"), bankroll=10_000.0)
    store.apply_solve(record.id, {"BTC": 0.1}, total=11_000.0, provider_type="QPU")
    updated = store.get(record.id)
    assert updated.holdings_units == {"BTC": 0.1}
    assert updated.pl_usd == pytest.approx(1_000.0)
    assert updated.jobs_solved == 1
    assert updated.primary_provider == "QPU"
    assert updated.last_solved_at is not None
    assert updated.next_rebalance_at is not None
    assert updated.rebalance_interval_hours == 4
    assert datetime.fromisoformat(updated.next_rebalance_at) > datetime.fromisoformat(
        updated.last_solved_at
    )


def test_apply_solve_with_rebalance_off_has_no_next_schedule():
    store = get_agent_store()
    config_in = _config("Off").model_copy(
        update={
            "sliders": SliderValues(
                rebalanceFrequency=0,
                riskPreference=50,
                maxPositionSize=50,
            )
        }
    )
    record = store.create(config_in, bankroll=10_000.0)
    store.apply_solve(record.id, {"BTC": 0.1}, total=10_000.0, provider_type="CPU")

    updated = store.get(record.id)
    assert updated.last_solved_at is not None
    assert updated.next_rebalance_at is None
    assert updated.rebalance_interval_hours is None


def test_create_initializes_last_update_email_at_to_created_at():
    store = AgentStore()
    record = store.create(_config("Mark"), bankroll=10_000.0)
    assert record.last_update_email_at == record.created_at
    assert record.created_at  # non-empty ISO string


def test_mark_update_email_sent_advances_timestamp():
    store = AgentStore()
    record = store.create(_config("Mark"), bankroll=10_000.0)
    store.mark_update_email_sent(record.id, "2026-06-23T12:00:00+00:00")
    assert store.get(record.id).last_update_email_at == "2026-06-23T12:00:00+00:00"


def test_create_rejects_duplicate_email_case_insensitive():
    store = AgentStore()
    store.create(_config("Ann"), bankroll=10_000.0)  # ann@example.com
    dup = _config("Bob").model_copy(update={"email": "ANN@example.com"})
    with pytest.raises(EmailAlreadyRegistered):
        store.create(dup, bankroll=10_000.0)


def test_create_allows_repeated_null_email():
    store = AgentStore()
    store.create(_config("Ann").model_copy(update={"email": None}), bankroll=10_000.0)
    store.create(_config("Bob").model_copy(update={"email": None}), bankroll=10_000.0)
    assert len(store.all()) == 2


def test_db_store_rejects_duplicate_email(tmp_path):
    url = f"sqlite:///{tmp_path / 'dupemail.db'}"
    store = DbAgentStore(url, environment="local", allow_reset=True)
    store.create(_config("Ann"), bankroll=10_000.0)
    dup = _config("Bob").model_copy(update={"email": "ann@example.com"})
    with pytest.raises(EmailAlreadyRegistered):
        store.create(dup, bankroll=10_000.0)


def test_db_store_round_trips_last_update_email_at(tmp_path):
    url = f"sqlite:///{tmp_path / 'email_throttle.db'}"
    store = DbAgentStore(url, environment="local", allow_reset=True)
    record = store.create(_config("Mark"), bankroll=10_000.0)
    store.mark_update_email_sent(record.id, "2026-06-23T09:00:00+00:00")

    reloaded = DbAgentStore(url, environment="local", allow_reset=True)
    assert reloaded.get(record.id).last_update_email_at == "2026-06-23T09:00:00+00:00"


def test_leaderboard_ranks_by_total_descending():
    store = get_agent_store()
    low = store.create(_config("Low"), bankroll=10_000.0)
    high = store.create(_config("High"), bankroll=10_000.0)
    store.set_valuation(low.id, AgentUpdate(plUSD=-500.0, plPct=-5.0, total=9_500.0))
    store.set_valuation(high.id, AgentUpdate(plUSD=2_000.0, plPct=20.0, total=12_000.0))

    board = build_leaderboard(store)
    assert [e.agent_id for e in board] == [high.id, low.id]
    assert board[0].rank == 1


def test_in_memory_valuation_history_includes_sampled_and_current_points():
    store = get_agent_store()
    agent = store.create(_config("Hist"), bankroll=10_000.0)
    first = AgentUpdate(
        plUSD=100.0,
        plPct=1.0,
        total=10_100.0,
        asOf="2026-06-17T12:00:00Z",
        holdings=[],
    )
    current = AgentUpdate(
        plUSD=140.0,
        plPct=1.4,
        total=10_140.0,
        asOf="2026-06-17T12:01:00Z",
        holdings=[],
    )

    store.record_valuation_snapshots({agent.id: first})
    store.set_valuation(agent.id, current)

    history = store.valuation_history(agent.id)
    assert [point.total for point in history] == [10_100.0, 10_140.0]
    assert history[-1].as_of == "2026-06-17T12:01:00Z"


def test_db_create_removes_in_memory_orphan_when_db_write_fails(tmp_path):
    # A non-IntegrityError DB failure (e.g. the database is down) during create must NOT leave an
    # unpersisted record in the in-memory hot path — the write-through invariant stays consistent.
    url = f"sqlite:///{tmp_path / 'fail.db'}"
    store = DbAgentStore(url, environment="local", allow_reset=True)

    class _BoomEngine:
        def begin(self):
            raise RuntimeError("database is down")

    store._engine = _BoomEngine()
    with pytest.raises(RuntimeError, match="database is down"):
        store.create(_config("Orphan"), bankroll=10_000.0)
    assert store._agents == {}  # no orphan left behind


def test_db_agent_store_hydrates_agents_and_holdings(tmp_path):
    url = f"sqlite:///{tmp_path / 'agents.db'}"
    store = DbAgentStore(url, environment="local", allow_reset=True)
    config_in = _config("Dora").model_copy(
        update={"updates_opt_in": True, "update_frequency": "hourly"}
    )
    record = store.create(config_in, bankroll=10_000.0)
    store.update_assets(record.id, ["BTC", "ETH", "SOL"])
    store.update_sliders(
        record.id,
        SliderValues(rebalanceFrequency=100, riskPreference=20, maxPositionSize=65),
    )
    store.apply_solve(record.id, {"BTC": 0.25, "ETH": 1.5}, total=10_500.0, provider_type="CPU")

    reloaded = DbAgentStore(url, environment="local", allow_reset=True)
    got = reloaded.get(record.id)
    assert got is not None
    assert got.assets == ["BTC", "ETH", "SOL"]
    assert got.sliders.risk_preference == 20
    assert got.holdings_units == {"BTC": 0.25, "ETH": 1.5}
    assert got.total == 10_500.0
    assert got.jobs_solved == 1
    assert got.next_rebalance_at == record.next_rebalance_at
    assert got.rebalance_interval_hours == 0.5
    assert got.updates_opt_in is True
    assert got.update_frequency == "hourly"
    assert got.to_config().update_frequency == "hourly"


def test_db_job_store_records_jobs_and_solve_snapshots(tmp_path):
    url = f"sqlite:///{tmp_path / 'jobs.db'}"
    agents = DbAgentStore(url, environment="local", allow_reset=True)
    jobs = DbJobStore(url, environment="local", allow_reset=True)
    agent = agents.create(_config("Eve"), bankroll=10_000.0)
    provenance = ProviderProvenance(
        provider="sa",
        provider_role="CPU",
        q_hash="a" * 64,
        deadline_s=3.0,
        solve_time_s=0.12,
        feasible=True,
    )

    job = jobs.record(agent.id, provenance)
    jobs.record_solve_snapshot(
        job_id=job.id,
        agent_id=agent.id,
        sliders=_config("Eve").sliders.model_dump(by_alias=True),
        assets=["BTC", "ETH"],
        portfolio=[{"ticker": "BTC", "pct": 50.0, "usd": 5_000.0}],
        holdings_units={"BTC": 0.1},
        solver_results=[{"provider": "sa", "feasible": True}],
        winner_provider="sa",
    )

    reloaded = DbJobStore(url, environment="local", allow_reset=True)
    assert reloaded.get(job.id) is not None
    assert reloaded.get(job.id).q_hash == "a" * 64
    snapshots = reloaded.solve_snapshots()
    assert len(snapshots) == 1
    assert snapshots[0]["job_id"] == job.id
    assert snapshots[0]["winner_provider"] == "sa"
    assert snapshots[0]["assets"] == ["BTC", "ETH"]

    with jobs.engine.begin() as conn:
        rows = conn.execute(solve_snapshots_table.select()).mappings().all()
    assert rows[0]["winner_provider"] == "sa"
    assert rows[0]["assets"] == ["BTC", "ETH"]


def test_db_job_store_replaces_a_late_solver_result(tmp_path):
    url = f"sqlite:///{tmp_path / 'late.db'}"
    agents = DbAgentStore(url, environment="local", allow_reset=True)
    jobs = DbJobStore(url, environment="local", allow_reset=True)
    agent = agents.create(_config("Eve"), bankroll=10_000.0)
    job = jobs.record(
        agent.id,
        ProviderProvenance(
            provider="sa",
            provider_role="CPU",
            q_hash="a" * 64,
            deadline_s=3.0,
            solve_time_s=0.12,
            feasible=True,
        ),
    )
    jobs.record_solve_snapshot(
        job_id=job.id,
        agent_id=agent.id,
        sliders=_config("Eve").sliders.model_dump(by_alias=True),
        assets=["BTC", "ETH"],
        portfolio=[{"ticker": "BTC", "pct": 50.0, "usd": 5_000.0}],
        holdings_units={"BTC": 0.1},
        solver_results=[
            {"provider": "sa", "status": "winner"},
            {"provider": "xquad-quip", "status": "pending", "orderId": None},
        ],
        winner_provider="sa",
    )

    jobs.update_solver_result(
        job.id, {"provider": "xquad-quip", "status": "feasible", "orderId": "92"}
    )

    reloaded = DbJobStore(url, environment="local", allow_reset=True)
    assert reloaded.solve_snapshots()[0]["solver_results"] == [
        {"provider": "sa", "status": "winner"},
        {"provider": "xquad-quip", "status": "feasible", "orderId": "92"},
    ]
    with pytest.raises(KeyError):
        jobs.update_solver_result(job.id, {"provider": "dwave", "status": "feasible"})
    with pytest.raises(KeyError):
        jobs.update_solver_result("missing", {"provider": "xquad-quip"})


def test_db_job_store_finds_the_newest_snapshot_after_reload(tmp_path):
    url = f"sqlite:///{tmp_path / 'latest.db'}"
    agents = DbAgentStore(url, environment="local", allow_reset=True)
    jobs = DbJobStore(url, environment="local", allow_reset=True)
    eve = agents.create(_config("Eve"), bankroll=10_000.0)
    bob = agents.create(_config("Bob"), bankroll=10_000.0)
    assert jobs.latest_solve_snapshot(eve.id) is None

    def solve(agent_id: str, ticker: str) -> str:
        job = jobs.record(
            agent_id,
            ProviderProvenance(
                provider="sa",
                provider_role="CPU",
                q_hash="a" * 64,
                deadline_s=3.0,
                solve_time_s=0.12,
                feasible=True,
            ),
        )
        jobs.record_solve_snapshot(
            job_id=job.id,
            agent_id=agent_id,
            sliders=_config("Eve").sliders.model_dump(by_alias=True),
            assets=[ticker],
            portfolio=[{"ticker": ticker, "pct": 100.0, "usd": 10_000.0}],
            holdings_units={ticker: 1.0},
            solver_results=[{"provider": "sa", "status": "winner"}],
            winner_provider="sa",
        )
        return job.id

    solve(eve.id, "BTC")
    newest = solve(eve.id, "ETH")
    solve(bob.id, "SOL")

    reloaded = DbJobStore(url, environment="local", allow_reset=True)
    latest = reloaded.latest_solve_snapshot(eve.id)
    assert latest["job_id"] == newest
    assert latest["assets"] == ["ETH"]
    # The copy's rows are its own: a late result replacing a row does not reach it.
    reloaded.update_solver_result(newest, {"provider": "sa", "status": "feasible"})
    assert latest["solver_results"] == [{"provider": "sa", "status": "winner"}]


def test_db_job_store_fails_results_left_pending(tmp_path):
    url = f"sqlite:///{tmp_path / 'stale.db'}"
    agents = DbAgentStore(url, environment="local", allow_reset=True)
    jobs = DbJobStore(url, environment="local", allow_reset=True)
    agent = agents.create(_config("Eve"), bankroll=10_000.0)
    job = jobs.record(
        agent.id,
        ProviderProvenance(
            provider="sa",
            provider_role="CPU",
            q_hash="a" * 64,
            deadline_s=3.0,
            solve_time_s=0.12,
            feasible=True,
        ),
    )
    jobs.record_solve_snapshot(
        job_id=job.id,
        agent_id=agent.id,
        sliders=_config("Eve").sliders.model_dump(by_alias=True),
        assets=["BTC"],
        portfolio=[],
        holdings_units={},
        solver_results=[
            {"provider": "sa", "status": "winner"},
            {"provider": "xquad-quip", "status": "pending", "error": None},
        ],
        winner_provider="sa",
    )

    changed = jobs.fail_pending_results("restarted")

    assert list(changed) == [job.id]
    reloaded = DbJobStore(url, environment="local", allow_reset=True)
    assert reloaded.solve_snapshots()[0]["solver_results"] == [
        {"provider": "sa", "status": "winner"},
        {"provider": "xquad-quip", "status": "failed", "error": "restarted"},
    ]
    assert reloaded.fail_pending_results("restarted") == {}


def test_db_agent_store_records_sampled_valuation_snapshots(tmp_path):
    url = f"sqlite:///{tmp_path / 'valuations.db'}"
    store = DbAgentStore(url, environment="local", allow_reset=True)
    agent = store.create(_config("Val"), bankroll=10_000.0)
    update = AgentUpdate(
        plUSD=100.0,
        plPct=1.0,
        total=10_100.0,
        asOf="2026-06-17T12:00:00Z",
        stale=True,
        holdings=[],
    )

    store.record_valuation_snapshots({agent.id: update})

    with store.engine.begin() as conn:
        rows = conn.execute(valuation_snapshots_table.select()).mappings().all()
    assert rows[0]["agent_id"] == agent.id
    assert rows[0]["total"] == 10_100.0
    assert rows[0]["stale"] is True


def test_db_agent_store_records_a_snapshot_batch_in_one_transaction(tmp_path):
    from sqlalchemy import event

    url = f"sqlite:///{tmp_path / 'valuation_batch.db'}"
    store = DbAgentStore(url, environment="local", allow_reset=True)
    first = store.create(_config("First"), bankroll=10_000.0)
    second = store.create(_config("Second"), bankroll=10_000.0)
    commits: list[object] = []
    event.listen(store.engine, "commit", commits.append)

    store.record_valuation_snapshots(
        {
            first.id: AgentUpdate(plUSD=100.0, plPct=1.0, total=10_100.0, holdings=[]),
            second.id: AgentUpdate(plUSD=-50.0, plPct=-0.5, total=9_950.0, holdings=[]),
        }
    )
    store.record_valuation_snapshots({})

    assert len(commits) == 1
    with store.engine.begin() as conn:
        rows = conn.execute(valuation_snapshots_table.select()).mappings().all()
    assert {row["agent_id"]: row["total"] for row in rows} == {
        first.id: 10_100.0,
        second.id: 9_950.0,
    }
    assert [p.total for p in store.valuation_history(first.id, limit=10)] == [10_100.0]


def test_db_agent_store_keeps_memory_unchanged_when_the_batch_write_fails(tmp_path):
    url = f"sqlite:///{tmp_path / 'valuation_fail.db'}"
    store = DbAgentStore(url, environment="local", allow_reset=True)
    agent = store.create(_config("Fail"), bankroll=10_000.0)
    valuation_snapshots_table.drop(store.engine)

    update = AgentUpdate(plUSD=100.0, plPct=1.0, total=10_100.0, holdings=[])
    with pytest.raises(Exception):  # noqa: B017 — any DB error
        store.record_valuation_snapshots({agent.id: update})

    assert store._valuation_history.get(agent.id) is None


def test_db_agent_store_reads_valuation_history_with_current_tail(tmp_path):
    url = f"sqlite:///{tmp_path / 'valuation_history.db'}"
    store = DbAgentStore(url, environment="local", allow_reset=True)
    agent = store.create(_config("Tail"), bankroll=10_000.0)
    sampled = AgentUpdate(
        plUSD=100.0,
        plPct=1.0,
        total=10_100.0,
        asOf="2026-06-17T12:00:00Z",
        holdings=[],
    )
    current = AgentUpdate(
        plUSD=175.0,
        plPct=1.75,
        total=10_175.0,
        asOf="2026-06-17T12:01:00Z",
        holdings=[],
    )

    store.record_valuation_snapshots({agent.id: sampled})
    store.set_valuation(agent.id, current)

    history = store.valuation_history(agent.id, limit=10)
    assert [point.total for point in history] == [10_100.0, 10_175.0]
    assert history[-1].pl_pct == pytest.approx(1.75)

    reloaded = DbAgentStore(url, environment="local", allow_reset=True)
    assert [point.total for point in reloaded.valuation_history(agent.id, limit=10)] == [10_100.0]


def test_database_url_selects_db_stores(monkeypatch, tmp_path):
    url = f"sqlite:///{tmp_path / 'selected.db'}"
    set_agent_store(None)
    set_job_store(None)
    set_qpu_budget_store(None)
    monkeypatch.setattr(config, "DATABASE_URL", url)
    monkeypatch.setattr(config, "APP_ENV", "local")

    assert isinstance(get_agent_store(), DbAgentStore)
    assert isinstance(get_job_store(), DbJobStore)
    assert isinstance(get_qpu_budget_store(), DbQpuBudgetStore)


def test_store_overrides_force_in_memory_even_with_database_url(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATABASE_URL", f"sqlite:///{tmp_path / 'unused.db'}")
    set_agent_store(AgentStore())
    set_job_store(JobStore())
    set_qpu_budget_store(QpuBudgetStore())

    assert isinstance(get_agent_store(), AgentStore)
    assert not isinstance(get_agent_store(), DbAgentStore)
    assert isinstance(get_job_store(), JobStore)
    assert not isinstance(get_job_store(), DbJobStore)
    assert isinstance(get_qpu_budget_store(), QpuBudgetStore)
    assert not isinstance(get_qpu_budget_store(), DbQpuBudgetStore)
