# Backend DAG - System Dataflow

This is the current backend shape for the QTW 2026 trading game: kiosk signup,
phone retunes, live mark-to-market updates, scheduled rebalances, persistence,
and the solver race.

## Current Status

- FastAPI is the long-lived backend process. It owns HTTP routes, websocket
  routes, the in-process event bus, the MTM loop, and the scheduled rebalance
  loop.
- `DATABASE_URL` selects SQL-backed stores for Supabase/Postgres. When unset,
  the same store interfaces use in-memory dictionaries for local/offline work.
- `MARKET_DATA_SOURCE` defaults to `assets-api`; `synthetic` remains available
  for tests and offline demos.
- D-Wave joins the race only when `DWAVE_API_TOKEN` is set. Gurobi should stay
  out of the production race with `GUROBI_IN_RACE=0`.
- Scheduled rebalances are implemented. They call the same optimization path as
  manual retunes, so they are QPU-capable when D-Wave is configured.
- Per-agent QPU budgeting is implemented: 8 QPU-admitted solves per rolling
  10 minutes, shared by first solve, manual retune, and scheduled rebalance.
- TV views now consume live backend data for leaderboard rows, valuation
  history, and QPU-vs-CPU winner share instead of hardcoded demo stats.
- The backend Docker image build and GitLab deploy scaffold are implemented.
  Droplet provisioning remains pending. Resend (HTTPS) email is wired for opt-in
  signup recap emails when RESEND_API_KEY is set.

## High-Level DAG

```mermaid
flowchart TB
    %% ===== Frontend =====
    subgraph FE["Frontend MVP"]
        K["Kiosk SignUp<br/>/kiosk"]
        W["Kiosk Welcome<br/>/kiosk/welcome"]
        P["Phone Profile<br/>/p/:agentId"]
        TV["TV views<br/>leaderboard + events"]
    end

    %% ===== API =====
    subgraph API["FastAPI HTTP / WS"]
        A1["POST /agents<br/>create agent + QR URL"]
        A2["GET /agents/:id<br/>load profile config"]
        A3["POST /agents/:id/optimize<br/>first solve, retune, scheduled solve"]
        A4["GET /leaderboard"]
        A5["GET /routing-stats<br/>QPU vs CPU solve winners"]
        A6["GET /agents/:id/valuation-history<br/>sampled P&L chart history"]
        WS1["WS /agents/:id<br/>live valuation"]
        WS2["WS /tv/events<br/>new-agent/rank events"]
    end

    %% ===== Orchestration =====
    subgraph ORCH["Orchestration"]
        JOB["job.py<br/>build problem -> race -> allocate -> persist"]
        QBUD["qpu_budget.py<br/>3 QPU admissions / 10 min / agent"]
        MTM["scheduler.py<br/>MTM loop every MTM_TICK_S"]
        REB["scheduler.py<br/>scheduled rebalance check"]
    end

    %% ===== Domain =====
    subgraph FIN["Financial Domain"]
        SL["slider_map.py<br/>sliders -> gamma, caps, cadence"]
        ER["expected_return.py<br/>mu from real returns"]
        CV["covariance.py<br/>Sigma from pairwise real overlap"]
        QP["PortfolioProblem<br/>mean-variance box QP"]
        ENC["qubo_encoder.py<br/>QP -> QUBO for SA/D-Wave"]
        DEC["qubo_decoder.py<br/>bitstrings -> weights"]
        PNL["pnl.py<br/>holdings x spot -> AgentUpdate"]
        BASKET["basket.py<br/>28-asset universe"]
    end

    %% ===== Market data =====
    subgraph DATA["Market Data"]
        SRC["prices/source.py<br/>assets-api or synthetic"]
        ASSETS[/"assets-api<br/>spot + hourly history"/]
    end

    %% ===== Solvers =====
    subgraph SOLV["Solver Race"]
        RTR["router.py<br/>parallel providers; fastest feasible solve/access time wins"]
        GU["Gurobi<br/>continuous QP; dev/oracle"]
        SA["Simulated Annealing<br/>QUBO on CPU"]
        DW["D-Wave Advantage<br/>QUBO on QPU with DWAVE_API_TOKEN"]
        FEAS["feasibility.py<br/>sum + box gate"]
    end

    %% ===== Persistence =====
    subgraph PERS["Persistence"]
        AG["AgentStore / DbAgentStore<br/>config, basket, holdings, valuation"]
        JBS["JobStore / DbJobStore<br/>winner audit + solve snapshots"]
        QBS["QpuBudgetStore / DbQpuBudgetStore<br/>QPU admission events"]
        VS["valuation_snapshots<br/>sampled analytics history"]
        LB["leaderboard.py<br/>rank from current agent totals"]
    end

    %% ===== Events =====
    subgraph EV["Events"]
        BUS["bus.py<br/>in-process pub/sub"]
    end

    K --> A1
    K --> A3
    W --> A2
    W --> WS1
    P --> A2
    P --> A3
    P --> WS1
    TV --> A4
    TV --> A5
    TV --> A6
    TV --> WS2

    A1 --> AG
    A1 --> BUS
    A2 -.-> AG
    A3 --> JOB
    A4 -.-> LB
    A5 -.-> JBS
    A6 -.-> VS

    JOB --> SL
    JOB --> BASKET
    JOB --> SRC
    SRC -.-> ASSETS
    SRC --> ER
    SRC --> CV
    ER --> QP
    CV --> QP
    SL --> QP
    QP --> QBUD
    QBUD --> RTR
    QP --> ENC
    ENC --> RTR
    RTR --> GU
    RTR --> SA
    RTR --> DW
    GU --> FEAS
    SA --> FEAS
    DW --> FEAS
    FEAS --> DEC
    DEC --> JOB

    JOB --> AG
    JOB --> JBS
    JOB --> QBS
    JOB --> BUS
    JOB --> A3

    MTM -.-> AG
    MTM --> SRC
    MTM --> PNL
    PNL --> AG
    PNL --> VS
    PNL --> LB
    PNL --> BUS

    REB -.-> AG
    REB --> JOB

    BUS --> WS1
    BUS --> WS2

    classDef external fill:#fff4e6,stroke:#cc8800,color:#5c3d00
    classDef storage fill:#e6f2ff,stroke:#0066cc,color:#0d2b52
    classDef solver fill:#f0e6ff,stroke:#6600cc,color:#2a0a52

    class ASSETS external
    class AG,JBS,QBS,VS,LB storage
    class GU,SA,DW,RTR solver
```

## Main Flows

### 1. Create Agent

`POST /agents` validates the selected basket, stores the agent config, and
returns:

- `agentId`
- `qrUrl`, built from `QR_BASE_URL/p/{agentId}`
- starting bankroll

No solve happens here. The kiosk calls optimize after creation.

### 2. First Solve / Manual Retune

`POST /agents/:id/optimize` runs the full optimization pipeline.

1. Load the agent from `AgentStore`.
2. Validate the candidate sliders/basket without persisting them yet.
3. Fetch hourly returns from the configured market data source.
4. Estimate expected returns and covariance from real returns only.
5. Build the mean-variance problem:

   minimize: gamma over 2 times portfolio variance minus expected return

   subject to: weights sum to 1, and every selected asset stays between
   `w_min` and `w_max`

6. If D-Wave is configured, reserve one QPU admission for the agent.
   - Manual over-budget requests return 429 + `Retry-After`.
   - The request does not persist changed sliders/assets when rejected.
7. Race providers:
   - Gurobi solves the continuous QP when enabled.
   - Simulated annealing solves the QUBO on CPU.
   - D-Wave solves the same QUBO on QPU when `DWAVE_API_TOKEN` is set.
8. Keep all provider results for display/audit.
9. Pick the feasible result with the lowest reported solve/access time.
10. Persist accepted slider/basket changes.
11. Liquidate the previous basket at spot and allocate the full value into the
   winning weights.
12. Persist holdings, solve metadata, solve snapshots, and rebalance timestamps.
13. Publish an immediate `AgentUpdate` over the per-agent websocket.

Current code treats every solve as a fresh allocation. There is no turnover
penalty and no transaction fee in the live path.

### 3. Scheduled Rebalance

`run_scheduled_rebalance_loop` checks active agents every
`REBALANCE_CHECK_TICK_S`.

- Active means the agent has holdings from at least one prior solve.
- If `next_rebalance_at` is missing on a hydrated active agent, the backend
  initializes it from the current slider cadence.
- When due, the loop calls `run_optimization` with the existing sliders and
  basket.
- Because it uses the normal optimization path, scheduled/background rebalances
  are QPU-capable when D-Wave is configured.
- If the shared per-agent QPU budget is exhausted, the loop defers
  `next_rebalance_at` to the next budget opening instead of running CPU-only.
- Failures are logged and retried after `REBALANCE_RETRY_BACKOFF_S`.

This loop is separate from MTM so a solve does not block valuation pushes.

### 4. Mark-To-Market

`run_mtm_loop` runs every `MTM_TICK_S` seconds. The default is 10s, matching
assets-api's default `SPOT_INTERVAL=10s`.

1. Collect all tickers currently held by active agents.
2. Fetch one spot snapshot for that ticker set, in a worker thread.
3. Revalue each agent's units against spot.
4. Update the in-memory hot path with `set_valuation`.
5. Publish an `AgentUpdate` over websocket.
6. Persist the sampled analytics rows that are due, one per agent every
   `VALUATION_SNAPSHOT_INTERVAL_S`, as one batch in a worker thread when
   SQL-backed stores are enabled. A failed batch is retried on the next tick.

The server runs one event loop, so the spot fetch and the batch write stay off
it: blocking I/O there would hold every request until it returned.

The frequent MTM path does not write every tick to Postgres. Durable valuation
history is sampled for analytics. The TV spotlight chart reads this sampled
history through `GET /agents/:id/valuation-history` and appends the current
hot-path valuation when available.

### 5. TV Leaderboard And Routing Stats

The booth TV polls lightweight HTTP routes:

- `GET /leaderboard` ranks agents from current agent totals.
- `GET /routing-stats` counts recorded winning jobs by provider role:
  QPU wins, CPU wins, and provider breakdown.
- `GET /agents/:id/valuation-history` returns sampled valuation points for the
  selected spotlight agent.

In in-memory mode, routing stats and valuation history only cover work since
the current backend process started. With `DATABASE_URL` set, the DB stores load
persisted agents/jobs on startup and the TV reflects the configured `APP_ENV`
working set.

## Solver Race Semantics

The race does not stop at the first feasible response anymore. The router
collects finished provider results until the overall deadline, marks infeasible
and failed providers, and then chooses the feasible solution with the lowest
reported solve/access time.

Important details:

- D-Wave's displayed time is QPU access time, not network round-trip.
- Gurobi should be disabled in production with `GUROBI_IN_RACE=0`.
- The legacy `vsClassical` field remains for older clients, but the frontend now
  renders the ranked `solverResults` list and percentage margin.
- If no provider returns a feasible solution before the deadline, the API returns
  `503`.

## Persistence Semantics

The code uses store interfaces everywhere:

- `AgentStore` / `DbAgentStore`
- `JobStore` / `DbJobStore`

Selection is environment-driven:

- `DATABASE_URL` unset: in-memory store.
- `DATABASE_URL` set: SQL-backed store, usually Supabase/Postgres.

`DbAgentStore` subclasses the in-memory store. On startup it loads the working
set from the database into memory. Human-paced operations write through to SQL:

- create agent
- update sliders
- update basket
- apply solve
- initialize missing rebalance timestamps

MTM valuations update the in-memory working set every tick. Durable valuation
snapshots are sampled separately.

## Runtime Boundaries

- Frontend env (`VITE_API_BASE`, optional `VITE_WS_BASE`) belongs in Netlify.
- Backend env (`DATABASE_URL`, `ASSETS_API_BASE_URL`, `DWAVE_API_TOKEN`,
  `QR_BASE_URL`, the Resend API key) belongs only on the backend host/container,
  normally `/opt/qtw/backend.env` on the droplet.
- Supabase hosts Postgres only; the browser never connects to the database.
- assets-api owns provider fallback, rate-limit protection, quote freshness, and
  history/spot caching.
- QTW backend owns agent state, solver dispatch, MTM, scheduled rebalances,
  leaderboard, and websocket pushes.

## Single-Worker Constraint

The current event bus and schedulers are in-process. Run one Uvicorn worker for
the first production deployment:

```bash
uvicorn backend.api.app:app --host 0.0.0.0 --port 8000 --workers 1
```

Multiple backend workers would need an external event bus and scheduler
coordination, such as Redis pub/sub plus a distributed lock, or Postgres
LISTEN/NOTIFY plus advisory locks.

## Still Missing

- Recurring result emails: Resend is wired for the initial opt-in signup confirmation,
  but hourly/daily scheduled email delivery still needs a cadence-safe scheduler
  pass.
- Droplet rollout: GitLab CI can build/push/deploy the backend image, but the
  droplet, DNS, `/opt/qtw/backend.env`, and CI deploy variables still need to be
  provisioned before the first live deploy.
- Global QPU budget operations: per-agent admission is implemented; aggregate
  booth-wide QPU millisecond metering is still optional future work.
- assets-api spot freshness operations: QTW consumes the spot contract; further
  provider-specific cadence/rate-limit tuning belongs in `../assets-api`.
