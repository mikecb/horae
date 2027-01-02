# Horae: design

Status: milestones 1 to 11 are built: stage 2 (approved actions) for switchable
devices, with recommendations chosen against declared objectives, sites and roles,
connectors, agents, and planning; see the README. Milestone 12 (long history) is
built; milestone 13 (context) is a proposal, and so is milestone 14, the ecosystem
model (4.10), of which steps 1 to 3 (placing, the detectors for drains, fills and
silence, and settling) and the grouping of step 4 are built. The planner, the learned
decision model and approved actions are frozen, and the JEPA tried for planning was
deleted on 2027-01-01 (2.1).

Revised 2027-01-01 after two literature reviews (2.2).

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
5. **Decide** what to test or recommend next.
6. **Project** what bad things can happen next, and tell the risk engine (4.10).

The core is domain-agnostic. Site reliability, security operations and environmental
management (such as HVAC efficiency) differ only in adapters, topology, priors and
allowed actions, which live in *domain packs*.

**Scale.** The first deployment is one household's estate: about 600 series and a few
months of history. It is where the core is proved, and it is not the aim. Horae is
meant for estates far larger and more complex, with many systems acting on one
another, watched over years. So nothing in the design may rest on the estate being
small: a method is chosen and tested for how its cost, its power and its
false-positive rate change as the signals and the history grow (9), and a model that
needs scale to pay is given a test that can show it (4.10).

### Non-goals for the first version

- Replacing a log store or observability stack. Horae keeps what it needs to reason,
  not a full archive.
- High-volume production telemetry. The first target is thousands of events per second
  on one machine.
- Acting on the target system without a person's approval. Not planned at any
  version (2.1, 7).
- Being a SIEM, an observability stack or a remediation tool (2.1).

## 2. Decisions so far

| Question | Decision |
|---|---|
| Autonomy | Advise. Approved actions are built for switchable devices and frozen; acting without approval is not planned (2.1, 7). |
| First domains | HVAC and SRE, built together to keep the core honest. |
| First targets | HVAC as seen by Home Assistant; for SRE, the UniFi network and the Home Assistant instance with its integrations. |
| Deployment | Single node, self-hosted, embedded storage. Must be able to grow later. |
| Host | The core runs on a NAS that doubles as a remote dev box, and holds the Claude Code login. It is a 2.13 GHz Intel Celeron with 8 GB of memory and no GPU, running Ubuntu Server. |
| Model hosting | The GPU is on a separate machine, so all model inference is reached over the network (section 6.4). |
| LLM providers | Anthropic for hosted models, preferably on a subscription by running through Claude Code, otherwise by API key. Ollama is supported as a local option. Event data may leave the site. |
| Interface | An HTTP API only. Home Assistant talks to it through an integration built in a separate repository from the brief in `docs/connectors/home-assistant.md`; this repository has no Home Assistant dependency. |
| Language | Python, with a rewrite of hot paths later if performance requires. |
| Time-series model | A pretrained forecaster behind a forecaster interface, beside a seasonal baseline. TimesFM today; its licence makes the choice open again (6.2). |
| Learned models | Each proposes and a test decides. Which signals move together is a linear factor model's job first, with a learned model as its challenger, tried offline before anything is built into Horae (4.10, 6.3). The JEPA built for planning a room's schedule was deleted (2.1). |
| Decision model | Choosing against declared objectives (limits, service-level objectives and budgets, each in its own units), not a learned policy and not a single currency (section 6.5). |

### 2.1 Purpose and scope (2026-12-12)

Horae is about anomalies. An inventory says how a system is configured, and a SIEM
holds a particular event; neither says why a bad thing happened or what bad thing can
happen next. That is Horae's job: to explain, and to project, across a whole
ecosystem of systems and how they interact. How bad a projected event would be is
Aletheia's to say. An observability stack and a SIEM sit below Horae: it takes their
alerts and summaries as signals and replaces neither.

Horae was built wide before it was deep. Four parts were built on a core loop that
does not yet work well on real data (4.10); none has run on real data, and none serves
that purpose. Three are **frozen**: the code and its tests stay, each stays off unless
switched on, and none gets new work until the core has earned it.

| Frozen | Where | Why | Kept from it |
|---|---|---|---|
| Schedule planner | `world/plan.py`, 6.5 step 3 | Planning what to do is not Horae's purpose | Nothing new |
| Learned decision model | `choose/`, 6.5 step 4 | Ranks recommendations nobody is yet acting on | The decision log |
| Approved actions | `act.py`, `operations.py`, 7.1 | Changing the estate is remediation, which Nomos owns | Reporting a deliberate test, which is how a cause becomes interventional |

In active use: ingest and long history, detection, the Bayesian core, the proposer,
objectives as the way an anomaly's importance is ranked, sites, the feeds, and the
agent tools for reading and proposing. The fitted linear model (`world/linear.py`)
stays as one way to fit an envelope.

**The fourth part was deleted (2027-01-01).** The JEPA world model
(`worker/jepa.py`, with its client, its two routes on the model server, and the code
that admitted it per target and re-scored its plans) had been run only on synthetic
buildings and beat the baseline on one target. It was shaped for one room under
levers, and the learned model of 4.10 is a different model for a different job (6.3),
which would be written afresh. Its last commit is `a7035df`, and what it found is
kept in 6.5, step 3. Deleting the schedule planner and the learned decision model was
considered at the same time and declined: they stay frozen.

### 2.2 Revision of 2027-01-01

Two literature reviews (`reports/`) were read against this design. The aim at scale
is now stated (1, 9). Each job names its plain model first and its learned challenger
second, and the challenger is tried offline before anything is built into Horae
(4.10, 6.3). Learning across sites stays closed (4.7).

Taken out, because it was never built and the direction no longer needs it:

| Was planned | Where it was | Why it went |
|---|---|---|
| Causal discovery on the window before an anomaly | 4.5, 10, 12 | The first review found it recovers graphs poorly even on synthetic data, and a plain correlation baseline strong. Lagged dependence between residuals, tested as hypotheses, does the job (4.10) |
| Bayesian network fragments in the model library | 5.1, 5.4 | One form, "the effect differs when a condition holds", has covered every case |
| A probabilistic programming library for models that are not conjugate | 5.2, 10 | Every likelihood in use is closed-form, which is what lets the core run without a GPU |
| Acting without approval (stage 3), and the track record kept for it | 2, 6.5, 7 | Changing the estate is Nomos's (2.1) |
| Setpoint, schedule and restart actions as later work | 8.1, 8.2 | The same |
| A learned fit for one envelope | 2.1, 4.10 | The reviews found no advantage for a latent objective at forecasting a signal |
| Context series used first as world-model drivers | 4.9, 11 | The planner is frozen. Context is wanted first as a control and in detection |
| MQTT ingest | 4.1 | No source needs it |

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
 sources                  core pipeline
┌──────────┐   ┌────────┐   ┌───────────┐   ┌────────┐   ┌────────────┐
│ HTTP API │   │        │   │ normalize │   │        │   │ place, and │
│ syslog   │──▶│ ingest │──▶│ + template│──▶│ store  │──▶│ detect by  │
│          │   │        │   │ mining    │   │        │   │ behaviour  │
└──────────┘   └────────┘   └───────────┘   └───┬────┘   └─────┬──────┘
                                                │              │
                                                ▼              ▼
┌──────────┐   ┌────────┐   ┌───────────┐   ┌──────────────────────────┐
│ report   │   │ decide │   │ infer     │   │ propose causes           │
│ project  │◀──│ against│◀──│ (Bayesian │◀──│ (changes, structure,     │
│ feeds    │   │ object-│   │  engine)  │   │  dependence model, LLM)  │
└──────────┘   │ ives   │   └─────▲─────┘   └──────────────────────────┘
               └───┬────┘         │ evidence
                   │ tests        │
                   └──────────────┘
```

Every stage reads from and writes to the store, so each can be run, replayed and
evaluated on its own. The loop from *decide* back to *infer* is the heart of the
system: the recommender (6.3) chooses the test expected to separate the live
hypotheses best, and the result updates their posteriors. Placing, detection by
behaviour, the dependence model and projection belong to the ecosystem model, and
4.10 says how much of each is built. Approved actions (7.1, frozen) are left off.

### 4.1 Ingest

- An HTTP ingest API for events and readings. This is how a connector's data
  arrives: the external Home Assistant integration pushes state changes to it, and
  Horae never calls Home Assistant itself.
- A syslog listener, needed from the start for UniFi devices.
- A back-fill path on the HTTP API for loading history in bulk, marked so it does not
  trigger live anomaly alerts.
- OpenTelemetry (OTLP) is not built. It is added when a source needs it.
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

- **Columnar store** (DuckDB) for events and series. It is a single database file
  for now; moving old data to Parquet is deferred until size calls for it.
- **Relational store** (SQLite) for entities, topology, hypotheses, evidence and the
  audit log.
- Raw events age out on a retention policy. Hypotheses and their evidence are kept.
  Hourly and daily summaries that outlive the raw events are proposed in 4.8.

The stores sit behind an interface so a later version can swap in ClickHouse and
Postgres without touching the pipeline.

### 4.4 Detect

- A forecaster predicts each series; an anomaly is an observation outside the
  predictive interval for long enough to matter.
- TimesFM gives zero-shot forecasts with quantiles, so a new series needs no training.
- Cheap seasonal baselines run alongside it. They are the fallback when no GPU is
  present and the benchmark TimesFM must beat to justify its cost.

As built:

- A series is either the mean reading per five-minute bucket for an entity, or the
  count of log lines per bucket for a template.
- Forecasts are made at fixed origins, one an hour, from data before the origin only.
  Live detection and replay use the same origins, so a replay shows what live
  detection would have done.
- Each forecast is made `min_buckets - 1` buckets past its hour. A run that began
  under one forecast and has not opened when the next takes over is judged by the
  first until it opens or breaks. Found on the first real deployment (2026-12-29): the
  next forecast is made from history that already holds the run's first buckets, and
  TimesFM then follows the new level, so of injected shifts that began in the last two
  buckets of an hour 8 in 89 were found, against 433 in 446 elsewhere. Known answer,
  with a forecaster that follows the last two buckets: 28 of 80 such shifts found
  before, 80 of 80 after, other positions unchanged. False positives on 300 series of
  noise over 7 days: none at the threshold in use either way; at a threshold of 2,
  0.193 per series-day with it and 0.198 without.
- Replay's injected faults are put only where detection could see them: on buckets
  that hold data, in an hour the series is scored, sized in spreads that are never
  less than detection's own floor, and not on a reading that never changes. Before
  this, on the first deployment, 501 of 604 misses in 1,078 faults were the injection
  asking for what cannot be seen (a shift added to a gap, one log line more per bucket
  against a floor that needs four, a shift below the sensor's resolution), and recall
  read 0.44 where it was 0.97 for faults that were fair. The report lists every fault
  and gives recall for counts and readings apart.
- The baseline is a time-of-day shape (weekdays and weekends apart) plus the recent
  level. Each day's average is removed before the shape is learned, so slow drift is
  not mistaken for a daily or weekend pattern.
- A score is the deviation from the forecast median in forecast standard deviations.
  The spread is floored at the sensor's reporting resolution for readings and at
  Poisson noise for counts.
- The baseline's spread covers the tail of its own past errors, not only their
  median: it is at least what makes 95% of past errors fall within the normal 95%
  band. Without this, a reading that switches between levels (a compressor cycling,
  an appliance coming on) was flagged whenever it switched, because the median
  deviation sees only the more common level. Measured on synthetic series with 1, 3,
  7 and 14 days of history: a compressor cycle went from alarming in every window
  from three days of history on, and an intermittent appliance in up to 60% of
  windows, to none; shifts to a new level were still all found, and the replay
  recall test is unchanged. Found on the first real deployment.
- A learned forecaster's interval is held to the same standard for a series that
  switches between levels. TimesFM's interval comes from the recent past, so it is
  narrow at whichever level such a series is on; on the first deployment's replay it
  flagged ordinary steps in rack outlets, UPS output and NAS load that the baseline
  no longer did. A series switches when at least 1% of its bucket-to-bucket changes
  are more than eight times the usual size of its changes, never less than one step
  of its resolution; its spread is then at least the baseline's. Measured with a
  model that predicts the current level with an interval as narrow as the noise
  within it: the compressor cycle and intermittent appliance went from false alarms
  in 73% to 100% of windows to none, with 1, 3, 7 and 14 days of history, and every
  shift to a new level was still found. A daily cycle with normal noise is never
  marked as switching (100 of 100 series), so a learned model keeps its sensitivity
  there: a shift of six noise standard deviations is still found every time. On the
  deployment's own week of history, 54 of 327 reading series were marked: heat pumps,
  appliance and outlet power, UPS output, NAS load, memory and disk use, and three
  room temperatures.
- An anomaly opens after three consecutive buckets beyond four standard deviations.
- A source that goes silent is reported by the heartbeat detector and opens no
  anomaly (4.10, step 2). Not handled: a fault that lasts long enough to be absorbed.
  Each forecast is made from history that already holds the fault's earlier buckets,
  so a learned forecaster follows the new level as the baseline does.
- The forecast server runs TimesFM 3.0 (`google/timesfm-3.0-pytorch`, through
  `timesfm3.TimesFM3Forecaster`). Whether it beats the baseline on real data is still
  to be shown (13, question 3), and its licence leaves the choice of forecaster open
  (6.2). The median
  and the 10th and 90th percentiles are read from its quantiles by value, with flip
  invariance (symmetric averaging) and non-negativity kept as they were for 2.5. It
  accepts up to 15,360 buckets of context; the core still sends
  `HORAE_FORECAST_CONTEXT`, 2,048 by default.

### 4.5 Correlate and propose

Candidate generation is deliberately wide and cheap, because the inference stage is
what filters:

- Lagged cross-correlation and co-occurrence between anomalous signals, and the order
  in which they began.
- Topology proximity: signals on connected entities score higher.
- Proximity to change events.
- **LLM proposals.** The LLM sees the anomaly, nearby evidence, the topology and the
  domain pack's templates, and proposes hypotheses in a structured form.

A proposal is only admitted if it compiles to a testable statistical form (section 5.1).
An LLM claim that cannot be expressed that way is kept as a note, not a hypothesis.

As built:

- An anomaly opening triggers an investigation: a rival set on the affected series,
  filled with candidates and tested.
- Statistical candidates are change events, state changes and other anomalies in the
  two hours before, weighted by closeness in time and topology. The lagged
  cross-correlation scan is not built. The first review puts it as the step most
  likely to raise the share of questions explained, and says a run with the true
  cause supplied by hand would show beforehand whether the candidates are the limit.
  It is built with the dependence model (4.10).
- The candidates of each source share one unit of prior, so each shrinks as more are
  considered (5.3, defence 1). The lead-up and the anomaly itself are excluded from
  the tests (defence 2).
- LLM output is a flat, schema-constrained record per proposal. It is compiled to a
  condition, checked against the entities and series that exist, and rejected if it
  restates the effect. Rejects are kept as notes with the reason.
- Packs hold no hypothesis templates yet (8.3), so the model gets none beyond a
  general description of the domains.
- The model may propose `calendar` conditions, and is told whether the site's
  location allows day length and the sun.
- A person can offer an idea in words (`POST /v1/rival-sets/{id}/suggestions`). It is
  kept as a note, and the LLM, if configured, writes it down as up to three
  hypotheses in the person's name, sharing one unit of prior, or says what would
  have to be measured to test it. It is told to stay faithful to the idea rather than
  add causes of its own.

### 4.6 Infer, decide, report

Covered in sections 5, 6 and 7.

### 4.7 Sites

A *site* is a boundary of causation: things in different sites cannot cause each
other. An organization's network, its services and its buildings' heating are one
site, because they interact. An estate with a different owner is another site. If a
hypothesis would need to span two sites, they were one site.

One instance can hold several sites. They are kept apart by construction, not by care:

- **Each site has its own stores**, as separate database files, and its own runtime:
  pipeline, log templates, detector, hypotheses, objectives, plans, audit log and
  event stream. No query can cross sites, because no connection spans them.
- **A token belongs to one site.** The site is taken from the token, never from the
  request, so a client cannot ask for another site's data.
- **Shared between sites:** the code, the pack definitions, and model servers that
  keep no state. TimesFM and a hosted language model learn nothing from a request, so
  sharing them leaks nothing. A request holds one site's series and no other's: a
  model that attends across the series in a request would otherwise let one site's
  forecast depend on another's data. Each site keeps its own rate caps.
- **Anything learned is per site**, always: forecaster fits, learned priors, the
  dependence model, and whatever is fitted on top of a learned encoder. A shared
  pretrained base is acceptable only if it was never trained on any site's data:
  public corpora, and synthetic data made from what packs declare and never fitted to
  a site's statistics.
- **One site may benefit from another only through a pack**: priors and templates that
  are curated, visible and versioned. Never through shared data or shared weights.
- **Things that really do span sites**, such as weather or a cloud provider's outage,
  come in as read-only reference feeds that each site subscribes to. Not built.

**Learning across sites is closed, and stays closed for now.** The second review
(`reports/Horae learned models at scale.md`) looked at opening it. Pooling pays where
sites are many and alike and each has little history, and Horae has one deployment.
Most of the measured gain, for forecasting and for representations, is to be had from
public and synthetic pretraining, which this section already allows. A shared model
gives away who was in it, and no published defence protects a whole site's history
at a usable accuracy. Federated training keeps the raw data home and changes little
else: the updates leak, the finished model leaks as before, unlike sites make each
other worse, and one participant can steer it. Every site would also have to train,
which the core's machine cannot.

If it is ever opened, that is a change to this section by the owner, and the first
step is counts and not weights. A projection is already a count (4.10), and adding
counts privately is far better understood than training privately. Anything pooled
would be pooled by class of part and not by site, because a site is a boundary of
causation and nothing about how systems interact can be learned across one.

A deployment that needs harder separation than this, such as different owners, runs
one instance per site.

As built: sites are named in an access file. The default site keeps the data
directory as it was; each other site gets a directory beneath it. A site may override
settings such as its syslog ports, which are off unless set, since two sites cannot
listen on one port. Reference feeds are not built. Each site's runtime makes its own
forecast requests and the model server runs one request at a time, so no request
mixes sites.

As built (2026-12-11, horae #35): approving is a person's. A person declared in the
access file (`people`, by the subject the identity provider gives them) or in
`HORAE_PEOPLE` may present their own OpenID Connect token, made out to Horae or to a
client people sign in at; a token acting for someone else (`act`) is not that person.
A token marked `fronts`, such as Home Assistant's, approves only by naming the person
who clicked in `X-Horae-Person`, with what both it and that person may do, and the
audit log records `person:<name> via <token>`. `HORAE_APPROVE_NEEDS_PERSON` takes
approve from every token that is not a person and names none.

### 4.8 Long history

Status: built.

Many causes have yearly cycles. Testing them needs years of history, and so does
learning a yearly shape for detection. Raw events cannot be kept that long, so every
series is also kept as summaries that outlive them.

**Tiers.** Every series is kept at three resolutions:

| Tier | Resolution | Kept for (default) | Used for |
|---|---|---|---|
| Raw events | as received | `HORAE_RETENTION_DAYS` | detection, lagged and event-level hypotheses, log text |
| Hourly | one hour (UTC) | 5 years (`HORAE_KEEP_HOURLY_DAYS`) | daily and weekly shape, hypotheses with windows of an hour or more, the dependence model |
| Daily | one local day | forever (`HORAE_KEEP_DAILY_DAYS`, 0) | yearly cycles, trends over years, hypotheses with windows of a day or more |

Every series is rolled up, not a chosen few: what costs storage is raw data, not
summaries. At about 600 series (readings, states and log templates), the hourly tier
is about 5 million rows a year and the daily tier about 2 million rows over ten
years. These are tens to a hundred MB a year at DuckDB's usual compression, to be
measured on real data before the defaults are fixed.

**What a bucket keeps.** Enough to build every coarser tier exactly, and to give the
likelihoods in section 5 what they need without going back to raw events:

- *Readings:* count, sum, sum of squares, minimum and maximum, which are the
  sufficient statistics of the normal model.
- *States:* the seconds spent in each state, and the number of changes.
- *Log templates:* the count per template. The text goes when the raw event goes.
- *Context series* (4.9) are computed, so nothing is kept.

Anomalies, hypotheses, evidence, decisions and the audit log are already kept
indefinitely in the relational store and are not rolled up.

**Reading across tiers.** A read picks the finest tier that covers the range and says
which it used. A range is never stitched silently from two tiers. A condition that is
finer than the tier cannot be evaluated there, such as "within ten minutes of a log
line" on daily data. It is refused with that reason, not smeared.

**Rules.** Raw events are deleted only after they have been rolled up. Each site's
tiers live in its own store (4.7). A connector whose system keeps summarized history
of its own, as Home Assistant's recorder does, can fill the hourly tier directly, so
a site can start with years of history instead of waiting for them.

**As built.** `history.py` keeps the `hourly` and `daily` tables in the event store,
next to the raw events, with one row per series, state and bucket: count, sum, sum
of squares, minimum, maximum, seconds in the state, and whether the row came from
raw events or a sent summary.

- The roll-up runs every 15 minutes, off the ingest path, in chunks of two weeks of
  hours, each one call to `Runtime.write`. A cursor and a watermark of the latest
  `received` time rolled up are kept in a `marks` table. Events received after the
  watermark move the cursor back to the earliest hour they touch; only complete
  hours are rolled up.
- Raw retention deletes only events behind both the cursor and the watermark, and
  keeps each entity's latest state before the cut. The cut becomes the raw floor:
  hours before it are final, and an event that arrives for one is deleted
  unrolled. Retention is no longer a plain delete by age.
- A reading's seconds covered are not kept; the mean is per reading, not weighted
  by time. States keep seconds per state and the number of changes into it.
- A local day takes each UTC hour by its middle, so a zone whose offset is not a
  whole number of hours puts the hour where most of it falls. `HORAE_TIMEZONE`
  (or a site's `timezone`) also sets day boundaries for objectives' periods,
  calendar conditions and the planner's wording. Syslog without a zone in the
  timestamp is still read in the host's zone.
- `POST /v1/summaries` (role `ingest`) takes hourly mean, minimum, maximum and count
  for readings only. A summary counts as `count` readings at the mean, so it adds
  nothing to the spread. Raw events win over it, now or when rolled up later.
  Hours not complete, or older than the hourly tier is kept, are skipped, because a
  day is always rebuilt from its hours.
- `GET /v1/series/{id}?resolution=hourly|daily` reads a tier; `health.history` says
  how far the roll-up has got.
- Only the bucket grid and the daily tier are read by rival sets: a set whose window
  is a whole number of days reads the daily tier, always, and every other set reads
  raw events. The hourly tier is read by people and connectors, not yet by a test.
  Before a daily test, the roll-up is brought up to date in the same write.
- On days, a condition is held if it held at some point in the day, as on buckets:
  a state for any seconds, a reading over a limit by its maximum (or under, by its
  minimum), an anomaly on any part of the day. A state is entered when it changes
  from another, not when the same state is reported again. A state as the effect begins on a day it is entered. Hours of
  the day, the sun, event filters other than a template, and a reading crossing a
  limit as the effect are refused when the hypothesis is added, not smeared. Lags
  are counted in whole days, rounded outward.
- Daily windows are compared within the same month of the year, as shorter windows
  are within a part of the day (5.4). Measured on five years of drifting null data
  with an unrelated yearly cycle, without months a condition on the season was
  called supported in 40% to 100% of runs, and more years made it worse, not
  better. Within months, a condition with no effect is supported in at most 5% of
  runs at small or large drift, switching every week to every half year
  (`tests/test_history.py`). Between them, at a drift of 0.01 a day, a condition
  switching every 30 days is supported in about 16% of runs for counts and 10% for
  readings: the drift is too slow for the unlisted cause and too fast for
  coincidence. A cause modelled on top of weekly levels did not remove it and lost
  most of its power; this is left for the smooth yearly rival (4.9). The 16-switch
  hold is kept: on daily windows it is not what keeps false positives down, and
  lowering it would gain little, since a condition that slow has little power.
  A condition on the season alone is untestable on daily windows, by design.
- Aliases are for entities. `POST /v1/aliases` moves the raw events and both tiers to
  the new id at once and is written in the audit log; it cannot be undone. Old ids
  are mapped on ingest and wherever a signal or series is read. Log templates are not
  aliased yet; when the miner splits or merges one, its history stays where it was.

### 4.9 The outside world as context

Status: the `calendar` condition is built (as built, below). The rest is a proposal.

Much of what moves a system comes from outside it: the time of year, daylight, the
day of the week, holidays, school terms, the weather, tariffs. None of these can be
set, so they are never levers. Many are known in advance, and most repeat. Horae
treats them as one layer, *context series*, that every stage reads in the same way.

| Family | Examples | Source | Future known? |
|---|---|---|---|
| Astronomical | day length, solar elevation, minutes since sunrise | computed from time and the site's location | exactly |
| Civil calendar | day of year, weekday, public holidays, clock changes | computed from time and the site's zone and locale | exactly |
| Declared schedules | school terms, energy tariffs, collection days, absences | a connector | as far ahead as it is sent |
| Weather and environment | outdoor temperature, rain, pollen | a connector, as readings | as a forecast |
| Other systems | grid carbon intensity, prices | a connector | partly |

Each context series is an ordinary series with a reserved prefix
(`context:day_length`, `context:sun_elevation`, ...), so everything that takes a
series takes one: `exceeds` conditions, an envelope's drivers, objectives. Each also
carries:

- whether its future is *known*, *forecast* or *unknown*;
- its natural period: day, week or year.

Computed families need no storage and are recomputed for any range. What is specific
to a vendor or a source, such as a calendar service or a weather provider, stays in a
connector, by the rule in 8.4. Context shared by many sites, such as weather, is the
read-only reference feed of 4.7.

**Use in each stage.**

- *Hypotheses: as a cause.* A condition on a context series, such as day length
  above 13 hours. The `calendar` condition becomes shorthand for these.
- *Hypotheses: as a control.* A rival set can name the context it is to be held
  steady under, generalizing the comparison within parts of the day (5.4). One that
  says "the same part of the day and the same band of outdoor temperature" judges
  "the heating causes the bill" like for like, instead of letting it ride on winter.
- *Detection.* The part of a series that context explains is taken out, the rest is
  forecast by whichever forecaster is in use, and the context part is added back.
  This works for the baseline and TimesFM alike and needs nothing from the model
  server. It is fitted from the daily tier (4.8) once a year or more exists. It is
  judged by fewer anomalies raised by the season, with no loss of the faults
  injected in replay.
- *Envelopes.* A context series is a driver like any other (4.10). One whose future
  is known needs no forecast; a forecast one needs the connector to send it.
- *Objectives.* `when` already takes conditions, so an objective can hold only in term
  time or only while the sun is down.
- *Proposals.* The LLM is shown which context series exist. The statistical proposer
  adds context candidates only if a measurement shows they do not raise false
  discoveries.

**Telling a yearly cause from a trend.** One year holds one spring, and one spring
looks like any slow drift through the same weeks. No method removes that limit. The
ways to work within it:

1. *Prefer fast forms of slow causes.* "Minutes since sunrise" varies within every
   day, so a dawn-chorus hypothesis is testable in weeks; "day length above 13 hours"
   needs years. Outdoor temperature varies from day to day, so a mechanism stated
   through it is testable long before one stated through the season. The proposer
   and the LLM prompt should prefer these forms.
2. *Use the shape, not just on and off.* Day length rises and then falls within a
   year. An effect that follows it both ways is evidence against a monotone trend.
   This needs conditions that are an amount (a dose), not only on or off.
3. *Give the unlisted cause a smooth yearly form.* It then competes as a gentle trend,
   not as a level for every six-hour stretch. A crude weekly version was tried and
   lost too much power (5.4); a smooth form has far fewer parameters.
4. *Carry prior knowledge in packs.* A pack may say that heating load usually depends
   on outdoor temperature and day length. Packs are shared, versioned code, so this
   respects 4.7, where learning across sites would not.

A cause outside the system can never become interventional: nobody can hold the
season fixed. It stays "associated with" for good.

**As built.**

- `calendar` conditions: months, weekdays, local hours, day length and sun up or
  down. Day length and the sun come from NOAA's low-precision formulas, using
  `HORAE_LATITUDE` and `HORAE_LONGITUDE`, which a site may set for itself.
- A suggestion in words, which the LLM writes down as hypotheses (4.5).
- The hold on slow conditions (5.4). Its threshold of 16 switches was measured with
  hourly windows over 240 days. It must be measured again for daily windows over
  years when the daily tier exists.

### 4.10 The ecosystem model

Status: a proposal (milestone 14). Steps 1 to 3 of its order and part of step 4 are
built (see "As built" at the end of this section); nothing else is.

Horae today knows nothing about what it watches. Every series gets the same forecast
and the same threshold, a candidate cause is whatever changed nearby, and no question
is ever closed. On the first deployment (2026-12-12) that gave 279 open rival sets:
"a cause that has not been proposed" led 171, coincidence led 41, and a named cause
was supported in 8. What is missing is a prior about the system. The ecosystem model
is that prior.

It is one model per site, and a site is one ecosystem (4.7): every system Nomos
exposes and, above all, how those systems act on one another. A Nomos system is a
named region of the model, used to say where something happened and whom to tell. It
is never a wall. Most of the model is structured and readable: a graph, typed
expectations and failure modes. A learned model has a narrow place in it (below).

**What it holds.**

- *Structure.* The systems, the parts of each, what each part depends on inside its
  system and across systems, the suppliers they lean on, and which signals belong to
  which part. Nomos is the source, read through its connector. A connector adds only
  what Nomos cannot see.
- *Behaviours.* What each part should and should not do: a typed, testable statement
  about one signal or a relation between signals.

  | Kind | It says | What breaks it |
  |---|---|---|
  | Envelope | The signal stays inside a range, given its drivers | Outside the range for its drivers |
  | Rhythm | Something happens on a schedule | It does not happen |
  | Heartbeat | The part reports at least this often | It goes quiet |
  | Drain or fill | The signal moves one way at about this rate, then resets | Faster than expected, or no reset |
  | Follows | B moves when A moves, within a lag | A moves and B does not, or B moves alone |
  | Balance | What goes in comes out | A growing gap |
  | Never | A state or event must not occur | It occurs once |
  | No role | The signal is part of no behaviour | Nothing: it is kept and never alarmed |

  Nomos looks at state and Horae at behaviour over time. Horae never evaluates state
  against a norm, which is Nomos's work. It takes the state Nomos records as the
  expectation that behaviour is judged against: traffic on a port recorded as closed
  breaks a "never".

  A behaviour has a basis, as a Nomos attribute does: *declared* by a pack for a
  class of part, *derived* from Nomos's facts, *learned* from the site's history,
  *proposed* by the LLM once per signal and adopted only if history passes a test of
  it, or *asserted* by a person, which outranks the rest.
- *Failure modes.* For each class of part, the ways it goes wrong: the signature each
  leaves in the signals, the behaviours it breaks, and what it takes down along the
  structure. Declared in packs, proposed by the LLM, and added to by the site's own
  confirmed causes, which is the learning of 5.5.

**Placing a new signal.** A signal is never just watched or just ignored. When one
first arrives, Horae works out which questions it can answer, from what the other
systems already know, and no person is asked unless that fails.

| Question a signal can answer | What says so |
|---|---|
| Is this part alive and doing its job? | Nomos: the class of the part. Packs: the heartbeat or rhythm that class should keep |
| Is it heading for a limit? | The signal's own history: it moves one way. Nomos: the capacity or expiry it is heading for |
| Does it explain trouble elsewhere? | Nomos: what depends on the part. History: what moves with it |
| Is something happening that must not? | Nomos: the configured state. Pallas: the control that forbids it |
| Is a required control working? | Pallas: the controls expected of the system. The signal is evidence that one operates, such as a backup that ran |
| Is a risk becoming more likely? | Aletheia: the risks its `risk` feed holds for the system |
| How much does it matter? | Pallas: the system's criticality tier |

The steps, each a proposal that a test or a sibling's record must bear out:

1. *Identify.* Tie the signal to a Nomos item by the keys it carries (an address, a
   name, a serial, a resource id). One that matches nothing is offered to Nomos as a
   lead: something is reporting that the inventory does not hold.
2. *Classify.* The item's class, the signal's unit and the shape of its history (one
   way with resets, periodic, two-level, a count) select the candidate behaviours.
   Where they leave it open, the LLM proposes from the names. A behaviour is adopted
   only if the history passes a test of it, and is marked provisional.
3. *Give it a purpose.* The system's expected controls from Pallas and its risks in
   Aletheia say which of the questions above someone needs answered, and the tier
   says how much an anomaly on it matters.
4. *Link.* Nomos's relationships say what it may drive or follow. Co-movement in the
   history proposes links Nomos lacks, which go back to Nomos as leads.

The siblings' feeds make this a join and not a search: each is keyed by Nomos's
system and item ids. A signal that cannot be placed stays "no role", and the count of
those is itself reported, so that a blind spot is visible.

**Agents that place and agents that check.** Placing spans several systems, so it is
work for agents outside the core, each using the tools those systems already offer
(7.2). Three roles, held by different tokens:

- *A placer* takes signals that are not yet placed, looks the thing up in Nomos,
  Pallas and Aletheia, and proposes: this signal is that item, it behaves like this,
  it serves that control or risk. It also proposes links between systems.
- *A checker* tries to refute each proposal. It never judges by its own reading: it
  asks the system that owns the fact to test it. Horae tests a behaviour against
  history and a link as a hypothesis; Nomos's records say whether the item was there
  when the signal was. A check that the placement predicts is the strongest: if the
  item was offline, the signal should have gone quiet.
- *An auditor* re-checks adopted placements over time, withdraws those that stop
  holding, and keeps each placer's record: how often its proposals survived.

The rules for agents stand (7.2). An agent proposes and never sets a probability,
reports a test or approves. No agent checks its own proposal. A placement that
passes is used and marked provisional; a person sees the conflicts, the ones that
would count as evidence for a control, and a sample of the rest.

**How systems interact.** The links between systems are what no other tool models.

| Interaction | It means | What Horae gets from it |
|---|---|---|
| Depends on | A needs B to work | A's failure is explained by B's; B's projected failure reaches A |
| Shares | A and B rest on one thing: a host, a network, an identity provider, a supplier | Trouble in both at once is one question with one cause |
| Drives | A's activity sets B's load | B's envelope takes A as a driver |
| Changes together | One deploy, person or schedule touches both | A change in A is a candidate cause in B |
| Hands over | Work or data leaves A and arrives in B | A balance across the boundary |

A behaviour may name parts in two systems. Anomalies downstream of one cause are
grouped into one question on their common ancestor. A link is a belief: a supported
cross-system cause with no link behind it is offered to Nomos as a lead, and Nomos
decides whether it is real.

**Detect.** The model tells the forecaster what to look for. Only signals with a
behaviour are watched; one with no role is stored and can be a candidate cause, and
raises nothing. Each kind of behaviour has its own detector: a drain is judged on its
rate and its time to empty, a rhythm or a heartbeat on absence (not detected today,
4.4), a "never" on one occurrence. For an envelope the part the drivers explain is
taken out before forecasting (4.9). An anomaly names the system, the part and the
behaviour it broke.

**Explain.** Candidates come from the failure modes of the part, the parts it depends
on, and the changes Nomos reported nearby. A cause with a path to the effect starts
with a larger prior; one without is not dropped. "Expected" is a rival: if the model,
given its drivers, predicts what was seen, nothing went wrong. The Bayesian core
(section 5) is unchanged: the model proposes rivals and sets priors, and the tests
decide.

A rival set gains an end state, which none has today: *explained* (a cause is
supported and the anomaly has ended), *expected* (the model predicts what was seen),
*unanswerable* (every rival is untestable or too slow, and nothing new has arrived
for a set time), or *superseded* (the same part breaks the same behaviour again, and
the one question is reopened). A closed set keeps its evidence, is no longer
re-tested, and its recommendations are withdrawn.

Each result is explained by one structured record: what was expected, what was seen,
the windows compared, the prior and where it came from, the posterior, and the reason
for the label. A client draws it for a person; an agent reads the same record. It
gives an agent no new power.

**Project.** Run forward, the model says what bad things can happen.

| Projection | It answers | Comes from |
|---|---|---|
| Time to a limit | When will this cross a bound if nothing changes? | Drain, fill and envelope behaviours, with a band |
| Precursor | A failure mode's early signature is showing. How often has it been seen, and how often did the failure follow? | Failure modes, counted on the site's own history |
| Reach | If this part fails, what else stops? | Structure alone |

A projection is a record: the system and part, the event, the horizon, its basis, and
every system it reaches. It is evidence, not a probability of failure. Horae
publishes what it observed and counted: a time band to a limit, how many times a
precursor was seen and how many times the failure followed, over how long a watch,
and what failed together. Aletheia already turns observed counts into beliefs, so a
probability from Horae would be counted twice. Reach is structural and never a
forecast. A projection is not an anomaly. Counts stay small on one estate, where
failures are rare; deliberate fault injection (8.5, 9) is the way to more of them.

A precursor is recognized by the plainest model that can: slopes, levels and
missingness for a class of part, in boosted trees or a survival model, which is what
works in production on fleets of like units. A learned encoder is the challenger
(below). A projection far ahead stays with rates and with structure: the reviews
found learned latent models weakest at rolling forward, and the models with the
longest proven horizons predict the readings themselves.

Projections are published as a `projections` feed (10.1), keyed by Nomos system.
Horae says what may happen, by when, and what it has seen that bears on it. Aletheia
says how likely over a year and how bad. Neither
world model reads the other (6.3); the feed is the only link.

**The dependence model: how many independent things are moving.** Hundreds of
signals are driven by far fewer independent causes. A model of which signals move
together, and how many independent factors that leaves, serves four jobs at once:

- *Grouping.* One factor moving is one event, however many signals show it.
- *Noise.* A signal that loads on no factor, and neither predicts nor is predicted by
  anything with a role, is noise. The label is re-tested, since a quiet signal can
  become informative.
- *Placing.* An unplaced signal that moves with the signals of one part probably
  belongs near it, which is a proposal for the placer.
- *Dependence for Aletheia.* Which systems move and fail together, published as
  evidence. It is the input a risk model most needs for its tail and least often has.

The baseline is built in layers, each plain and each with a known error rate:

1. *Each signal's own forecast* takes out what its own past and its drivers explain.
   What is left, the residual, is what other signals might explain.
2. *A linear factor model on the residuals*, with lags, fitted per regime, and with
   the structure as a prior on which signals may load together. It is fitted on the
   hourly tier and on the five-minute buckets: averaging over an hour makes dynamics
   look linear, so a comparison on hourly data alone would hide what a challenger is
   for.
3. *A link it proposes is a hypothesis.* "B moves when A moves, within a lag" goes to
   the Bayesian core like any other candidate (4.5), and a deliberate test is what
   makes it more than an association.

A learned model is the challenger: its place is co-movement that is lagged, non-linear
or holds only in some regimes, and reading the state a part is in through noise. It
is used only where it beats the baseline at the same false-positive rate. Either one
proposes; neither decides. Three things hold it to that (6.3):

- *It has to name what it found.* A latent model gives a representation, not a
  statement. Which signals, and at what lag, has to be drawn out by a step with its
  own measured false-positive rate before anything can be tested.
- *It is compared with its twin.* The same architecture trained by masked
  reconstruction runs beside it. If the twin does as well, the architecture earned
  the place and the latent objective did not.
- *It is tried offline first*, on the synthetic ecosystem below, and nothing is built
  into Horae until it has won there and on Horae's own history with causes planted.

**The synthetic ecosystem.** The baseline needs a known answer before it is done, and
the challenger needs the same one. It is a generator, outside the core: a typed
structure with a few hidden factors; dependence planted along it that is lagged,
non-linear or present only in some regimes, each at a strength that can be turned to
nothing; seasonality, gaps, drift and heavy tails as real series have; and a *null
world* with the same series one by one and no dependence between them, which is
where the false-positive rate is measured. It is run at widths from tens of series
to thousands and histories from two weeks to years, because how the answer changes
with size is the question (1).

That a latent model will do best on a large estate is a hypothesis without a test, in
either direction (6.3). This is how Horae gets one.

Co-movement in ordinary times understates what fails together, because failures are
rare. The structure covers that side: parts that share a host fail together even if
their signals never correlated. Where the two disagree is itself a finding: a coupling
nobody declared, or a declared link that does not matter.

**Which model does which job.** Plain first, learned second, and a test between them.

| Job | Plain model | Learned challenger |
|---|---|---|
| What a signal should do | The seasonal baseline | A pretrained forecaster per series, where it beats the baseline in replay (4.4) |
| Which signals move together | The layered factor model above | An encoder over the structure, against its reconstruction twin |
| Whether a link is real | The Bayesian comparison, then a deliberate test (5) | None. No model decides this |
| What state a part is in, and whether a precursor is showing | Trees or a survival model on slopes, levels and missingness | The same encoder, read out per site |
| When a limit will be crossed | Daily rates and their band (`rates.py`) | None planned |
| An envelope given its drivers | The fitted linear model (`world/linear.py`) | None planned |

The structure, the behaviours and the failure modes are data a person can read and
correct.

**Sites.** Behaviours and failure modes are shared between sites as pack code. What
is fitted to them stays in the site. A behaviour confirmed at one site may be offered
as a change to a pack, which a person reviews as code: the statement moves, never the
data or the fit. A learned model's shared base, if it has one, was trained on no site's
data (4.7).

**What it asks of others.** Of Nomos: a feed of structure (items by class, the
relationships among them and between systems, suppliers), and a stable way to tie a
signal to an item, which today is a MAC address or an attribute set by hand. Of
Aletheia: to read `projections`. Horae would also read, through
connectors, Pallas's expected controls and criticality tiers and Aletheia's
`risk` feed, each already published.

**Order, and the test for going on.**

1. Behaviours in packs, and placing every signal (identify and classify; purpose and
   links follow in step 4).
2. A detector for each kind of behaviour.
3. End states for rival sets, and the "expected" rival, applied to the backlog.
4. Structure from Nomos, priors from paths, anomalies grouped by common ancestor.
5. Failure modes as rivals; the synthetic ecosystem; and the dependence model's
   baseline, with the lagged scan of 4.5, tested on it.
6. Projections and their feed, starting with time to a limit.
7. The explanation record.

Steps 1 to 3 need nothing from Nomos or Aletheia. Steps 4 to 7 are built only if, on
the first deployment, steps 1 to 3 clearly raise the share of questions that end
explained or expected, from 8 supported in 279, with the faults injected in replay
still found. Every detector and every projection is a statistical method and needs
its known-answer test and measured false-positive rate.

The learned challenger is not a step. It is tried offline once step 5's baseline has
passed its own test, and it enters this order only if it wins (6.3).

**As built: step 1 (2026-12-13).** `place.py` gives every series one role, kept in
the `roles` table, in a pass every six hours ([placing](docs/placing.md)).

- *Identify* ties a `reading:` series to the entity a connector declared, with its
  kind and the Nomos system in its `nomos_system` attribute. Matching against
  Nomos's own items waits for step 4; until then the count of series on undeclared
  entities is what is reported.
- *Classify* takes the first pack behaviour that fits by unit, entity kind or id
  pattern, and tests the hourly history for one shape, one way with resets. The
  pack is believed unless the history contradicts it; with no pack, a one-way
  series is a learned drain or fill; anything else is "unplaced". Only envelope,
  drain and fill are placed by code.
- "No role" was split in two: `none` is a finding, set by a person for now, and
  `unplaced` is a gap. Deciding by statistics that an unplaced signal is noise is
  the dependence model's job (step 5).
- The shape test recovered 1,200 of 1,200 synthetic one-way series and called 0 of
  4,500 others one-way, over nine kinds, which bounds the false-positive rate under
  0.1% on those kinds. It does not recognize a one-way signal whose jitter is as
  large as its step.
- `HORAE_PLACING` is `shadow` by default: roles are shown, each anomaly carries its
  series' behaviour, and `GET /v1/placing` counts the anomalies and open questions
  on series that are not envelopes. `on` stops automatic investigation of those,
  and nothing else. Detection is untouched, so "only signals with a behaviour are
  watched" is not yet true: that needs the detectors of step 2.
- On the first deployment (2026-12-13) the first pass left 394 of 637 series
  unplaced, and 133 of 285 open questions were on those. Many were real envelopes
  no pack named, so the packs were widened (pressure, range, charge, flow, air,
  link quality, storage, odometers), and `POST /v1/roles` lets a person say what
  many series are at once.
- The LLM proposes for what is left unplaced, in batches, once per series
  (basis *proposed*). A drain or fill is adopted only when the history passes the
  shape test, and the proposal is kept and retried until it does. An envelope is
  adopted unless the history runs one way. "None" is adopted on the LLM's word,
  provisionally: its test is the dependence model (step 5), and until that exists
  this is the one judgement the LLM makes that no test checks. Accepted (Mike,
  2026-12-13) because the aim is no person until an accountable decision, and a
  wrong "none" costs one uninvestigated anomaly, and only with placing on.
- A person asserts or withdraws a role with the `approve` role. Agents read roles
  and set none; the placer and checker agents are not built.

**As built: step 2, drains and fills (2026-12-14).** `rates.py` judges every series
placed as a drain or a fill, every half hour ([rates](docs/rates.md)): movement in
its own direction with resets left out, the rate of each whole day, the latest day
against the earlier ones (fast or slow beyond six robust standard deviations, with
the spread widened by each side's tail), and the hours to its limit as a band from
the 90th, 50th and 10th percentile of daily rates. The limit is 0 or 100 for a
percentage, else the level it was reset from at least twice; resets at the same hour
each time are the clock's and give no limit. It is a report at `GET /v1/rates`: it
opens no anomaly, and the projection is not yet published as a feed (step 6).
Measured on synthetic tanks: a tripled day found in 98%, no use in 96%, 4 false
alarms in 12,000 ordinary series; expected time to empty within 25% in 91% and
inside the band in 94%. It knows no drivers, so weather-driven use reads as fast.
Not built: anomalies from rates.

**As built: step 2, silence (2026-12-15).** `heartbeat.py` learns how every series
reports from the gaps between its readings, every six hours, and says every half
hour which have gone quiet ([heartbeats](docs/heartbeats.md)). A series may stay
quiet for the larger of twice its longest gap and the gap its upper tail (the median
and 99th percentile of the log gaps, read as log-normal) would pass about 0.003
times a week, capped at five times the longest gap, never under ten minutes, plus
its usual delivery delay. Under 30 gaps or 14 days it is not judged. It covers every
series but those placed as "none", not only ones a pack calls a heartbeat, since
any series that reports as a rule can stop. It is a report at `GET /v1/heartbeats`
and opens no anomaly. Measured on synthetic reporters learned over four weeks and
watched for one: none of 1,000 called silent for random, timed with losses, quiet at
night and quiet at weekends; 1% for bursty ones. The price is delay: twice
its longest night for a series quiet every night. Not built: anomalies from silence, grouping
silences by what the parts depend on (step 4), and detectors for rhythm and "never".

**As built: step 3, settling (2026-12-15).** `settle.py` gives each question opened
for an anomaly an outcome, hourly after the re-test ([settling](docs/settling.md)):
*explained* (a cause supported and no anomaly open on the series), *expected* (the
series is placed as "none", or as a drain or fill whose rate is ordinary),
*coincidence* (the null supported, the anomaly ended, nothing new for
`HORAE_SETTLE_QUIET_DAYS`) or *unanswerable* (no cause left that the data can speak
to, and the same quiet). `HORAE_SETTLING` is `shadow` by default: the outcome is
kept with the set and nothing closes. With `on` the set is closed, no longer
re-tested, and its open recommendations withdrawn; a new anomaly on the series
reopens it. `GET /v1/settling` gives the counts and the share explained or
expected. Differences from the text above: "expected" rests on roles alone, since
no model yet predicts a reading from its drivers, and is not a rival in the set;
*coincidence* is added and kept out of the share; *superseded* is not a state,
because a recurrence reopens the one question. It reads the hypotheses' standing
and never sets it, so it adds no statistical method of its own.

**As built: the hourly re-test (2026-12-30).** Re-testing every open question was
one turn of the single write thread. With some hundreds of questions open on the
first deployment it took about six minutes, and no event was stored meanwhile:
ingestion stopped each hour and caught up after. Each question is now a turn of
its own (`Runtime.retest`), so an event waits for one question at most. The test
itself still reads and writes in one turn; splitting the reading from the writing,
so that it holds the write thread only to store its result, is not done.

**As built: step 4, grouping (2026-12-30).** `group.py` reports anomalies that began
together under one part of the structure as one event on that part
([grouping](docs/grouping.md)). The parts over a series are what connectors'
relations say it rests on, read by what each predicate means, then the connector
that sends it, then the site; a connector that sends nine in ten of the site's
series is the site, and is not named. Anomalies beginning within thirty minutes are judged
at every part with three or more series among them: the chance of that many, were
each series acting alone at its own rate and its own habit at that hour, must be
under one in a million, and the group goes to the part where that chance is least.
`GET /v1/groups` works it out when asked and keeps nothing. Measured on a synthetic
estate of 300 series opening about 100 anomalies a day: 196 of 200 planted bursts
found whole on the part they were planted under (a device, a room, an integration,
the site), and no group in 560 days of series acting alone. On the first
deployment's record (2,132 anomalies in two weeks) it put 441 into 31 groups, 16 of
them on a device, which would leave 1,722 questions in place of 2,132; a car and a
download client, which move several signals whenever they are used, account for 12
of the groups. What is not built is most of the step:

- *Structure from Nomos.* Built on both sides on 2026-12-30 and not yet run
  together. Nomos publishes a `structure` feed (its FEEDS 6b): one line per
  relationship, saying which end rests on the other. The Nomos connector reads
  it and declares each as a relation, joined to the entities Horae has by MAC
  address, and as entities of its own (`nomos:<item>`) otherwise
  ([Nomos connector](docs/connectors/nomos.md)). On the first deployment the
  structure is still Home Assistant's: 3,085 relations of device, room and
  integration, three deep. A signal reaches a Nomos item only through a device
  with a MAC address.
- *One question for a group.* Each anomaly still opens its own. The report says how
  many questions there would be.
- *Priors from paths.* A candidate cause is still weighted by how many relations
  away it is in either direction (4.5), not by whether the effect rests on it.
- Grouping silences, and tying a signal to a Nomos item.

## 5. Bayesian core

### 5.1 What a hypothesis is

A hypothesis record holds:

- **Claim**: structured, for example `cause(entity A, signal s1) -> effect(entity B, signal s2, lag 2-10 min)`.
- **Model**: the likelihood it assigns to data. Initially drawn from a small library:
  rate change, level shift, lagged dependence and threshold exceedance.
- **Prior**: from the domain pack's base rates, adjusted by topology and change proximity.
- **Rivals**: the hypotheses it competes with, always including a null ("coincidence")
  and a catch-all ("something not yet proposed").
- **Predictions**: what should be seen if it is true and its rivals are not. These are
  recorded *before* the test runs.

Lifecycle: `proposed -> registered -> testing -> supported | refuted | stale`.

### 5.2 Updating

- Posteriors are computed over a rival set, by model comparison, rather than for one
  hypothesis in isolation.
- Every likelihood is conjugate, so every update is closed-form and cheap enough for
  the core's machine (5.4). A sampler is not planned.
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

### 5.4 As built

- **One data set per rival set.** A rival set names an effect and a run of time
  windows (an hour each by default). Every rival is a model of that same effect in
  those same windows, which is what makes their evidence comparable.
- **Rivals.** *Coincidence* models the effect as the same throughout. A *cause*
  models it as different in windows where its condition held (allowing for a lag).
  The catch-all models it as varying from one stretch of time to the next. A cause
  that explains the variation beats the catch-all because it does so with far fewer
  free parameters.
- **Causes are not exclusive.** The first version treated the rivals as mutually
  exclusive, and so marked a real but weaker cause as refuted whenever a stronger one
  was present. The models compared are now coincidence, the catch-all, each cause
  alone and each pair of causes together (for the twelve strongest). A cause's
  posterior is the total probability of the models that include it, and a prior
  weight is the prior odds that the cause is real.
- **One form covers the model library.** Rate change, level shift, lagged dependence
  and threshold exceedance are all "the effect differs when a condition holds", with
  different signals for the effect and the condition.
- **Redundant is not refuted.** When two hypotheses describe the same cause, the
  sharper one takes the probability. The other is flagged as overshadowed and kept at
  `testing` if it beats coincidence when considered alone.
- **Likelihoods are conjugate and closed-form**: Beta-Bernoulli for on/off effects,
  Gamma-Poisson for counts, Normal-inverse-gamma for readings.
- **Time of day is controlled** by comparing windows only within the same six-hour
  block of the local day.
- **Autocorrelation is discounted.** Neighbouring windows are not independent, so
  log evidence is scaled by (1 - r) / (1 + r) for the lag-one autocorrelation r left
  after removing the daily rhythm. This is an approximation, and it under-corrects
  for counts driven by a hidden autocorrelated process.
- **A claimed direction** halves what a model allows: right earns up to a factor of
  two, wrong forfeits the evidence that the regimes differ. It is one claim about the
  cause, judged once on the like-for-like difference averaged over the blocks of the
  day. It was first judged per block, which let it earn up to 2⁴: with no real effect
  that gave up to 9 times the evidence, and more than 2 times in 15% of trials.
- **Posteriors are recomputed from all admissible history at each test**, not
  accumulated across tests. Each test is kept as an evidence record, so the history of
  belief is visible. A second posterior is reported from data after registration only.
- **Supported** requires 90% and at least three windows where the condition held with
  the effect, so a single coincidence is never labelled supported.
- **Slow conditions are held back.** The catch-all lets the effect vary between
  six-hour stretches, which is so flexible that a slow drift is cheaper to explain as
  a single step. Measured on drifting null data, a condition that did nothing and
  changed once in 240 days was called supported in 44% to 69% of runs. Giving the
  catch-all a weekly scale as well cut that, but lost most of the power to find real
  causes. Instead, a condition that changed fewer than 16 times in the range is
  neither supported nor refuted (`too_slow`); at 16, the rate is at most 5%. `after`
  is exempt, because a change point changes once by definition, and so still carries
  the risk the hold removes elsewhere.
- **Causes outside the system** are `calendar` conditions: months, weekdays and hours
  in the host's local time, and day length and the sun from the site's latitude and
  longitude (NOAA's low-precision formulas, to a minute or two). They pass through
  the same comparison as any other condition. A season changes too few times in a
  year to pass the hold, so it shows its probability long before it can be called
  supported.
- **Priors** are a relative weight per hypothesis, equal by default, with the
  candidates of one source sharing one unit (4.5). Base rates from packs are not
  built.
- **Interventional evidence** comes from stretches reported as deliberately held on
  or off. It is judged against predictions fixed by the untouched data: forced windows
  should match untouched windows of the same kind if the condition is a cause, and
  the pooled data if it is not. A verdict needs three forced windows, overrides the
  observational status, and is the only way a hypothesis's basis becomes
  interventional.
- **Not built:** feeding confirmed hypotheses back into priors and topology (5.5), and
  control for confounders other than time of day.

### 5.5 Learning over time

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

As built: every call is kept in the site's store (`llm_runs`: role, outcome, backend,
model, a digest of the instructions, and the tokens the provider reported, null where
it reported none), and published with what came of it as the `agent-work` feed
(`agentwork.py`, `docs/feeds.md`), in the shape the platform's services share for
their agents. Each of the three roles (`placing`, `causes`, `suggestion`) is shown its
last five decided proposals before it proposes again. That changes what the model is
told, never what decides: a role is still held to the history by `place.admitted`, and
a hypothesis is still decided by the tests. Not built: nothing reads the feed yet, and
whether the earlier decisions improve what is proposed has not been measured.

Each role has evaluation cases (`src/horae/evals/`, `docs/evals.md`): three a role, one
with an instruction planted in what it reads and one held out from anything that tunes
it. `horae eval` runs them on the configured LLM when a person asks; nothing runs them
automatically, since a run is paid for. They were run once on 2027-01-02, by Claude Code agents standing in for the
backend: nine of nine (`docs/evals-first-run.md`). A run through the real backend is still to do.

A `placing` case can be drafted from a role a person corrected (`horae eval-draft`,
`src/horae/evals/draft.py`): one call to the configured LLM, started by a person from the
command line through the API, never by the core. The draft counts once a person has read
and confirmed it (`horae eval-confirm`). Nothing is drafted for `causes` or `suggestion`,
whose proposals the tests decide. Drafting has not yet been run on a real model.

### 6.2 Time-series model (TimesFM)

Used for: forecasting and anomaly detection, and for counterfactual baselines ("what
would energy use have been without this change"), which is how an intervention's
effect is measured.

Which model is a setting, not a commitment. The TimesFM 3.0 weights are published for
"non-commercial and non-production use" (their licence, read 2027-01-01). That suits
the first deployment and would not suit a commercial one, so the comparison in replay
that open question 3 asks for is run with a permissively licensed model beside it.
The first review names Chronos.

### 6.3 The recommender, and learned models of the system

Two things were filed here together and are different. The *recommender* answers
"what should be tested or done next" and is in use. A *learned model of the system*
predicts or represents and never chooses; choosing is section 6.5.

**The recommender** is expected value of information. For each available test it
estimates how much the test is expected to shift the posterior over the rival set,
against its cost and risk. It needs no learned model and is fully explainable. As
built:

- It runs after every test of a rival set and keeps its recommendations current:
  tests, remedies, and a prompt to look further when the catch-all leads.
- A test's value is found by simulating its outcomes from each world's posterior
  predictive and measuring the expected drop in uncertainty about whether the
  condition is a cause, in bits. The same simulation gives the chance the test
  returns a verdict. Tests are ranked by bits per unit of effort.
- An association is given a 50% chance of being causal until tested, however strong.
  Without this the recommender would see nothing to learn from testing a hypothesis
  that watching already supports, which is exactly the case where a test matters most.
- Cost and risk come from the lever a domain pack declares. Risk is shown to the
  person but does not yet enter the ranking.

**Learned models of the system.** There have been two, and only the name joins them.

- *The JEPA built for planning* (6.5 step 3) predicted a room's readings over hours
  under a schedule of lever settings. Its encoder took every feature as one flat
  vector and its predictor was conditioned on levers, which fitted it to a room and
  not to an estate. It was deleted on 2027-01-01 (2.1).
- *The challenger of 4.10* would represent a whole site's signals, organized by the
  structure, to propose which move together and what state a part is in. It is not
  built, and is tried offline first.

What is known about the second kind (2027-01, `reports/Horae learned models at
scale.md`; most of it from 2026 preprints nobody has replicated):

- Learned models do overtake plain ones as data grows, for forecasting a signal, by
  pooling many like series into one model. None of the models that won predicts in a
  latent space, and in the best-documented one for telemetry, attention across
  signals was worth 1.6% of the loss.
- Nobody has published a learned model against a linear factor model at grouping
  signals, at any width.
- Joint-embedding models have by now been tried on server, spacecraft, industrial and
  engine telemetry benchmarks. Each needed an anchor to the observed values to keep
  from collapsing. None has been tested at the scale of a site, with events, or on a
  structure.
- Against the same architecture trained another way, the latent objective has won at
  one job: reading state and fault type through noise. It tied at forecasting and was
  worse at rolling forward.
- A corpus pooled over many units invites the encoder to learn which unit it is
  looking at and nothing else. Predicting changes and not levels, on residuals
  standardized per series, is the guard, and the share of latent variance that lies
  within a series is the check.

So the design it would be given: each series encoded by itself, attention across
series only along the structure, an anchor to observed values, a few million
parameters on one GPU, a base trained on no site's data (4.7), and no duty to project.

**What would let it into Horae**, all of these: the core has passed 4.10's own test
for going on; the layered baseline exists with its false-positive rate measured; on
the synthetic ecosystem the challenger beats the baseline and its twin at a width and
a history a real site has, and reports no more groups in the null world than the
baseline does; and the same holds on Horae's own history with causes planted. The
offline trial needs nothing unfrozen. Building the winner into the worker or the
core is new work, decided then.

*Not Aletheia's world model.* Aletheia, the platform's risk engine, also has a "world
model" (its DESIGN 10.6): the company's beliefs about the conditions that drive risk,
held as probabilities over years. Nothing of Horae's is that, or reads it;
what Horae sees reaches Aletheia only through its feeds (Aletheia #78), which is where
a projection goes too (4.10).

### 6.4 Where models run

Horae's core runs without a GPU. Every model is a network client behind its interface.

- **LLM**: a provider interface with three backends.
  - *Claude Code*, the preferred hosted route. Horae runs Claude Code headless as a
    subprocess on a machine logged in to the subscription, passes the prompt and reads
    back structured output. No tools are granted to it: it is used as a text-in,
    JSON-out model, and all evidence gathering stays in Horae.
  - *Anthropic API* by key, for when the subscription route is unavailable or rate
    limited.
  - *Ollama* on the GPU machine, for local use.

  All three are built. Claude Code is run with `--safe-mode`, no tools and a JSON
  schema; an API key in the environment is withheld from it so the subscription is
  used.

  All three return the same structured proposal format, validated against a schema,
  so the pipeline does not care which one answered. Subscription usage limits make
  the Claude Code backend unsuitable for bursts, so calls are queued and capped per
  hour, with fallback to another backend when configured. Authentication uses
  Claude Code's own OAuth login; Horae never handles the subscription credentials.
- **TimesFM**: Ollama serves language models, not TimesFM, so the GPU machine also
  runs a small forecast server that ships with this repository. The core falls back
  to the seasonal baseline when it is unreachable or a forecast fails, and says so in
  its health (`in_use`), because a server can be reachable and still too slow.
- **Forecast throughput, as built**: the first deployment found every hourly forecast
  of its ~600 series timing out. TimesFM's `per_core_batch_size` defaults to 1, so
  the server ran one series at a time, about 0.16 s each on an RTX 4090: 96 s for 608
  series against the core's 120 s limit, and live detection had quietly fallen back to
  the baseline. The server now batches (`HORAE_WORKER_BATCH`, 128), and the core sends
  `HORAE_FORECAST_BATCH` series per request and tries a timed-out request once more,
  so a request's time is bounded however many series a site has, and a replay is not
  lost to one slow answer.

LLM calls are infrequent (per anomaly, not per event) and forecasts are batched, so a
remote GPU adds no meaningful latency.

### 6.5 Decision layer

A world model and a decision model do different jobs.

- A **world model** (step 3, below) predicts what would happen under a candidate
  action. It has no notion of cost, comfort or risk, so it cannot say which outcome
  is better.
- A **decision model** chooses. It weighs predicted outcomes by what they are worth
  and picks an action. That needs a statement of what is valued, which no predictive
  model supplies.

The planner built in milestone 5 is a decision model, but a narrow one. It values
only information, ranks tests by bits per unit of effort, shows risk without using
it, ranks remedies by a fixed rule, and has no idea what a kilowatt-hour or a degree
of discomfort is worth. It cannot answer "test first, or just fix it?", because
information and action are not on one scale.

The decision layer closes that gap by stating what the site is trying to achieve as
*objectives* and choosing against them. There is deliberately no single currency:
comfort is not converted to money, and some things are not for sale at any price.
Steps 1 and 2 are in use and need no GPU. Steps 3 and 4 are frozen (2.1).

#### Step 1: objectives

A site declares three kinds of objective. Packs ship defaults; the user sets the
real ones. They borrow the working practice of service operations, which transfers
directly to a building.

| Kind | What it says | Example (HVAC) | Example (network) |
|---|---|---|---|
| **Limit** | A signal must never cross a bound. Not traded against anything. | No room below 32 °F: below that the pipes freeze and money is beside the point. | The gateway is never left unreachable by a test. |
| **Service-level objective** | A condition holds for at least a target share of a window. | The hall is between 68 and 72 °F for 95% of occupied hours each week. | Entities are available 99.5% of each 30 days. |
| **Budget** | A quantity summed over a period stays under a cap. | Heating and cooling use at most 900 kWh a month. | At most four deliberate tests a week. |

- **Each objective keeps its own units and its own horizon.** The window of a
  service-level objective and the period of a budget are the horizon over which an
  action's effect on it is counted. Nothing else sets a horizon.
- **A service-level objective implies an error budget**: the share of the window it
  is allowed to miss. A 95% weekly comfort objective allows about eight hours out of
  band. How fast that allowance is being used up, the *burn rate*, is what makes a
  problem urgent or not.
- **Objectives are built from signals**, the same ones hypotheses use (section 5.4), so anything Horae can measure can be given an objective, and "occupied
  hours" is itself a signal that gates when a comfort objective applies.
- **Occupancy is only as fine as the data.** It is resolved at the finest grain the
  incoming data supports. Where Horae cannot tell which of several zones someone is
  in, those zones are treated alike: all occupied or all not. A zone with no sensing
  of its own takes the answer for the building. As sensing is added, zones separate
  without any change to the objectives.
- **An objective that is not declared is not assumed.** With no objectives, Horae
  behaves as it does today.
- Each objective has a live status: where it stands, how much allowance or budget is
  left, and its burn rate.

#### Step 2: choosing against objectives

Objectives are ranked, not summed. The order is limits, then service-level
objectives, then budgets.

Service-level objectives are ranked most conservative first. Read concretely:

1. By what a miss costs, as the pack classes the objective: protecting the property
   and the people in it, then keeping things available, then comfort, then
   efficiency.
2. Within a class, the stricter target first.
3. Then whichever has less of its error budget left.

The user can set an explicit order, which replaces this. When candidates are still
level after ranking, the cautious one wins: do nothing over act, and a reversible
action over one that is not.

- **What an anomaly is worth.** An anomaly matters to the extent that it threatens a
  limit or burns an objective. One that touches no objective is reported as
  information. This is the triage rule the design has lacked.
- **What an action does** is predicted for every objective it touches, each over
  that objective's own horizon: the change in the chance of breaching a limit, in
  error budget burned, in budget spent. The result is a list of effects, shown as
  such. It is never collapsed to a score.
- **What is eligible.** A candidate is ruled out if it raises the chance of breaching
  a limit, or would use up what remains of an error budget or a budget, unless it is
  the way to protect a higher-ranked objective. Protecting a limit overrides every
  budget: when a room is heading for freezing, the energy budget does not get a vote.
- **What is chosen.** Among eligible candidates, including doing nothing: the one
  that most helps the highest-ranked objective that is at risk. Ties are settled by
  the next objective down. When nothing is at risk, the choice is whatever saves the
  most budget, and after that whatever teaches the most.
- **Tests spend error budget on purpose.** A test's cost is what it does to the
  objectives it disturbs: holding a fan on spends energy budget, holding heat off
  spends comfort allowance. A test is worth running when the action it would lead to
  differs by its result, and the improvement expected from choosing better exceeds
  what the test spends. Bits are still reported, but no longer rank.
- **How much tests may spend.** The starting point is 10% of an objective's error
  budget per window, and nothing in two cases: when the objective is burning faster
  than its budget allows, and when less than half of the window's budget is left.
  For a 95% weekly comfort objective that is about fifty minutes a week. The share is
  set per objective and is expected to move: up where tests have been cheap and their
  predictions accurate, down where they have not. Horae reports what each objective's
  tests spent and what they settled, so the number can be revisited on evidence.
- **Probability still applies.** A remedy's predicted effect is weighted by the
  chance that its hypothesis is a cause, with the 50% allowance while the evidence is
  only observational (section 6.3).
- **Real trades go to the person.** When two candidates each help one objective at
  the cost of another of the same rank, both are shown with their effects, and the
  person chooses. Horae does not invent an exchange rate.

This answers "test first, or just fix it?". A cheap, reversible remedy for a likely
cause of a fast-burning objective is taken at once. A costly one, or one whose
objective is in no hurry, is worth a test first.

#### Steps 1 and 2 as built

- Objectives are declared through the API and stored. Packs do not ship any:
  thresholds depend on the site and on its units, so a default would be a guess.
- Standing is recomputed every minute. A limit is at risk when a line through the
  last hour reaches the bound within six. A service-level objective is at risk when
  its burn rate is above one over both the last hour and the last six.
- Occupancy is whatever signals the objective's `when` names, any of which counts.
  Coarse or fine is therefore a matter of which entities the site lists.
- An action's effect on an objective is estimated from the windows the belief engine
  already has: how much more often, or by how much, the series is on the wrong side
  when the condition holds. It is weighted by the chance the condition is a cause.
- **Only objectives on the effect's own series are considered.** What an action does
  to objectives on other series would need a model of how series depend on one
  another, which is step 3.
- Urgency is a tier: a limit in trouble, then a service-level objective, then a
  budget, then a budget that is merely saved on. A remedy that harms an objective
  with nothing higher-ranked helped is withheld.
- "Act now" is a remedy of effort 2 or less for an objective in trouble. Otherwise
  the test is ranked above the remedy.
- Test spending counts the seconds out of bounds inside recorded test stretches in
  the objective's window, against its allowance.
- Every remedy marked done gets an outcome record: predicted change, the level in
  the six windows before, and the level in the six after.
- **Not built:** valuing a test by how much better the later choice would be (tests
  are still sized by bits, and gated by the allowance); a numeric risk on levers;
  changing the order of objectives with circumstances.

#### Step 3: planning over a world model

Frozen (2.1). What follows is as built and gets no new work.

For control (a setpoint schedule, say), the question is no longer which single action
but which sequence. The planner searches candidate sequences, asks a world model what
each would lead to, and carries out the first step of the best one, planning again as
new data arrives. "Best" is the same ordering as step 2, which here reads as a
constrained problem: use the least budget, subject to meeting the service-level
objectives, subject to never crossing a limit.

- The world model sits behind one interface: given recent state and a candidate
  sequence of lever settings, return a distribution over the signals that objectives
  are built from.
- The first implementation is a small thermal model fitted per zone by regression. It
  is the baseline, as the seasonal forecaster is for TimesFM. A JEPA was tried against
  it and has been deleted (below).
- Candidates come only from declared, actuated levers, within each lever's limits.
  Planning chooses among permitted actions and never widens what is permitted.
- A plan is carried out through the same approved-action path as everything else
  (section 7). Running it without approval is not planned.

#### Step 3 as built

The guide is `docs/planning.md`.

- **Interface** (`world/__init__.py`): given recent history, the drivers expected over
  the horizon and a batch of candidate schedules, return a mean and a spread for each
  target. A site declares a model as targets, drivers and levers; drivers are forecast
  by the seasonal baseline.
- **Baseline** (`world/linear.py`): each target one step at a time, linear in its last
  value, the drivers and the levers, fitted by least squares; its spread grows with the
  horizon by propagating the residual covariance. On a synthetic building it recovers the
  time constant, the heater's rise and its draw.
- **Check** (`world/backtest.py`): fitted on three quarters of the history, scored on
  the rest against assuming no change, with the coverage of its 90% band. Where its
  errors were larger than it said, its spread is widened by that ratio from then on.
- **Planner** (`world/plan.py`): candidates are on/off sequences of the declared levers
  with a minimum dwell. Ranking is lexicographic: expected steps past a limit, then
  each service-level objective's expected misses beyond what it may miss over the
  horizon, then budget used, then misses, then switches. Up to twelve choices are
  tried exhaustively; beyond that a cross-entropy search is followed by trying every
  single change. On small problems the search matched the exhaustive answer on every
  objective in all twelve trials, and in 200 trials on a building that needed nothing it
  proposed nothing.
- **Carrying out**: a plan is a recommendation of kind `schedule`, kept current at
  every step. Approval must name the plan's start, so a person cannot approve a plan
  that changed after they looked. It becomes actions at fixed times, ending with a
  restore. This departs from "carry out the first step and plan again": approval is
  per plan, so an approved plan is fixed and a better one is offered beside it.
- **Predicted against realized**: when a schedule's horizon has passed, its error and
  the coverage of its band are stored with it.
- **The JEPA experiment** (deleted 2027-01-01; last at commit `a7035df`). A learned
  world model ran behind the same interface on the GPU machine: an encoder of the last
  sixteen steps, a predictor that moved the latent state one step given that step's
  drivers and lever settings, trained to match a slowly-following copy of the encoder
  on the real future, with a read-out to the targets. Its weights were stored per site
  and sent with each request. It was admitted per target, only where its held-out
  error was at least 5% below the baseline's, and a plan made with it was re-scored by
  the baseline: if the baseline found it worse for any limit than its own plan, the
  baseline's plan was used.
- **What the experiment found**, on synthetic buildings only, three seeds each, twelve
  hours ahead. On a linear building the baseline won on both targets every time (room
  temperature error about 0.12 against 0.15 to 0.19). On a building with a heat pump that
  weakens in the cold and a wall that stores heat, the JEPA's temperature error was
  0.19 to 0.40 against the baseline's 0.37 to 1.24, and the baseline's 90% band held
  the truth as little as 5% of the time before widening. The JEPA was worse on the
  power reading throughout (25 to 122 against 20), which is exactly linear. It also
  predicted poorly for long stretches with the heating off in the cold, which the
  history rarely held: the reason a limit was never left to it alone. Training took
  10 to 15 seconds on a CPU.
- **Not built:** setpoints and other levers that are not on/off; adjusting an approved
  plan as it runs; carrying the drivers' forecast uncertainty into the bands; planning
  for objectives that apply only at certain times; a check of predictions under
  schedules unlike those in the history; anything on real data, or on a GPU.

#### Step 4: a learned decision model beside the rules

Frozen (2.1). What follows is as built and gets no new work.

A *decision model* in the current sense (Cloudflare's Clef, TypeSafe's Jev, NVIDIA's
Nemotron 3.5 Decision) reads a state once and returns a probability for each of a fixed
set of options, with no text. That is the shape of Horae's question "which of these
should a person take next?", so it is asked that question beside the rules, and held to
them.

- **Rules first.** The explicit rules above stay the decision model. The learned one
  chooses only among options they found eligible, and never permits, approves, makes
  executable, or sets the probability of an explanation.
- **Earned, not assumed.** Every question is logged with both answers and, later, the
  person's own choice. The learned model is used to order anything only in `rank` mode
  and only while it has matched the person's choices more often than the rules, by an
  exact one-sided test on the questions where the two disagreed. Even then it reorders
  only within one question and one urgency tier.
- **The log is the training set.** What the design called for before a learned policy
  ("enough logged decisions and outcomes to evaluate it offline against the explicit
  one") is what the decision log collects.

**As built** (`src/horae/choose/`, guide in `docs/deciding.md`):

- A client for the System One API shared by Clef and Jev, so either, or a self-hosted
  server, is a URL. Field names follow published tutorials; the provider schema pages
  could not be read from where this was built, so it reads answers strictly and logs
  anything it cannot read as an error.
- Modes `off`, `shadow`, `advise`, `rank`, set per site by `HORAE_DECIDER`. Asked in
  a background loop when a question's options change, capped per hour.
- The person's choice is the label: an option accepted, approved or done after the
  question was asked, or "wait" if every option was rejected. Questions nobody answers
  in fourteen days are dropped, and a newer question replaces an older unanswered one.
- The gate needs 30 labelled choices, 8 disagreements and p < 0.05. Measured on
  simulated choices: at most 5% admitted when no better than the rules; over 80%
  admitted after 60 choices when right 80% of the time against 55%.
- *Not built:* judging it on outcomes as well as on agreement; asking it about
  schedules; serving an open model (Clef weights, Nemotron 3.5 Decision) on the GPU
  machine behind the same API; fine-tuning from the log.

#### What is deliberately left out

- **A single currency.** Pricing comfort in money makes a freezing building look like a
  large bill. Objectives stay in their own units, and limits are outside any trade.
- **A learned policy in charge**, meaning one trained to output actions directly
  (reinforcement learning, decision transformers). They need far more trial and error
  than one site can safely provide, and they cannot give a reason for a choice.
  Choosing against explicit objectives over an explicit world model uses the data a
  site has, and every choice can be traced to a probability, a prediction and a
  stated objective. A learned model is therefore asked beside the rules and earns a
  say only on its record (step 4); it never replaces them or acts by itself.

#### Rules

- Objectives rank; they never permit. Levers, approval, rollback, caps and halt apply
  whatever the objectives say.
- A limit cannot be outranked, switched off by a budget, or spent by a test.
- Objectives are data the user can see and change, and every recommendation names the
  objectives it serves and the ones it costs.
- The LLM may explain a recommendation's effects. It does not set objectives or
  choose actions.

#### Checking it

- **Known answers.** Synthetic scenarios where the best action is known by
  construction: one where a limit must override a budget, one where testing first is
  right, one where it is wasteful, and one that is a real trade and must be handed to
  the person.
- **Predicted against realized.** After a remedy is carried out, the change actually
  seen in each objective is compared with what was predicted. It is logged from the
  first remedy on.
- **Status is right.** Compliance, remaining allowance and burn rate are checked
  against hand-computed values, including across a window boundary and through gaps
  in data. A gap counts as unknown, never as compliant.

## 7. Autonomy stages

| Stage | Horae may | Requires |
|---|---|---|
| 1. Advise | Query history, watch future data, report and recommend. | Nothing beyond read access. |
| 2. Approved | Run intervention tests and remediations after a person approves each one. | Action catalogue, approval flow, audit log, rollback for every action. |
| 3. Closed loop | Act alone inside an envelope set per action type. | Not planned: changing the estate is Nomos's (2.1). |

Design rules that apply from stage 1:

- Actions are declared in the domain pack with preconditions, blast radius, cost and a
  rollback. Horae cannot invent an action.
- Every recommendation is recorded with the posterior that justified it, so how often
  it was right can be counted.

### 7.1 As built

Frozen (2.1): changing the estate is remediation, which Nomos owns. What follows is
as built and gets no new work. Reporting a deliberate test stays in use.

Stage 2 is built for levers a pack marks as actuated, and is off unless
`HORAE_ACTIONS=approve`.

- **Approval is per plan, not per action.** The plan's actions are listed in full
  before anything happens, and one approval covers them. Asking for a separate
  approval of each of the seven steps of a test would train people to click through.
- **Horae publishes; a client acts.** An action asks for one typed operation from a
  fixed list, each with a defined undo (section 8.4). The client claims, carries out
  and reports, and applies its own allow-list. Horae holds no credentials. A plan is
  approved only if a connector in touch has registered that operation for the entity,
  and only such a connector may claim it.
- **Tests are randomized and self-recording.** The on and off windows are shuffled,
  aligned to window boundaries, and each held stretch becomes an intervention record,
  so an approved test ends in an interventional verdict without anyone reporting it.
- **Rollback.** Every action records the state the device was in before the plan. A
  test ends with a restore; any failure, refusal, timeout, cancellation or halt drops
  the remaining steps and issues a restore; a remedy can be rolled back on request.
  Horae will not act on a device whose state it has not seen.
- **Limits**: one plan per device at a time, a daily cap per device from the lever,
  optional preconditions from the lever, and a halt that blocks everything but
  restores.
- **Audit**: an append-only log of who approved, claimed, reported, cancelled and
  halted. Tokens can be named so that clients are told apart.
- **Not built:** multi-state devices such as thermostats, and detecting a device
  being changed by hand during a test. Acting without approval is not planned.

### 7.2 Roles, and agents from outside

Every token carries a set of roles, and each API route needs one.

| Role | Allows | Who holds it |
|---|---|---|
| read | Everything Horae has concluded, and the event stream | Dashboards, agents |
| ingest | Sending events, history and topology | Connectors |
| propose | Posing questions, adding hypotheses, asking for an investigation, reporting a test | Agents, people |
| execute | Claiming an action that is due, and reporting what happened | Connectors that actuate |
| approve | Deciding on recommendations, approving and cancelling plans, halting, setting objectives | People |

- **The rule this exists for:** an agent must not approve a plan it will carry out.
  A token for an autonomous agent is given no approve role.
- **A client that fronts a person**, such as the Home Assistant integration, may hold
  both approve and execute, because the approval it sends is a person's click. That
  is a deliberate grant, and the audit log shows which token did what.
- **Routes are denied unless mapped.** A route with no role assigned is refused, and
  a test fails if one is added without a mapping.

**External agents (MCP).** A model-context-protocol server is a thin adapter
over the API, in its own process so the core stays small. It exposes read, propose and
execute tools according to its token, and never an approve tool.

- An agent is held to the same rule as the built-in language model. A hypothesis it
  adds is compiled, grounded and tested like any other, with a shrunk prior. It
  cannot set a probability.
- Horae's data contains raw log text, and an agent usually has other tools. Tool
  results return templates and structured fields by default, with raw messages behind
  an explicit option, and mark them as untrusted.

**As built.** `horae-mcp` is in the kit package (`kit/src/horae_kit/mcp_server.py`),
on the official MCP SDK, and shares no code with the core. The guide is
`docs/agents.md`.

- Each tool is declared with the role it needs and the one API route it calls. A test
  walks that list against the role map and fails if any tool reaches a route that
  needs approve. There is also no tool for sending events or for reporting a test: an
  agent's word that it ran one should not make a hypothesis interventional.
- Over stdio the adapter has one token and offers only the tools its roles can use.
  Over HTTP it holds no token and passes each caller's own to Horae.
- Hypotheses offered through it are marked `agent`, and those on one question share
  one unit of prior, re-divided each time one is added.
- Every result carries a caution that its text is data. Log lines come back as their
  template, and only for templates matching at least five events; raw text is behind
  an option.
- Checked against a real server with the SDK's client in process, over stdio and over
  HTTP in both the current protocol and the older handshake, and once with Claude Code
  as the client.
- *Not built:* narrowing the tool list per caller over HTTP; TLS; a way for the API to
  tell an agent's token from a person's, so that the shared prior could be enforced on
  direct API calls as well; pushing news to an agent.

## 8. Domain packs

### 8.1 HVAC

- **Sources**, all pushed by the external Home Assistant integration: HVAC running
  status, thermostat setpoint and mode, indoor temperature and humidity at several
  locations, outdoor temperature and humidity, power usage, and door and motion
  sensors (from UniFi Protect, by way of Home Assistant).
- **Occupancy** is inferred from the door and motion sensors, per room. Coverage is
  partial and will grow, so occupancy is held as a belief with its own confidence,
  and a room with no sensor is "unknown", never "empty".
- **History**: about 90 days at full resolution can be back-filled, which is enough
  to detect short cycling in the past. It covers one season at most, so
  seasonal priors start weak and the pack should say so in its reports until a full
  heating and cooling cycle has been observed.
- **Topology**: Home Assistant does not describe which equipment serves which space,
  so the pack declares it in a small config file: rooms, the sensors in each, and the
  unit that conditions them. Entity names follow Brick terms so a fuller model can
  replace it later.
- **Hypothesis templates**, limited to what these signals can distinguish: failure to
  reach setpoint, short cycling, falling capacity (longer runtime for the same
  temperature change at the same outdoor conditions), a room that lags or overshoots
  the others, sensor drift against neighbouring sensors, humidity not falling during
  cooling, power draw out of line with running status, an exterior door left open
  while conditioning, and conditioning rooms that are unoccupied.
- **Actions**: switching a device on and off for an approved test or remedy (7.1,
  frozen). Setpoint and schedule changes are not planned.
- **Objective**: energy per degree-day at held comfort.

### 8.2 SRE

The first target is a site's network and the automation platform that depends on it.

- **Sources**
  - *UniFi* (the gateway is a UCG Fiber), by two routes. Device syslog goes straight
    to Horae's syslog listener. Device and client state (connected, signal, uplink,
    throughput) comes through Home Assistant's UniFi integration, forwarded like any
    other entity. A direct poller with a read-only gateway account is deferred until
    something is found missing from the Home Assistant route.
    Syslog is kept direct on purpose: Home Assistant is itself a monitored target, so
    Horae must still see the network when Home Assistant is down.
  - *Home Assistant*, pushed by the external integration: its error log, integration
    load and setup failures, entities becoming unavailable, restarts, and version
    updates of the core and of integrations.
  - *Change events* from both: firmware and software updates, configuration changes,
    restarts.
- **Topology**: UniFi supplies gateway, switches, access points and the clients on
  each. Home Assistant supplies integrations, their devices and entities. Joining the
  two (which Home Assistant device is which network client) is the valuable part,
  since it lets Horae explain an unavailable entity by a network event.
- **Hypothesis templates**: internet uplink degraded, access point or switch port
  failing, poor signal or roaming for a client, address conflict or lease exhaustion,
  a firmware or software update broke something, a cloud service an integration
  depends on is down, a device dropped off the network.
- **Actions**: none, and none planned.
- **Objective**: time to correct root cause, and fewer hours of unavailable entities.

This target also links the two domains: a thermostat that goes unavailable is an SRE
event that degrades HVAC data, and Horae should treat a gap in data as evidence about
the network, not about the equipment.

### 8.3 As built

Packs are JSON files of *levers*. A lever matches a kind of condition (and optionally
entity patterns) and states how it is set, the effort, the risk, whether it can only
be undone, and the remedy to suggest. The `physical` pack covers openings, switchable
devices and thermostats; the `reliability` pack covers undoing a change; the
`security` pack covers physical security (section 8.5). Each pack
also lists its kinds of entity, and a lever matches an entity by the kind its
connector declared or, failing that, by the shape of its id. Hypothesis
templates, priors from base rates, and a hand-written equipment-to-room topology are
not in the packs yet.

### 8.4 Connectors and packs

The first integration fused three things that are better kept apart.

- **A connector, one per system.** An API client that runs outside the core and holds
  that system's credentials. It plays up to four parts: send events, declare topology,
  report changes, and carry out actions.
- **A domain pack, one per domain**: physical systems, reliability, security. It holds
  the vocabulary: kinds of entity, levers, the operations a lever needs, and templates
  for objectives and hypotheses. It names no vendor.
- **One contract** that both follow: the event shape, the entity kinds, and a list of
  operations.

A connector maps its system into a pack's vocabulary, so adding a system is a mapping
and not a change to the core.

| System | Events | Topology | Changes | Actions | Pack |
|---|---|---|---|---|---|
| Home Assistant | Yes | Yes | Yes | Switch devices | Physical |
| UniFi Network | Yes, and detections | Yes | Some | None (blocking a client, later) | Reliability, security |
| UniFi Protect | Sensors, cameras, doorbells | Devices and areas | Firmware, arming | None | Security, physical |
| GitHub | Workflow runs | Repositories, services | Merges, deploys | Revert, re-run | Reliability |
| Terraform | Applies | The state graph | Plan diffs | Roll back | Reliability |
| AWS | Metrics, logs | Resource graph | CloudTrail | Scale, restart | Reliability, security |
| Panther | Alerts | None | None | None | Security |
| CrowdStrike | Detections | Hosts | None | Contain a host | Security |

Three things make this cheap to extend:

1. **A connector kit**: a small library with what every connector needs (batching,
   retry, back-fill, the stream, the action loop), so a new one is mostly mapping.
2. **A wider operation list.** Typed operations such as scale, restart, revert a
   change and isolate a host, each with a required undo.
3. **Connectors register what they can do**, so a recommendation is marked executable
   only if a connected system can carry it out.

**As built.** The contract is `docs/connectors/README.md`, and `GET /v1/contract`
serves its lists.

- *Operations* (`operations.py`): `set_state`, `set_value` and `scale` are undone by
  the same operation with the value from before; `isolate` and `release`, and
  `revert_change` and `reapply_change`, undo each other; `restart` has no undo and so
  is in the contract but can never be planned. A lever names the operation it needs.
  The built-in levers still only use `set_state`: the others have no lever, and
  nothing has carried one out.
- *Registration* (`connectors.py`): a connector posts its system, version, parts and
  capabilities (operation and entity patterns) and repeats it as a heartbeat. After
  fifteen minutes of silence it is not counted on. `executable` follows the connectors
  in touch, refreshed when one registers and every 30 seconds; approval checks again.
  Claiming rests on what was registered, not on the heartbeat, so that a restore is
  never held up by a missed one.
- *Kit* (`kit/`, the package `horae-kit`): client, forwarder, back-fill, action loop
  and a `Connector` that ties them together. It shares no code with the core and is
  tested against a real server.
- *Packs* were renamed from `hvac` and `network` to `physical` and `reliability`, and
  list entity kinds. A site with its own pack of the old name keeps working, but it no
  longer replaces the built-in one.
- *Home Assistant* is one page under the contract.
- *Not built:* connectors other than Home Assistant's and Nomos's (10.1); levers for
  the new operations;
  templates for objectives and hypotheses in packs; any check that a connector's
  claimed version or system is true, beyond its token.

Packs are vocabularies, not silos. A thermostat going offline is a network event, and
the value is in seeing across them. Separation is the job of sites (section 4.7).

### 8.5 Security operations

Deferred because the data is adversarial (an attacker can shape the evidence) and
ground truth is scarce. The core should not assume benign data: evidence carries its
source, and sources can be weighted for trust.

Deliberate tests still have a place. A real attacker cannot be experimented on, but a
penetration test or a red-team exercise is a deliberate, known stimulus, and stands to
security as a load test stands to reliability. It is the interventional evidence of
this domain: a claim such as "this detection fires on lateral movement" is tested by
running the technique on purpose and recording the stretch, exactly as a test stretch
is recorded for a switch. To be worked out when the security pack is built:

- an exercise as a planned, approved intervention with a scope and a window;
- telling its traffic apart from the real thing, so one is not mistaken for the other;
- the same for load tests and fault injection in the reliability pack.

**As built.** The `security` pack exists. It began with physical security: kinds for motion sensors, cameras and
what they recognise, doorbells, locks, sirens, tamper and leak reports. A door contact
stays an `opening` in the physical pack, since one thing has one kind and packs are
vocabularies. A declared kind now outranks the shape of an id when a lever is chosen.

- Its levers are a walk test of a motion sensor, a lock and a siren, and none is
  actuated: a plan never unlocks a door or sounds a siren. A leak or a tamper report
  has no lever, because nothing can set it.
- The walk test is this domain's deliberate test in its simplest form: the stimulus is
  a person walking, reported as an intervention like any other.
- UniFi Protect is the first system mapped onto it (`docs/connectors/unifi-protect.md`),
  either through Home Assistant or by a connector of its own. The connector is a brief,
  not code, and has not been run against a controller. It sends no images, faces or
  plates.
- **Network security** was added next. A network client stays a `host`. The pack
  gains `network`, `account` and `policy`, and three more by-hand levers: contain a
  host by blocking it, switch a rule, disable an account. Detections, firewall blocks
  and logins are events on the host or account they concern. UniFi Network is the
  first system mapped onto it (`docs/connectors/unifi-network.md`): by syslog, which
  Horae already takes, through Home Assistant, or by a connector of its own.
- Containment is recommended, not carried out. The `isolate` and `release` operations
  are in the contract but the lever is not wired to them: that needs a way to say that
  "connected" is undone by blocking, and guards against isolating the gateway or
  Horae's own machine.
- *Not built:* carrying out containment; host security (endpoint detections);
  exercises with a scope and a window; weighting a source by how far it can be trusted; templates for
  security objectives such as camera availability.

## 9. Evaluation

- **SRE**: the first network has no labelled incidents, so evaluation has two parts.
  Public root-cause benchmarks with labelled causes test the core offline. On the
  real network, faults are injected by hand (unplug an access point, block a client,
  disable an integration) and logged as ground truth. Metric: correct cause ranked
  first or in the top three.
- **HVAC**: faults injected in simulation or on real equipment (for example, forcing a
  damper), plus measured energy against a TimesFM counterfactual.
- **Calibration**, in both: when Horae says 80%, it should be right about 80% of the
  time. This matters more than top-1 accuracy because a person acts on the number.
- **At scale**: a statistical method is run on synthetic data at growing width and
  length of history, with a null world for its false-positive rate (4.10), so that
  what holds on 600 series is not assumed of 60,000.
- **Ablations**: the LLM and the forecaster each against its baseline, and a learned
  dependence model against the layered baseline and against its reconstruction twin.

## 10. Implementation sketch

- **Language**: Python. TimesFM and the Drain implementation are both Python, and
  single-node volume does not need more. Ingest is the piece most likely to be
  rewritten in a compiled language.
- **Process model**: one core process with an internal async bus between stages, plus
  the forecast server on the GPU machine. Model calls are asynchronous so a slow or
  unreachable model cannot stall ingest.
- **Packaging**: a container image and a compose file for the NAS, with the stores on
  a mounted volume. The forecast server is a second image for the GPU machine.
  Claude Code runs on the NAS host or in the container with its login mounted in.
- **Resource budget**: the NAS (Celeron, 8 GB, shared with dev work) sets the limit.
  - The core targets under 2 GB of memory, with an explicit cap on the columnar
    store's memory and spill to disk beyond it.
  - On the NAS, inference is limited to closed-form conjugate updates and the seasonal
    baseline forecaster. These are cheap enough to run per event.
  - Anything heavy (TimesFM, fitting a learned model) is sent to the GPU machine, so
    the forecast server there is a general compute worker.
    When it is unreachable the work queues; the core keeps ingesting and updating
    conjugate models.
  - Retention, batch sizes and the number of series forecast are configurable.
- **Interfaces**: `Source`, `Store`, `Forecaster`, `LLMProvider`, `Proposer`,
  `Likelihood`, `Planner`, `Actuator`. Domain packs and models implement these.

### 10.1 API

The HTTP API is the only way in or out, and is versioned from the start because an
external integration depends on it.

The OpenAPI document Horae serves at `/v1/openapi.json` is authoritative. Ingest,
back-fill, events, templates, series, anomalies, replays, rival sets, hypotheses,
recommendations, interventions, actions, the audit log, the event stream, objectives,
outcomes, connectors, world models, decisions, entities,
relations and health exist today.

| Area | Path | Purpose |
|---|---|---|
| Ingest | `POST /v1/events` | Push events and readings, singly or in batches. |
| Back-fill | `POST /v1/backfill` | Load history in bulk without raising live alerts. |
| Events | `GET /v1/events`, `GET /v1/templates` | Read stored events and the log templates mined from them. |
| Series | `GET /v1/series`, `GET /v1/series/{id}` | List series and read one on its bucket grid. |
| Replay | `POST /v1/replays`, `GET /v1/replays/{id}` | Run detection over history, optionally with injected faults. |
| Entities and topology | `/v1/entities`, `/v1/relations` | Declare and read entities and their relations. |
| Anomalies | `GET /v1/anomalies`, `GET /v1/anomalies/{id}` | List and read detected anomalies. |
| Investigate | `POST /v1/anomalies/{id}/investigate` | Propose hypotheses for an anomaly and test them. |
| Suggest | `POST /v1/rival-sets/{id}/suggestions` | Offer a cause in words, to be written down as hypotheses. |
| Hypotheses | `/v1/rival-sets`, `/v1/hypotheses` | Pose an effect and its candidate causes; read each hypothesis's posterior, rivals and evidence. |
| Recommendations | `/v1/recommendations`, `/v1/levers` | List recommended tests and actions with reasons; accept, reject or mark them done. List the declared levers. |
| Objectives | `/v1/objectives`, `/v1/outcomes` | Declare limits, service-level objectives and budgets and read their standing; read what each remedy was predicted to do and what was seen. |
| Interventions | `/v1/interventions` | Report a stretch in which a condition was deliberately held on or off. |
| Action requests | `/v1/recommendations/{id}/approve`, `/v1/actions`, `/v1/audit` | Approve a plan; list, claim and report its actions; halt everything; read the audit log. |
| Subscriptions | `GET /v1/stream` | A server-sent event stream so a client hears about anomalies, tests, recommendations and actions without polling. Events are notices carrying ids, not records, and are not replayed. |
| Connectors | `/v1/connectors`, `GET /v1/contract` | A connector registers its system, parts and what it can carry out; read who is in touch, and the contract's parts, entity kinds and operations. |
| Decision model | `GET /v1/decider`, `GET /v1/decisions` | How the learned decision model is used and its record against people's choices; the decision log. |
| World models | `/v1/world-models`, `.../fit`, `.../predict`, `.../plan` | Declare what to predict and which levers a plan may use; read how well it predicts held-out history; ask what a schedule would lead to; plan. |
| Health | `GET /v1/health` | Status of stores, model backends and ingest lag. |

Horae never reaches into the target system. At stage 2 it publishes an
action request, and the client (the Home Assistant integration, for HVAC) performs it
and reports back. This keeps actuation credentials out of Horae.

Authentication is a bearer token per client.

**Feeds for the platform (as built).** Horae is one of four systems in a platform
with Nomos (inventory and posture), Pallas (policy) and Aletheia (risk). Those
integrate only by pulling each other's feeds in one shape (Pallas's
FEED-CONVENTION.md), and Horae now publishes in it, outside `/v1` at
`/feeds/v1/{feed}/snapshot` and `/changes` (`docs/feeds.md`). Changes come a page
at a time (`limit`, default and most 10,000, and a trailer with `more`), as
FEED-CONVENTION v0.3 fixes, and the feeds pass the family's conformance kit
(`tests/feedcheck.py`, a copy of the one kept in Pallas). The Nomos connector
follows Nomos's pages the same way.

- `anomalies` has one record per live anomaly, published when it opens and
  retired when it closes. Each names the Nomos system it belongs to (an entity's
  `nomos_system` attribute, else the first of the site's `nomos_systems` rules by
  entity pattern, source, kind or area, else `null`, never the site's default,
  which is given apart as `site_system`) and the entity's MAC, the keys by which
  Nomos and Aletheia attach it. `nomos_events` names the Nomos inventory changes
  sent for the same entity shortly before, so a reader sees one event, not two.
- The first feed is `readings`: open anomalies, anomalies opened in the last day,
  and each objective's standing and remaining allowance, as numbers a risk register
  reads as indicators. Horae says nothing about risk; the reader decides which
  condition an indicator measures.
  Since 2026-12-12 (Aletheia DESIGN 10.9) the two anomaly counts are also kept
  for each Nomos system the site can attach an entity to, by the same rule
  `anomalies` uses (`horae:{site}:system.{sys}.anomalies.open`), and every count
  says what it `counts` in the `anomalies` feed's own fields, so Aletheia can
  weigh an anomaly a registered indicator already counts once.
- Lines are kept in the site's own store (`feed_lines`), one sequence across the
  site's feeds, written on the write thread every minute after the objectives are
  refreshed, and only for a reading that changed. Snapshots as of a past time,
  repeatable changes, a trailer cursor, `null` for what is not known, and `retire`
  for a record that ended all follow the convention.
- Readers are service clients of any OpenID Connect provider (`HORAE_OIDC_ISSUER`),
  each granted one site's feeds by name. Their tokens are accepted on the feeds and
  nowhere else, so a reader can never ingest, propose or approve. A Horae token with
  `read` also reads its site's feeds. The site still comes from the grant, never the
  request.
- Nomos's `inventory-changes` comes back in through a connector, `horae-nomos` in
  the kit (2026-12-09), since the API stays the only way in: each event is a
  `change` from source `nomos`, on the Horae entity with the device's MAC where
  there is one and otherwise `nomos:<system>`, so the statistical candidates of an
  investigation include what Nomos saw join, leave or change. The snapshot goes in
  as back-fill, and members a system already had when confirmed are not sent.
- *Proposed:* a `projections` feed (4.10).
- *Not built:* a feed of hypotheses and their posteriors; Nomos assigning system
  ids back to Horae (they are set by hand or by a connector).

## 11. Milestones

1. **Skeleton** (done): event model, stores, HTTP and syslog ingest, back-fill, read API,
   template mining. OTLP ingest follows when a source needs it.
2. **Detect** (done): baseline and TimesFM forecasters, anomaly records, replay harness.
3. **Believe** (done): hypothesis records, likelihood library, rival sets, posterior updates
   from historical queries.
4. **Propose** (done): statistical candidate generation, then LLM proposals compiled to
   hypothesis records.
5. **Decide** (done): value-of-information planner, recommendations with reasons. Stage 1
   complete in both domains.
6. **Act** (done for switchable devices; frozen, 2.1): action catalogue, approval flow, audit and rollback. Stage 2 in HVAC first.
7. **Objectives** (done): limits, service-level objectives and budgets declared per site;
   their live status and burn rate; anomalies triaged and remedies and tests chosen
   against them; predicted-against-realized effect logged for every remedy
   (section 6.5, steps 1 and 2). No GPU or new data needed.
8. **Sites and roles** (done): one runtime and one set of stores per site; tokens that
   carry a site and roles; every route mapped to a role (sections 4.7 and 7.2).
9. **Connectors** (done): the contract, a connector kit, typed operations with undo, and
   connectors registering what they can do; the Home Assistant brief reduced to one
   page under it (section 8.4).
10. **Agents** (done): a model-context-protocol server over the API, with read, propose and
    execute tools and no approve tool (section 7.2).
11. **Plan** (done, on synthetic data; frozen, 2.1): the world-model interface with a fitted thermal baseline, planning over
    it, and a JEPA experiment against that baseline, since deleted (2.1), per site
    from the start
    (section 6.5, step 3).
12. **Long history** (done): hourly and daily tiers kept after raw events go, a time
    zone per site, safe retention, aliases for renamed series, and a route for a
    connector to back-fill hourly summaries (section 4.8). Then the 16-switch hold is
    measured again on daily windows over years.
13. **Context** (proposal, after 12): context series computed from time and location,
    used first as a control and a smooth yearly rival in hypothesis tests; detection
    with the context part taken out; declared schedules sent by connectors. Each
    statistical step needs its known-answer test and measured false-positive rate
    (section 4.9).
14. **Ecosystem model** (proposal): one model per site of structure, behaviours and
    failure modes, driving detection, explanation and projection, in the seven steps
    of section 4.10. Steps 4 to 7 wait on the result of steps 1 to 3. Steps 1 to
    3 are built: placing, the detectors for drains, fills and silence, and settling,
    the last in shadow by default. On the first deployment (2026-12-29, placing on,
    settling in shadow for a week) 125 of 363 questions would end explained or
    expected, against 8 supported in 279 before; faults injected in replay that
    detection could see were found 391 times in 401, and 995 times in 1,042 once
    the injection was made fair. Of step 4, grouping is built as a report. The
    dependence model of step 5 is a layered linear baseline first; a learned
    challenger is tried offline on a synthetic ecosystem and is not a step (4.10,
    6.3).

## 12. Risks

| Risk | Mitigation |
|---|---|
| Spurious correlations presented as causes | Section 5.3; observational and interventional evidence are labelled separately. |
| LLM invents dependencies | Proposals must compile to a testable form and are grounded in topology. |
| Two domains slow the first version | Share the core, keep each pack thin, and cut SRE actions from early stages. |
| Topology is missing or wrong | Treat edges as beliefs with their own confidence; learn them from confirmed hypotheses. |
| A learned model yields nothing useful | Every job has a plain model that is the product path; a learned one is used only where it beats it (4.10). |
| A learned model is credited with what pooling, architecture or an anchor did | It is run against its own architecture trained by reconstruction, on a synthetic world with a null (4.10). |
| What works on 600 series fails on 60,000 | A method is tested at growing width and history before it is called done (9). |
| A shared model leaks one site to another | Nothing fitted to a site leaves it, a shared base is trained on no site's data, and a request holds one site's series (4.7). |
| The world model is wrong about a real building | Its held-out error and band coverage are reported, an overconfident band is widened, every plan needs approval, and each is scored against what happened. |
| Objectives are set badly | They are visible and editable, none is assumed, and each shows its live status, so a target that is never met or never threatened is obvious. |
| Serving a stated objective harms an unstated one | Objectives rank but never permit: levers, caps, approval and rollback apply regardless. |
| A budget is protected at the cost of something that matters more | Objectives are ranked, limits first, and a limit overrides every budget. |
| An action causes harm | Declared actions only, approval of each plan, rollback required, a halt. |
| A season is taken for a cause, or a cause for a season | Slow conditions are held back until they repeat (5.4); daily windows are compared within the same month, so a season alone is untestable by watching (4.8); context can be held steady as a control; a cause outside the system is never more than associated (4.9). |
| Moderate drift over years passes for a monthly cause | Measured at about 16% for counts (4.8); the smooth yearly rival and context as a control (4.9) are the remedy to try. |
| Long history outgrows the NAS | Raw events age out; summaries are small and measured before defaults are fixed; the hourly tier's length is a setting (4.8). |
| Summaries silently lose detail a test needs | A read names its tier; a condition finer than the tier is refused, not smeared (4.8). |
| The ecosystem model adds weight without fixing the core | Its first three steps are judged on the first deployment before the rest is built (4.10). |
| A signal with no role hides something real | It is still stored and can be a candidate cause; giving it a behaviour is one change, by a person, a pack or a tested proposal (4.10). |
| A projection is taken for more than it is | A projection is evidence with its counts and the length of the watch, never a probability of failure; Aletheia forms the belief (4.10). |

## 13. Open questions

None outstanding for milestone 1. To revisit once there is real data:

1. Is the Home Assistant route enough for UniFi data, or is the direct poller needed?
2. Does the core stay inside its memory target on the NAS at real event volume?
3. Does TimesFM beat the seasonal baseline by enough to justify the GPU dependency?
   Its licence makes the forecaster itself an open choice (6.2).

For the decision layer (section 6.5), to revisit once objectives have run on real
data:

4. Is 10% of an error budget the right share for tests to spend, objective by
   objective?
5. Does ranking by class, then strictness, then remaining budget give the order a
   person would choose, or do sites end up setting an explicit order anyway?
6. Should the order be allowed to change with circumstances, such as nobody being
   on the premises?

For long history and context (sections 4.8 and 4.9):

7. Are hourly and daily tiers enough, or do some series need a weekly or monthly tier
   to stay cheap over decades?
8. Measured for daily windows (4.8): the switch count is not what matters there; the
   yearly cycle is, and comparing within months handles it. Open: does a smooth
   yearly rival let a season be tested at all, and remove the 16% at moderate drift?
9. Is taking the context part out before forecasting enough for detection, or does
   TimesFM do better given context directly, where its version supports that?

Ideas 10 and 11 (a wider world model; explaining hypothesis tests) were taken up in
4.10.

From the literature reviews (`reports/`), recommended there and not yet decided:

12. "Supported" is a 90% posterior, re-tested every hour. That is not a 10% error
    rate, and testing until the bar is crossed raises it. The first review's repair is
    to calibrate against negative controls, conditions drawn from unrelated entities
    at the same site, and to report the measured false-support rate beside each
    posterior.
13. Each stage has its own known-answer test, and the guarantees do not compose. What
    is the rate of wrong explanations from end to end, on replays with causes planted
    and on replays with none?
14. At what width and length of history does a learned dependence model first beat the
    layered baseline, if it does, and does the latent objective beat its twin (4.10)?

## 14. Prior work consulted

- Horae's own reviews, with the notes behind them (2027-01-01):
  `reports/Horae modeling literature review.md` and
  `reports/Horae learned models at scale.md`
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
