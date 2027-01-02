# Horae

An eventing engine that turns event streams into tested beliefs about a system.
`design.md` is the design and says which milestones are built. `README.md` is a short
overview for a newcomer; the detail is in the guides under `docs/`.

## Commands

```sh
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest                     # all tests, about 35 seconds
.venv/bin/ruff check . && .venv/bin/ruff format .
HORAE_AUTH_DISABLED=1 .venv/bin/horae serve
```

CI runs lint, tests on Python 3.11 to 3.13, and a build and smoke test of the image,
on every pull request and on `main`. Changes go in by pull request to `main`.

## Layout

- `src/horae/api/` – the HTTP API, the only way in or out besides syslog.
- `src/horae/access.py` – tokens, their roles and sites, and the role each route needs.
- `src/horae/store/` – DuckDB for events, SQLite for everything else.
- `src/horae/ingest/`, `normalize.py`, `pipeline.py` – ingest and log templates.
- `src/horae/series.py`, `forecast/`, `detect.py`, `replay.py` – detection.
- `src/horae/place.py` – placing: the role of every series, from packs, the shape of
  its history, or a person (`design.md` 4.10, step 1).
- `src/horae/rates.py` – a drain or a fill judged on its daily rate, and the time to its
  limit (`design.md` 4.10, step 2). It reports and opens no anomaly.
- `src/horae/heartbeat.py` – a series gone quiet for longer than its own history of
  gaps makes ordinary (`design.md` 4.10, step 2). It reports and opens no anomaly.
- `src/horae/group.py` – anomalies that begin together under one part of the structure
  (a device, a room, a connector, the site), reported as one event on that part
  (`design.md` 4.10, step 4). It reports and opens no question.
- `src/horae/settle.py` – how a question ends: explained, expected, coincidence or
  unanswerable (`design.md` 4.10, step 3). It reads the hypotheses' standing and never
  sets it.
- `src/horae/signals.py`, `belief/` – hypotheses and their Bayesian comparison.
- `src/horae/propose.py`, `llm.py` – candidate causes, statistical and from an LLM.
- `src/horae/agentwork.py` – what each call of the LLM was and used, what came of it
  (the `agent-work` feed), and the earlier decisions a role is shown
  (`docs/feeds.md`). No free text goes in the feed, and a series is named by a digest.
- `src/horae/evals/` – evaluation cases for the LLM's three roles and their scorer
  (`docs/evals.md`). A run calls the LLM and is started by a person: never add one to
  CI or a schedule. `draft.py` drafts a `placing` case from a role a person corrected,
  also only when a person asks; `casedraft.py` is the family's kit, copied whole from
  Pallas and not edited here.
- `src/horae/decide.py`, `packs/` – recommendations, and what may be recommended.
- `src/horae/objectives.py` – limits, service-level objectives and budgets, their
  standing, and how recommendations are weighed against them.
- `src/horae/act.py` – approved plans, the actions a client carries out, and the audit log.
- `src/horae/operations.py`, `connectors.py` – the operations a connector can be asked
  for with their undo, and what each connector has registered it can do.
- `kit/` – `horae-kit`, a separate package for building connectors. It depends only on
  `httpx` and imports nothing from `horae`. It also holds `horae-mcp`
  (`mcp_server.py`), the MCP server for agents, behind the `mcp` extra.
- `src/horae/world/` – world models (the fitted baseline and its backtest), the planner
  that searches schedules against objectives, and the service that keeps them per site.
- `src/horae/choose/` – the learned decision model: a System One client (Clef, Jev), the
  decision log, and the gate that decides whether it has earned a say.
- `src/horae/worker/` – the model server for the GPU machine: TimesFM forecasts. It
  keeps nothing about any site between requests.

## Rules

- Horae explains anomalies and projects what can go wrong next. The schedule planner
  (`world/plan.py`), the learned decision model (`choose/`) and approved actions
  (`act.py`) are frozen: keep them working and tested, and add nothing to them
  (`design.md` 2.1). The proposed direction is the ecosystem model (`design.md` 4.10).
- No Home Assistant code or dependency here. It talks to Horae through the API, and
  its integration is built elsewhere from `docs/connectors/home-assistant.md`.
- Horae never touches the system it watches and holds no credentials for it. It may
  only recommend what a domain pack declares as a lever, and may only ask a client to
  carry out a plan that a person has approved, on a lever marked actuated.
- Nothing vendor-specific goes in the core or in a pack. A system is linked by a
  connector that keeps the contract in `docs/connectors/README.md`; what is particular
  to it goes in that connector and its page.
- An action asks for an operation from `operations.py`, and an operation with no undo
  is never planned. Adding one means adding its undo, the contract's table and a test.
- Every action must be undoable: record the state before, and put it back on any
  failure, cancellation or halt. Every decision and action goes in the audit log.
- Objectives are ranked, never summed or converted into one another. A limit is not
  traded against anything. Objectives rank what may be recommended; they never
  permit an action that levers, approval and limits would not.
- Sites are kept apart by construction: one runtime and one set of stores per site,
  chosen by the token. Never add a path by which one site's data, or anything
  learned from it, reaches another.
- Every route that changes something needs an entry in `ROUTE_ROLES`. An agent's
  token is never given the approve role.
- Every MCP tool is one call to an API route, declared with `@tool(role, method,
  route)`. Never add a tool for a route that needs `approve`, for sending events, or
  for reporting a test. When a tool changes, update `docs/agents.md`.
- A world model predicts and never chooses. The model server stays stateless: it
  learns nothing from a request and keeps nothing about a site.
- A schedule is a recommendation like any other: it goes through `Actions.approve`,
  uses only pack-declared actuated levers, and ends with everything put back.
- The explicit rules decide. A learned decision model only chooses among options the
  rules allowed, never permits or approves, and orders anything only in `rank` mode
  while `choose/gate.py` says its record against people's own choices has earned it,
  and then only within one question and urgency tier.
- The LLM proposes and explains. It never computes a probability or decides that a
  hypothesis is true, and it is given no tools.
- A role the LLM proposes for a series is held to the history by `place.admitted`,
  is always provisional, and is outranked by a pack, the history and a person. Only
  "none" stands on its word alone, until the dependence model can test it.
- Evidence from watching is labelled observational. Only a deliberate test makes a
  hypothesis interventional.
- Never trust a size the sender states: syslog frames are capped at `MAX_FRAME` and
  request bodies at `HORAE_MAX_BODY_BYTES`. A value that has to be written into SQL is
  checked first; everything else is a query parameter.
- Store reads run off the event loop: a read route is a plain `def` (FastAPI runs it
  in a thread), or wraps the call in `asyncio.to_thread`. Reads use `MetaStore`'s
  per-thread read connections and never take the write lock.
- The core runs on a small machine without a GPU. Keep heavy work off the ingest path.
- All writes to the stores go through `Runtime.write`, which is a single thread.
- When behaviour changes, update the matching guide in `docs/`, the "as built" notes
  in `design.md`, and the connector contract or Home Assistant brief in the same change. Keep the README
  short: it says what Horae does and points to the guides.
- The diagram in `docs/images/` exists as a light and a dark SVG. Change both
  together, and keep it true when a stage or a kind of model changes.
- A statistical method is not done until a test shows it recovering a known answer
  from synthetic data, and its false-positive rate has been measured.
