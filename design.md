# Horae: design

Status: initial draft, 2026-11-29. Nothing is built yet; everything here is a proposal.

Horae is named after the Greek goddesses of the seasons and natural order. It is an
eventing engine that watches a system, works out what is normal, and explains
departures from it with hypotheses it can test.

## 1. Goal

Horae turns raw event streams into explained, tested beliefs about a system.

1. **Ingest** logs, metrics and sensor readings and normalize them into one event model.
2. **Correlate** events and series across time and across the system's topology.
3. **Hypothesize**: turn correlations into explicit, falsifiable claims
   ("X causes Y", "pattern P precedes failure F").
4. **Test** each hypothesis with Bayesian models, updating a posterior as evidence
   arrives from observation or from deliberate experiments.
5. **Decide** what to test, recommend or do next.

The core is domain-agnostic. Site reliability, security operations and environmental
management (such as HVAC efficiency) differ only in adapters, topology, priors and
allowed actions, which live in *domain packs*.

### Non-goals for the first version

- Replacing a log store or observability stack. Horae keeps what it needs to reason,
  not a full archive.
- High-volume production telemetry. The first target is thousands of events per second
  on one machine.
- Unsupervised action on the target system. See section 7.

## 2. Decisions so far

| Question | Decision |
|---|---|
| Autonomy | Staged. Advise first; the action interface is designed now so approved and then closed-loop actions can be added. |
| First domains | Two at once, to keep the core honest. Proposed pair: HVAC and SRE (open question 1). |
| Deployment | Single node, self-hosted, embedded storage. Must be able to grow later. |
| Time-series model | TimesFM, behind a forecaster interface. |
| Decision model | JEPA-style latent world model, behind a planner interface, with a simpler baseline first (section 6.3). |

## 3. Core concepts

| Concept | Meaning |
|---|---|
| **Event** | An immutable, timestamped record from a source: a log line, a state change, an alert. |
| **Series** | A numeric signal over time, either ingested directly or derived from events (for example, the rate of a log template). |
| **Entity** | A thing in the system: a service, host, user, zone, air handler. Events and series attach to entities. |
| **Topology** | A typed graph of entities and their relations (calls, feeds, contains, serves). |
| **Anomaly** | A span where a series or event pattern departs from its forecast distribution. |
| **Correlation** | A scored statistical relation between two signals, with lag and context. It is a candidate, not a belief. |
| **Hypothesis** | A falsifiable claim with a statistical form, a prior, and predictions that differ from its rivals. |
| **Evidence** | An observation or test result, with the likelihood it has under each competing hypothesis. |
| **Test** | A procedure that yields evidence: a query over history, a watch on future data, or an intervention. |
| **Action** | A change to the target system. Every intervention test is an action. |
| **Domain pack** | Adapters, entity types, topology source, priors, hypothesis templates and action catalogue for one domain. |

## 4. Architecture

```
 sources                  core pipeline                               outputs
┌──────────┐   ┌────────┐   ┌───────────┐   ┌────────┐   ┌───────────┐
│ OTLP     │   │        │   │ normalize │   │        │   │ detect    │
│ syslog   │──▶│ ingest │──▶│ + template│──▶│ store  │──▶│ anomalies │
│ MQTT     │   │        │   │ mining    │   │        │   │ (TimesFM) │
│ HA / BMS │   └────────┘   └───────────┘   └───┬────┘   └─────┬─────┘
└──────────┘                                    │              │
                                                ▼              ▼
┌──────────┐   ┌────────┐   ┌───────────┐   ┌────────────────────────┐
│ report   │   │ decide │   │ infer     │   │ correlate              │
│ notify   │◀──│(planner│◀──│ (Bayesian │◀──│ + propose hypotheses   │
│ act      │   │  /JEPA)│   │  engine)  │   │ (statistics, LLM)      │
└────┬─────┘   └───┬────┘   └─────▲─────┘   └────────────────────────┘
     │             │ tests        │ evidence
     │             └──────────────┘
     ▼
 target system (stage 2+ only), whose response returns as new events
```

Every stage reads from and writes to the store, so each can be run, replayed and
evaluated on its own. The loop from *decide* back to *infer* is the heart of the
system: the planner chooses the test expected to separate the live hypotheses best,
and the result updates their posteriors.

### 4.1 Ingest

- OpenTelemetry (OTLP) is the primary wire format for logs, metrics and traces.
- Adapters for syslog, MQTT, and Home Assistant or a building management system.
- Change events (deploys, config changes, setpoint changes, schedule changes) are
  first-class. In every domain they are the most common true cause, so losing them
  cripples the rest of the pipeline.

### 4.2 Normalize

- Structured headers (time, source, severity) are extracted first.
- Free-text logs go through a streaming template miner (the Drain algorithm). Each log
  becomes a template id plus parameters, and each template's rate becomes a series.
- Entity resolution maps source identifiers onto entities in the topology.

### 4.3 Store

Embedded and single-node:

- **Columnar store** (DuckDB over Parquet) for events and series.
- **Relational store** (SQLite) for entities, topology, hypotheses, evidence and the
  audit log.
- Raw events age out on a retention policy. Hypotheses and their evidence are kept.

The stores sit behind an interface so a later version can swap in ClickHouse and
Postgres without touching the pipeline.

### 4.4 Detect

- A forecaster predicts each series; an anomaly is an observation outside the
  predictive interval for long enough to matter.
- TimesFM gives zero-shot forecasts with quantiles, so a new series needs no training.
- Cheap seasonal baselines run alongside it. They are the fallback when no GPU is
  present and the benchmark TimesFM must beat to justify its cost.

### 4.5 Correlate and propose

Candidate generation is deliberately wide and cheap, because the inference stage is
what filters:

- Lagged cross-correlation and co-occurrence between anomalous signals.
- Topology proximity: signals on connected entities score higher.
- Proximity to change events.
- Causal discovery on the pre-anomaly window, restricted to the topology neighbourhood
  to keep it tractable.
- **LLM proposals.** The LLM sees the anomaly, nearby evidence, the topology and the
  domain pack's templates, and proposes hypotheses in a structured form.

A proposal is only admitted if it compiles to a testable statistical form (section 5.1).
An LLM claim that cannot be expressed that way is kept as a note, not a hypothesis.

### 4.6 Infer, decide, report

Covered in sections 5, 6 and 7.

## 5. Bayesian core

### 5.1 What a hypothesis is

A hypothesis record holds:

- **Claim**: structured, for example `cause(entity A, signal s1) -> effect(entity B, signal s2, lag 2-10 min)`.
- **Model**: the likelihood it assigns to data. Initially drawn from a small library:
  rate change, level shift, lagged dependence, threshold exceedance, and a Bayesian
  network fragment over topology nodes.
- **Prior**: from the domain pack's base rates, adjusted by topology and change proximity.
- **Rivals**: the hypotheses it competes with, always including a null ("coincidence")
  and a catch-all ("something not yet proposed").
- **Predictions**: what should be seen if it is true and its rivals are not. These are
  recorded *before* the test runs.

Lifecycle: `proposed -> registered -> testing -> supported | refuted | stale`.

### 5.2 Updating

- Posteriors are computed over a rival set, by model comparison, rather than for one
  hypothesis in isolation.
- Conjugate models are used where they fit, so most updates are closed-form and
  streaming. A probabilistic programming library (NumPyro or PyMC) handles the rest.
- Observational and interventional evidence are stored separately. Only interventions
  can move a claim from "associated with" to "causes", and reports say which it is.

### 5.3 Guarding against false discovery

Scanning thousands of signal pairs will always find something. Three defences:

1. Priors for automatically generated candidates shrink as the number of candidates
   scanned grows.
2. Evidence that generated a hypothesis is not reused to confirm it. Confirmation comes
   from held-out history or data after registration.
3. The catch-all rival keeps posteriors from summing to false certainty when every
   proposed explanation is poor.

### 5.4 Learning over time

Confirmed and refuted hypotheses feed back into the domain pack's priors and into the
topology (a confirmed dependency becomes an edge). This is how Horae gets better at a
particular site instead of starting cold every incident.

## 6. Model roles

Each model family sits behind a narrow interface, and each has a non-neural baseline.
A model earns its place by beating the baseline on the evaluation in section 9.

### 6.1 LLM

Used for: proposing hypotheses, mapping messy log text to entities, drafting test
plans from templates, and writing explanations for people.

Not used for: computing probabilities or deciding that a hypothesis is true. Published
LLM root-cause systems report hallucinated dependencies as the main failure, and the
remedy they converge on is grounding in a topology graph and tool-collected evidence.
Horae follows that: the LLM proposes, the Bayesian engine disposes.

### 6.2 Time-series model (TimesFM)

Used for: forecasting and anomaly detection, and for counterfactual baselines ("what
would energy use have been without this change"), which is how an intervention's
effect is measured.

### 6.3 Decision model (JEPA)

The planner answers "what should be tested or done next". It is built in two steps:

1. **Baseline: expected value of information.** For each available test, estimate how
   much it is expected to shift the posterior over the rival set, minus its cost and
   risk. Pick the best. This needs no learned model and is fully explainable.
2. **JEPA-style world model.** A latent model of system dynamics, trained on the
   site's history, predicts the outcome of candidate actions so the planner can roll
   plans forward. This is aimed at control problems such as HVAC scheduling.

The second step is research. JEPA has been applied to time series and to planning in
recent preprints, but not, as far as the initial search found, to operational
telemetry. The baseline is therefore a product requirement and JEPA is an experiment
run behind the same interface.

## 7. Autonomy stages

| Stage | Horae may | Requires |
|---|---|---|
| 1. Advise | Query history, watch future data, report and recommend. | Nothing beyond read access. |
| 2. Approved | Run intervention tests and remediations after a person approves each one. | Action catalogue, approval flow, audit log, rollback for every action. |
| 3. Closed loop | Act alone inside an envelope set per action type. | Stage 2 track record, hard limits, rate limits, automatic rollback, kill switch. |

Design rules that apply from stage 1 so later stages need no rework:

- Actions are declared in the domain pack with preconditions, blast radius, cost and a
  rollback. Horae cannot invent an action.
- Every recommendation is recorded with the posterior that justified it, so stage 2
  approval and stage 3 envelopes can be set from real data on how often it was right.
- Autonomy is granted per action type, per domain. Nudging a setpoint by one degree
  and restarting a database are not the same decision.

## 8. Domain packs

### 8.1 HVAC

- **Sources**: Home Assistant or BMS sensors, thermostat and equipment state, weather,
  occupancy, energy meter.
- **Topology**: zones, air handlers, dampers and plant, ideally from a Brick schema.
- **Hypothesis templates**: stuck damper, sensor drift, simultaneous heating and
  cooling, short cycling, schedule mismatch with occupancy.
- **Actions**: setpoint and schedule changes within comfort limits.
- **Objective**: energy per degree-day at held comfort.

### 8.2 SRE

- **Sources**: OTLP logs, metrics and traces; deploy and config change events.
- **Topology**: service call graph from traces, plus host and cluster containment.
- **Hypothesis templates**: bad deploy, resource exhaustion, dependency failure,
  traffic shift, noisy neighbour.
- **Actions**: none at stage 1. Later: rollback, restart, scale.
- **Objective**: time to correct root cause.

### 8.3 Security operations (later)

Deferred because the data is adversarial (an attacker can shape the evidence) and
ground truth is scarce. The core should not assume benign data: evidence carries its
source, and sources can be weighted for trust.

## 9. Evaluation

- **SRE**: public root-cause benchmarks and fault-injection datasets with labelled
  causes. Metric: correct cause ranked first or in the top three.
- **HVAC**: faults injected in simulation or on real equipment (for example, forcing a
  damper), plus measured energy against a TimesFM counterfactual.
- **Calibration**, in both: when Horae says 80%, it should be right about 80% of the
  time. This matters more than top-1 accuracy because autonomy envelopes depend on it.
- **Ablations**: each of LLM, TimesFM and JEPA against its baseline.

## 10. Implementation sketch

- **Language**: Python for the first version. TimesFM, the probabilistic programming
  libraries and the Drain implementation are all Python, and single-node volume does
  not need more. Ingest is the piece most likely to be rewritten in a compiled language.
- **Process model**: one process with an internal async bus between stages. Model
  inference runs in a worker so a slow model cannot stall ingest.
- **Interfaces**: `Source`, `Store`, `Forecaster`, `Proposer`, `Likelihood`,
  `Planner`, `Actuator`. Domain packs and models implement these.
- **Surface**: a CLI and an HTTP API first; a web view of hypotheses and their evidence
  after.

## 11. Milestones

1. **Skeleton**: event model, stores, OTLP and Home Assistant ingest, template mining.
2. **Detect**: baseline and TimesFM forecasters, anomaly records, replay harness.
3. **Believe**: hypothesis records, likelihood library, rival sets, posterior updates
   from historical queries.
4. **Propose**: statistical candidate generation, then LLM proposals compiled to
   hypothesis records.
5. **Decide**: value-of-information planner, recommendations with reasons. Stage 1
   complete in both domains.
6. **Act**: action catalogue, approval flow, audit and rollback. Stage 2 in HVAC first.
7. **Plan**: JEPA world model experiment for HVAC control.

## 12. Risks

| Risk | Mitigation |
|---|---|
| Spurious correlations presented as causes | Section 5.3; observational and interventional evidence are labelled separately. |
| LLM invents dependencies | Proposals must compile to a testable form and are grounded in topology. |
| Two domains slow the first version | Share the core, keep each pack thin, and cut SRE actions from early stages. |
| Causal discovery does not scale | Restrict to topology neighbourhoods and pre-anomaly windows. |
| Topology is missing or wrong | Treat edges as beliefs with their own confidence; learn them from confirmed hypotheses. |
| JEPA yields nothing useful | The value-of-information planner is the product path. |
| An action causes harm | Declared actions only, rollback required, per-action autonomy, kill switch. |

## 13. Open questions

1. Which two domains first? This draft assumes HVAC and SRE: HVAC is slow, safe to
   experiment on and has a clear metric; SRE is log-heavy and has public benchmarks.
2. Which HVAC system and data source is the first real target, and does it expose a
   topology or must one be written by hand?
3. Is a GPU available on the target machine? This sets whether TimesFM and a local LLM
   run in-process or whether the LLM is a hosted API.
4. May event data leave the site for a hosted LLM, or must everything run locally?
5. How should people interact with Horae day to day: chat, dashboard, notifications?
6. Is Python acceptable for the core?

## 14. Prior work consulted

- [GALA: graph-augmented LLM agentic workflows for root cause analysis](https://arxiv.org/html/2508.12472v1)
- [TAMO: tool-assisted LLM agent for root cause analysis](https://www.arxiv.org/pdf/2504.20462v1)
- [LLMRCA: heterogeneous causal graph over metrics, logs and traces](https://www.doc.ic.ac.uk/~gcasale/content/pdfs/tosem26llmrca.pdf)
- [LLMs for agentic NetOps and AIOps: architectures, evaluation and safety](https://arxiv.org/pdf/2605.12729)
- [Root cause analysis for microservices based on causal inference: how far are we?](https://arxiv.org/html/2408.13729v1)
- [Bayesian root cause discovery for microservice failures (ICML 2026)](https://icml.cc/virtual/2026/poster/65359)
- [PyRCA](https://github.com/ai4sre/PyRCA)
- [Drain3 streaming log template miner](https://github.com/logpai/Drain3)
- [OpenTelemetry Collector Drain processor](https://docs.honeycomb.io/send-data/opentelemetry/collector/group-logs-by-pattern)
- [Time series foundation models: benchmarking challenges](https://arxiv.org/html/2510.13654v1)
- [CALM: LLM-mediated anomaly detection in time-series streams](https://arxiv.org/pdf/2508.21273)
- [ACT-JEPA: joint-embedding predictive architecture for policy learning](https://arxiv.org/abs/2501.14622v2)
- [Bayesian machine learning for HVAC dynamics and diagnosis](https://arxiv.org/pdf/2507.02351)
- [Bayesian-network fault diagnosis for HVAC (Berkeley)](https://escholarship.org/content/qt6w02z2hm/qt6w02z2hm.pdf)
