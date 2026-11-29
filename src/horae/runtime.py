"""Owns the stores and background tasks for one running Horae core."""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any, Callable, TypeVar

from horae.belief.service import Beliefs
from horae.config import Settings
from horae.detect import DetectConfig, Detector
from horae.forecast import FallbackForecaster, Forecaster, RemoteForecaster, SeasonalBaseline
from horae.ingest.syslog import SyslogServer
from horae.models import EventIn, IngestResult
from horae.normalize import Templater
from horae.pipeline import Pipeline
from horae.replay import Injection, run_replay
from horae.store import EventStore, MetaStore

log = logging.getLogger(__name__)
T = TypeVar("T")


class Runtime:
    def __init__(self, settings: Settings):
        self.settings = settings
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.events = EventStore(
            settings.data_dir / "events.duckdb",
            memory_limit=settings.duckdb_memory_limit,
            threads=settings.duckdb_threads,
        )
        self.meta = MetaStore(settings.data_dir / "meta.sqlite")
        self.templater = Templater(self.meta)
        self.pipeline = Pipeline(self.events, self.meta, self.templater)
        # All writes go through one thread: the template miner is not
        # thread-safe and DuckDB wants a single writer.
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="horae-writer")
        self.syslog: SyslogServer | None = None
        self._retention: asyncio.Task | None = None

        self.detect_config = DetectConfig(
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
                settings.forecast_url, settings.forecast_token, settings.forecast_context
            )
            self.forecaster = FallbackForecaster(self.remote, self.baseline)
        self.detector = Detector(self.events, self.meta, self.forecaster, self.detect_config)
        self._detect: asyncio.Task | None = None
        self.beliefs = Beliefs(self.events, self.meta, settings.bucket_seconds, settings.history_days)
        self._believe: asyncio.Task | None = None
        self.replays: dict[int, dict[str, Any]] = {}
        self._replay_task: asyncio.Task | None = None

    async def write(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._writer, partial(fn, *args, **kwargs))

    async def ingest(self, batch: list[EventIn], **kwargs: Any) -> IngestResult:
        return await self.write(self.pipeline.ingest, batch, **kwargs)

    async def start(self) -> None:
        s = self.settings
        if s.syslog_udp_port or s.syslog_tcp_port:
            self.syslog = SyslogServer(
                partial(self.ingest, dedupe=False), s.syslog_host, s.syslog_udp_port, s.syslog_tcp_port
            )
            await self.syslog.start()
        if s.retention_days > 0:
            self._retention = asyncio.create_task(self._retention_loop())
        if s.detect_enabled:
            self._detect = asyncio.create_task(self._detect_loop())
            self._believe = asyncio.create_task(self._believe_loop())

    async def stop(self) -> None:
        for task in (self._retention, self._detect, self._believe, self._replay_task):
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

    async def _believe_loop(self) -> None:
        """Re-test open rival sets as new data arrives."""
        while True:
            await asyncio.sleep(3600)
            try:
                await self.write(self.beliefs.evaluate_open)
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
            bucket=self.detect_config.bucket,
            horizon=self.detect_config.horizon,
            history_days=self.detect_config.history_days,
            threshold=spec.get("threshold") or self.detect_config.threshold,
            min_buckets=spec.get("min_buckets") or self.detect_config.min_buckets,
        )
        job: dict[str, Any] = {
            "id": len(self.replays) + 1, "status": "running", "progress": 0.0,
            "request": spec, "report": None, "error": None,
        }
        self.replays[job["id"]] = job
        inject = Injection(**spec["inject"]) if spec.get("inject") else None

        def work() -> dict[str, Any]:
            return run_replay(
                self.events, self.meta, forecaster, cfg,
                since=spec["since"], until=spec["until"], series=spec.get("series"),
                inject=inject, record=bool(spec.get("record")),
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

    async def _retention_loop(self) -> None:
        while True:
            cutoff = datetime.now(timezone.utc) - timedelta(days=self.settings.retention_days)
            try:
                removed = await self.write(self.events.purge_before, cutoff)
                if removed:
                    log.info("retention removed %d events older than %s", removed, cutoff.date())
            except Exception:
                log.exception("retention pass failed")
            await asyncio.sleep(3600)
