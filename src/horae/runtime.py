"""Owns the stores and background tasks for one running Horae core."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, TypeVar

from horae import agentwork, llm, packs, place
from horae.act import Actions
from horae.belief.service import Beliefs
from horae.choose import DecisionError
from horae.choose.service import Decider
from horae.choose.systemone import Limited as DecisionLimited
from horae.choose.systemone import SystemOne
from horae.config import Settings
from horae.connectors import Connectors
from horae.decide import Planner
from horae.detect import DetectConfig, Detector
from horae.feeds import Publisher
from horae.forecast import FallbackForecaster, Forecaster, RemoteForecaster, SeasonalBaseline
from horae.group import Groups
from horae.heartbeat import Heartbeats
from horae.history import History
from horae.ingest.syslog import SyslogServer
from horae.models import EventIn, IngestResult
from horae.normalize import Templater
from horae.objectives import Objectives
from horae.pipeline import Pipeline
from horae.place import Placer
from horae.propose import PROPOSAL_SCHEMA, SUGGEST_PROMPT, SYSTEM_PROMPT, Proposer
from horae.rates import Rates
from horae.replay import Injection, run_replay
from horae.series import zone
from horae.settle import Settler
from horae.store import EventStore, MetaStore
from horae.stream import Broker
from horae.world import NotFitted
from horae.world.service import REFIT_AFTER, Worlds

log = logging.getLogger(__name__)

# Placing: first a little after starting, then a few times a day.
PLACE_FIRST = 120
PLACE_EVERY = 6 * 3600
PLACE_ASK_EVERY = 1800  # one call to the LLM about unplaced series, while any wait
T = TypeVar("T")


def _earlier(decisions: list[dict[str, Any]]) -> str:
    """Earlier decisions as the causes prompt carries them: one line of JSON,
    marked as data like everything else the model is given."""
    return (
        "<earlier_decisions>  (how hypotheses you proposed before for this site fared when tested)\n"
        + json.dumps(decisions, ensure_ascii=False)
        + "\n</earlier_decisions>"
    )


class Runtime:
    def __init__(self, settings: Settings, site: str = "default"):
        self.settings = settings
        self.site = site
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.events = EventStore(
            settings.data_dir / "events.duckdb",
            memory_limit=settings.duckdb_memory_limit,
            threads=settings.duckdb_threads,
        )
        self.meta = MetaStore(settings.data_dir / "meta.sqlite")
        self.stream = Broker()
        self.meta.listener = self.stream.publish
        self.templater = Templater(self.meta)
        self.pipeline = Pipeline(self.events, self.meta, self.templater)
        # All writes go through one thread: the template miner is not
        # thread-safe and DuckDB wants a single writer.
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="horae-writer")
        self.syslog: SyslogServer | None = None
        self._retention: asyncio.Task | None = None

        self.zone = zone(settings.timezone)
        self.detect_config = DetectConfig(
            zone=self.zone,
            bucket=settings.bucket_seconds,
            horizon=settings.forecast_horizon,
            history_days=settings.history_days,
            threshold=settings.detect_threshold,
            min_buckets=settings.detect_min_buckets,
        )
        self.baseline = SeasonalBaseline()
        self.remote: RemoteForecaster | None = None
        self.forecaster: Forecaster = self.baseline
        if settings.forecast_url:
            self.remote = RemoteForecaster(
                settings.forecast_url,
                settings.forecast_token,
                settings.forecast_context,
                batch=settings.forecast_batch,
            )
            self.forecaster = FallbackForecaster(self.remote, self.baseline)
        self.detector = Detector(self.events, self.meta, self.forecaster, self.detect_config)
        self._detect: asyncio.Task | None = None
        self.history = History(self.events, self.zone, settings.keep_hourly_days, settings.keep_daily_days)
        self.beliefs = Beliefs(
            self.events,
            self.meta,
            settings.bucket_seconds,
            settings.history_days,
            settings.latitude,
            settings.longitude,
            self.zone,
            self.history,
        )
        self._believe: asyncio.Task | None = None
        packs_dir = Path(settings.packs_dir) if settings.packs_dir else None
        self.levers = packs.load(packs_dir)
        self.entity_kinds = packs.kinds(packs_dir)
        self.placer = Placer(
            self.events,
            self.meta,
            place.behaviours(packs.read(packs_dir)),
            mode=settings.placing,
            history_days=settings.history_days,
        )
        self.rates = Rates(self.events, self.meta, history_days=settings.history_days)
        self.settler = Settler(
            self.meta,
            mode=settings.settling,
            quiet_days=settings.settle_quiet_days,
            roles=settings.placing != "off",
        )
        self.heartbeats = Heartbeats(self.events, self.meta, history_days=settings.history_days)
        self.groups = Groups(self.meta, history_days=settings.history_days, zone=self.zone)
        self._place: asyncio.Task | None = None
        self.planner = Planner(self.meta, self.levers, actions_enabled=settings.actions == "approve")
        self.planner.zone = self.zone
        self.connectors = Connectors(self.meta)
        self.planner.connectors = self.connectors
        self.objectives = Objectives(self.meta, self.beliefs.ctx)
        # What the platform's other systems read of this site (docs/feeds.md).
        self.feeds = Publisher(
            self.meta,
            self.objectives,
            site,
            settings.detect_enabled,
            settings.nomos_system,
            systems=settings.nomos_systems,
            events=self.events,
            lookback=settings.propose_lookback,
        )
        self.planner.objectives = self.objectives
        self._objectives: asyncio.Task | None = None
        self.actions = Actions(self.events, self.meta, self.beliefs, self.planner, settings.actions)
        self._act: asyncio.Task | None = None
        self.worlds = Worlds(self.meta, self.beliefs.ctx, self.objectives, self.planner)
        self._world: asyncio.Task | None = None
        model, self.decider_error = None, None
        if settings.decider != "off":
            try:
                model = DecisionLimited(
                    SystemOne(settings.decider_url, settings.decider_key, settings.decider_model),
                    settings.decider_max_per_hour,
                )
            except DecisionError as exc:
                # A misconfigured decision model must not stop anything else.
                self.decider_error = str(exc)
                log.error("decision model unavailable: %s", exc)
        self.decider = Decider(self.meta, self.objectives, model, settings.decider)
        self._decide: asyncio.Task | None = None
        self._planned: dict[int, int] = {}  # world model id -> the step it was last planned at
        # Every test of a rival set is followed by a fresh look at what to recommend.
        self.beliefs.on_evaluated = self.planner.plan
        self.proposer = Proposer(self.events, self.meta, self.beliefs, settings.propose_lookback)
        self.proposer.reopen = self.settler.reopen
        self.llm: llm.Limited | None = None
        self.llm_error: str | None = None
        try:
            self.llm = llm.build(
                settings.llm_backend, settings.llm_model, settings.ollama_url, settings.llm_max_per_hour
            )
        except llm.LLMError as exc:
            # A misconfigured LLM must not stop ingest and detection.
            self.llm_error = str(exc)
            log.error("LLM backend unavailable: %s", exc)
        self._investigations: asyncio.Queue[int] = asyncio.Queue(maxsize=100)
        self._investigate: asyncio.Task | None = None
        self._llm_tasks: set[asyncio.Task] = set()
        self.replays: dict[int, dict[str, Any]] = {}
        self._replay_task: asyncio.Task | None = None

    async def write(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._writer, partial(fn, *args, **kwargs))

    async def ingest(self, batch: list[EventIn], **kwargs: Any) -> IngestResult:
        return await self.write(self.pipeline.ingest, batch, **kwargs)

    async def rename_entity(self, old: str, new: str, actor: str = "system") -> dict[str, Any]:
        """Record that an entity now goes by another id, and move its history
        there. Events that still arrive under the old id are stored under the new."""

        def rename() -> dict[str, Any]:
            final = self.meta.add_alias(old, new)
            self.pipeline.aliases = self.meta.aliases()
            moved = self.history.rename(old, final)
            self.meta.audit(actor, "renamed", detail={"old": old, "new": final, **moved})
            return {"old": old, "new": final, **moved}

        return await self.write(rename)

    async def start(self) -> None:
        s = self.settings
        self.stream.attach(asyncio.get_running_loop())
        if s.syslog_udp_port or s.syslog_tcp_port:
            self.syslog = SyslogServer(
                partial(self.ingest, dedupe=False), s.syslog_host, s.syslog_udp_port, s.syslog_tcp_port
            )
            await self.syslog.start()
        self._retention = asyncio.create_task(self._history_loop())
        self._objectives = asyncio.create_task(self._objectives_loop())
        self._world = asyncio.create_task(self._world_loop())
        if self.placer.mode != "off":
            self._place = asyncio.create_task(self._place_loop())
        if self.decider.enabled:
            self._decide = asyncio.create_task(self._decide_loop())
        if self.actions.enabled:
            self._act = asyncio.create_task(self._act_loop())
        if s.detect_enabled:
            self._detect = asyncio.create_task(self._detect_loop())
            self._believe = asyncio.create_task(self._believe_loop())
            if s.propose_auto:
                loop = asyncio.get_running_loop()

                def queue(anomaly_id: int) -> None:  # called from the detection thread
                    loop.call_soon_threadsafe(self._enqueue, anomaly_id)

                self.detector.on_open = queue
                self._investigate = asyncio.create_task(self._investigate_loop())

    async def stop(self) -> None:
        self.stream.close()
        for task in (
            self._retention,
            self._detect,
            self._believe,
            self._investigate,
            self._act,
            self._objectives,
            self._world,
            self._place,
            self._decide,
            self._replay_task,
            *self._llm_tasks,
        ):
            if task:
                task.cancel()
        # Detection and replay run in threads that read the stores; let them finish.
        await asyncio.to_thread(self.detector._lock.acquire)
        self.detector._lock.release()
        if self._replay_task:
            await asyncio.gather(self._replay_task, return_exceptions=True)
        if self.syslog:
            await self.syslog.stop()
        await self.write(self.templater.flush)
        self._writer.shutdown(wait=True)
        self.events.close()
        self.meta.close()

    async def _detect_loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.detector.tick)
            except Exception:
                log.exception("detection pass failed")
            await asyncio.sleep(30)

    async def _objectives_loop(self) -> None:
        """Keep each objective's standing current, and measure remedies whose time is up."""
        while True:
            try:
                now = datetime.now(UTC)
                await self.write(self.objectives.refresh, now)
                await self.write(self.planner.measure_outcomes, now)
            except Exception:
                log.exception("refreshing objectives failed")
            try:
                await self.write(self.feeds.publish, datetime.now(UTC))
            except Exception:
                log.exception("publishing the feeds failed")
            await asyncio.sleep(60)

    async def fit_world(self, model_id: int, now: datetime | None = None) -> dict[str, Any]:
        """Fit a world model on this site's history and score it on what it
        was not fitted on. The work is done off the write thread."""
        wm = self.meta.get_world_model(model_id)
        if wm is None:
            raise KeyError(model_id)
        fitted = await asyncio.to_thread(self.worlds.fit, wm, now or datetime.now(UTC))
        return await self.write(self.worlds.save_fit, model_id, fitted)

    async def plan_world(self, model_id: int, now: datetime | None = None) -> dict[str, Any] | None:
        """Plan over a world model and keep its recommendation in step."""
        wm = self.meta.get_world_model(model_id)
        if wm is None:
            raise KeyError(model_id)
        rec = await asyncio.to_thread(self.worlds.plan, wm, now or datetime.now(UTC))
        return await self.write(self.worlds.save_plan, model_id, rec)

    async def _world_loop(self) -> None:
        """Refit each world model daily, plan again at every step, and hold
        finished schedules to what happened."""
        while True:
            await asyncio.sleep(60)
            now = datetime.now(UTC)
            for wm in self.meta.list_world_models():
                try:
                    stale = (now - timedelta(seconds=REFIT_AFTER)).isoformat()
                    if not wm["fitted_at"] or wm["fitted_at"] < stale:
                        wm = await self.fit_world(wm["id"], now)
                    step = int(now.timestamp()) // wm["spec"]["step_seconds"]
                    if wm["spec"]["plan"] and self._planned.get(wm["id"]) != step:
                        self._planned[wm["id"]] = step
                        await self.plan_world(wm["id"], now)
                except NotFitted as exc:
                    log.info("world model %s is waiting for data: %s", wm["name"], exc)
                except Exception:
                    log.exception("world model %s failed", wm["name"])
            try:
                await self.write(self.worlds.review, now)
            except Exception:
                log.exception("reviewing schedules failed")

    async def ask_decider(self, now: datetime | None = None) -> int:
        """Ask the decision model about every question whose options changed,
        then note what people have chosen since. Returns how many were asked."""
        now = now or datetime.now(UTC)
        asked = 0
        for question in self.decider.pending():
            try:
                found = await asyncio.to_thread(
                    self.decider.model.choose,
                    question["state"],
                    question["instructions"],
                    question["options"],
                )
                error = None
            except DecisionError as exc:
                found, error = None, str(exc)
            await self.write(self.decider.record, question, found, error, now)
            asked += 1
        await self.write(self.decider.label, now)
        return asked

    async def _decide_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                await self.ask_decider()
            except Exception:
                log.exception("asking the decision model failed")

    async def _act_loop(self) -> None:
        """Give up on actions that no client picked up or reported on."""
        while True:
            await asyncio.sleep(30)
            try:
                await self.write(self.actions.tick, datetime.now(UTC))
                # A connector that has gone quiet can no longer be counted on.
                await self.write(self.planner.refresh_executable, datetime.now(UTC))
            except Exception:
                log.exception("checking for overdue actions failed")

    async def place(self, now: datetime | None = None) -> dict[str, int]:
        """Place every series: read and judge off the loop, then write."""
        found = await asyncio.to_thread(self.placer.survey, now)
        return await self.write(self.placer.store, found, now)

    async def settle(self, now: datetime | None = None) -> dict[str, int]:
        """Say how each open question would end and, in mode "on", end it."""
        if self.settler.mode == "off":
            return {"open": 0}
        found = await asyncio.to_thread(self.settler.survey, now)
        return await self.write(self.settler.store, found, now)

    async def check_heartbeats(self, now: datetime | None = None, *, learn: bool = False) -> dict[str, int]:
        """Say which series have gone quiet. With ``learn``, first work out
        again how each reports as a rule, which is the heavy part."""
        found = await asyncio.to_thread(self.heartbeats.learn if learn else self.heartbeats.check, now)
        if not found and not learn:
            return {"series": 0, "silent": 0}
        return await self.write(self.heartbeats.store, found, now)

    async def check_rates(self, now: datetime | None = None) -> dict[str, int]:
        """Judge every drain and fill on its rate: read off the loop, then write."""
        found = await asyncio.to_thread(self.rates.survey, now)
        return await self.write(self.rates.store, found, now)

    async def propose_roles(self, now: datetime | None = None) -> dict[str, int]:
        """Ask the LLM, once, what a batch of unplaced series are. It proposes;
        `Placer.admit` holds each proposal to the series' history."""
        if self.llm is None or self.settings.place_llm_batch <= 0:
            return {"asked": 0}
        asked = await asyncio.to_thread(self.placer.pending, self.settings.place_llm_batch)
        if not asked:
            return {"asked": 0}
        earlier = await asyncio.to_thread(agentwork.earlier_decisions, self.meta, "placing")
        prompt = json.dumps({"signals": asked, "earlier_decisions": earlier}, ensure_ascii=False)
        output, run_id = await self._ask("placing", place.PLACE_PROMPT, prompt, place.PLACE_SCHEMA)
        return await self.write(self._admit_roles, run_id, asked, output, now)

    async def _ask(
        self, role: str, system: str, prompt: str, schema: dict[str, Any], subject: str | None = None
    ) -> tuple[dict[str, Any], int]:
        """Ask the LLM as one of its roles, and keep what the call was and
        used (`agentwork.py`): the answer, and the run it was. A call that
        fails is kept too; one the hour's limit refused was never made."""
        started = datetime.now(UTC)
        provider = getattr(self.llm, "provider", self.llm)

        def kept(state: str, told: dict[str, Any]) -> dict[str, Any]:
            return agentwork.run(
                role,
                state,
                getattr(self.llm, "name", None),
                getattr(provider, "model", None),
                system,
                started,
                datetime.now(UTC),
                told,
                subject,
            )

        try:
            output, told = await asyncio.to_thread(llm.ask, self.llm, system, prompt, schema)
        except llm.LLMLimit:
            raise
        except llm.LLMError:
            await self.write(self.meta.add_llm_run, kept("failed", {}))
            raise
        return output, await self.write(self.meta.add_llm_run, kept("completed", told))

    def _admit_roles(self, run_id: int, asked: list[dict[str, Any]], output: dict[str, Any], now) -> dict:
        """On the write thread: admit the roles, and say which series the run spoke of."""
        outcome = self.placer.admit(asked, output, now)
        self.meta.set_llm_run_made(run_id, sorted(a["series"] for a in asked))
        return outcome

    def _admit_hypotheses(self, run_id: int, admit: Callable[..., dict], *args: Any) -> dict:
        """On the write thread, so nothing else adds a hypothesis meanwhile:
        admit them, and say which the run added."""
        before = self.meta.last_hypothesis_id()
        outcome = admit(*args)
        set_id = outcome["rival_set_id"]
        added = [h["id"] for h in self.meta.list_hypotheses(rival_set_id=set_id) if h["id"] > before]
        self.meta.set_llm_run_made(run_id, added)
        return outcome

    async def _place_loop(self) -> None:
        """Place the site's signals soon after starting and a few times a day.
        Between passes, judge the drains and fills on their rates, and ask the
        LLM about series still unplaced, a batch at a time so that explaining
        anomalies keeps most of the LLM's hour."""
        await asyncio.sleep(PLACE_FIRST)
        # None, not zero: the monotonic clock counts from the machine's start, so
        # on a machine up for less than PLACE_EVERY a zero would put off the first pass.
        last: float | None = None
        while True:
            try:
                learn = last is None or time.monotonic() - last >= PLACE_EVERY
                if learn:
                    last = time.monotonic()
                    log.info("placing: %s", await self.place())
                quiet = await self.check_heartbeats(learn=learn)
                if quiet["silent"]:
                    log.info("heartbeats: %s", quiet)
                rates = await self.check_rates()
                if len(rates) > 1:
                    log.info("rates out of the ordinary: %s", rates)
                asked = await self.propose_roles()
                if asked["asked"]:
                    log.info("placing, from the LLM: %s", asked)
            except llm.LLMError as exc:
                log.warning("the LLM could not be asked about unplaced series: %s", exc)
            except Exception:
                log.exception("placing the site's signals failed")
            await asyncio.sleep(PLACE_ASK_EVERY)

    def _enqueue(self, anomaly_id: int) -> None:
        try:
            self._investigations.put_nowait(anomaly_id)
        except asyncio.QueueFull:
            log.warning("too many anomalies to investigate; skipping %d", anomaly_id)

    async def _investigate_loop(self) -> None:
        while True:
            anomaly_id = await self._investigations.get()
            try:
                anomaly = self.meta.get_anomaly(anomaly_id)
                if anomaly and not self.placer.allows(anomaly["series"]):
                    # Asking for it by hand still works; nothing is hidden.
                    log.info("anomaly %d on %s: not investigated, by its role", anomaly_id, anomaly["series"])
                    continue
                await self.investigate(anomaly_id)
            except Exception:
                log.exception("investigating anomaly %d failed", anomaly_id)

    async def investigate(self, anomaly_id: int) -> dict[str, Any]:
        """Propose and test hypotheses for an anomaly.

        The statistical candidates are added before this returns. The LLM, if
        one is configured, is consulted in the background."""
        anomaly = self.meta.get_anomaly(anomaly_id)
        if anomaly is None:
            raise KeyError(anomaly_id)
        result = await self.write(self.proposer.propose_statistical, anomaly)
        result["llm"] = "not_configured"
        if self.llm is not None:
            task = asyncio.create_task(self._consult_llm(result["rival_set_id"], anomaly))
            self._llm_tasks.add(task)
            task.add_done_callback(self._llm_tasks.discard)
            result["llm"] = "pending"
        return result

    async def _consult_llm(self, set_id: int, anomaly: dict[str, Any]) -> None:
        try:
            prompt = await asyncio.to_thread(self.proposer.context, set_id, anomaly)
            earlier = await asyncio.to_thread(agentwork.earlier_decisions, self.meta, "causes")
            prompt += "\n" + _earlier(earlier)
            output, run = await self._ask("causes", SYSTEM_PROMPT, prompt, PROPOSAL_SCHEMA, f"set_{set_id}")
            outcome = await self.write(
                self._admit_hypotheses, run, self.proposer.admit, set_id, anomaly, output
            )
            log.info("LLM proposals for rival set %d: %s", set_id, outcome)
        except llm.LLMError as exc:
            log.warning("LLM could not be consulted for rival set %d: %s", set_id, exc)
        except Exception:
            log.exception("handling LLM proposals for rival set %d failed", set_id)

    async def suggest(self, set_id: int, text: str) -> dict[str, Any]:
        """Keep a person's idea with a rival set and, if an LLM is configured,
        have it written down as hypotheses in the background."""
        note = await self.write(self.proposer.note_suggestion, set_id, text)
        result: dict[str, Any] = {"rival_set_id": set_id, "note": note, "llm": "not_configured"}
        if self.llm is not None:
            task = asyncio.create_task(self._formalize(set_id, text))
            self._llm_tasks.add(task)
            task.add_done_callback(self._llm_tasks.discard)
            result["llm"] = "pending"
        return result

    async def _formalize(self, set_id: int, text: str) -> None:
        try:
            prompt = await asyncio.to_thread(self.proposer.suggestion_context, set_id, text)
            earlier = await asyncio.to_thread(agentwork.earlier_decisions, self.meta, "suggestion")
            prompt += "\n" + _earlier(earlier)
            output, run = await self._ask(
                "suggestion", SUGGEST_PROMPT, prompt, PROPOSAL_SCHEMA, f"set_{set_id}"
            )
            outcome = await self.write(
                self._admit_hypotheses, run, self.proposer.admit_suggestion, set_id, text, output
            )
            log.info("a suggestion for rival set %d became: %s", set_id, outcome)
        except llm.LLMError as exc:
            log.warning("LLM could not be consulted on a suggestion for rival set %d: %s", set_id, exc)
        except Exception:
            log.exception("handling a suggestion for rival set %d failed", set_id)

    async def retest(self) -> int:
        """Re-test every open set that is still taking in new data, one set
        to a turn of the write thread. A test reads weeks of history and
        there are hundreds of sets; taken in one turn they held up every
        event that arrived meanwhile, for minutes. Taken one at a time,
        ingest waits for one set at most."""
        done = 0
        for set_id in await asyncio.to_thread(self.beliefs.open_sets):
            try:
                await self.write(self.beliefs.evaluate, set_id)
                done += 1
            except (ValueError, KeyError):
                pass  # nothing to test yet, or the set went while this ran
            except Exception:
                log.exception("re-testing rival set %d failed", set_id)
        return done

    async def _believe_loop(self) -> None:
        """Re-test open rival sets as new data arrives."""
        while True:
            await asyncio.sleep(3600)
            try:
                await self.retest()
                ended = await self.settle()
                if len(ended) > 1:
                    log.info("settling (%s): %s", self.settler.mode, ended)
            except Exception:
                log.exception("re-testing hypotheses failed")

    def start_replay(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Start a replay in the background. One runs at a time."""
        if self._replay_task and not self._replay_task.done():
            raise RuntimeError("a replay is already running")
        which = spec.get("forecaster")
        if which == "baseline":
            forecaster: Forecaster = self.baseline
        elif which == "timesfm":
            if self.remote is None:
                raise ValueError("no forecast server is configured")
            forecaster = self.remote  # no fallback, so the comparison is honest
        else:
            forecaster = self.forecaster
        cfg = DetectConfig(
            zone=self.zone,
            bucket=self.detect_config.bucket,
            horizon=self.detect_config.horizon,
            history_days=self.detect_config.history_days,
            threshold=spec.get("threshold") or self.detect_config.threshold,
            min_buckets=spec.get("min_buckets") or self.detect_config.min_buckets,
        )
        job: dict[str, Any] = {
            "id": len(self.replays) + 1,
            "status": "running",
            "progress": 0.0,
            "request": spec,
            "report": None,
            "error": None,
        }
        self.replays[job["id"]] = job
        inject = Injection(**spec["inject"]) if spec.get("inject") else None

        def work() -> dict[str, Any]:
            return run_replay(
                self.events,
                self.meta,
                forecaster,
                cfg,
                since=spec["since"],
                until=spec["until"],
                series=spec.get("series"),
                inject=inject,
                record=bool(spec.get("record")),
                progress=lambda p: job.__setitem__("progress", round(p, 3)),
            )

        async def run() -> None:
            try:
                job["report"] = await asyncio.to_thread(work)
                job["status"] = "done"
                job["progress"] = 1.0
            except Exception as exc:
                log.exception("replay %d failed", job["id"])
                job["status"] = "failed"
                job["error"] = f"{type(exc).__name__}: {exc}"

        self._replay_task = asyncio.create_task(run())
        return job

    async def keep_history(self) -> dict[str, Any]:
        """Roll raw events up into the hourly and daily summaries, then apply
        retention: summaries past their keep, and raw events already rolled up."""
        rolled = {"hours": 0, "days": 0}
        while True:  # a chunk per write, so ingest is never held up for long
            step = await self.write(self.history.roll_up)
            rolled = {k: rolled[k] + step[k] for k in rolled}
            if not step["hours"] or not step["behind"]:
                break
        out: dict[str, Any] = {"rolled_up": rolled, "dropped": await self.write(self.history.purge_tiers)}
        if self.settings.retention_days > 0:
            cutoff = datetime.now(UTC) - timedelta(days=self.settings.retention_days)
            out["dropped"]["raw"] = await self.write(self.history.purge_raw, cutoff)
        return out

    async def _history_loop(self) -> None:
        while True:
            try:
                done = await self.keep_history()
                if done["rolled_up"]["hours"] or any(done["dropped"].values()):
                    log.info("history: %s", done)
            except Exception:
                log.exception("keeping history failed")
            await asyncio.sleep(900)
