"""Rival sets: creating them, adding hypotheses, and testing them against history."""

from __future__ import annotations

import math
import warnings
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

import numpy as np

from horae import signals
from horae.belief.evaluate import (
    MIN_SUPPORT,
    MIN_SWITCHES,
    MIN_WINDOWS,
    Rival,
    autocorrelation_discount,
    compare,
    enough_support,
)
from horae.belief.likelihood import FAMILIES
from horae.history import DAY, History
from horae.series import bucket_time, local_times
from horae.store import EventStore, MetaStore

SUPPORTED = 0.9
REFUTED = 0.01
DISPROVED = 0.05  # a deliberate test showing this little chance of an effect refutes
MAX_BUCKETS = 150_000
BLOCK = 21_600  # stratify by six-hour blocks of the local day

NULL_TITLE = "Coincidence: the effect is unrelated to any listed cause"
CATCH_ALL_TITLE = "A cause that has not been proposed"


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


class Beliefs:
    def __init__(
        self,
        events: EventStore,
        meta: MetaStore,
        bucket: int,
        history_days: int,
        latitude: float | None = None,
        longitude: float | None = None,
        zone: tzinfo | None = None,
        history: History | None = None,
    ):
        self.meta = meta
        # With long history, a set whose window is whole days is tested on the
        # daily summaries, so it can reach back years.
        self.history = history
        self.bucket = bucket
        self.history_days = history_days
        self.ctx = signals.Context(events, meta, bucket, latitude, longitude, zone)
        # Called after each test with the set id and the data the test used.
        self.on_evaluated: Callable[[int, dict[str, Any]], None] | None = None

    # Records

    def create_set(self, spec: dict[str, Any], now: datetime | None = None) -> int:
        now = now or datetime.now(UTC)
        if spec["window_seconds"] % self.bucket:
            raise ValueError(f"window_seconds must be a multiple of {self.bucket}")
        since = spec.get("since") or now - timedelta(days=self.history_days)
        until = spec.get("until")
        if until and until <= since:
            raise ValueError("until must be after since")
        if self._daily(spec["window_seconds"]):
            why = signals.daily_refusal(spec["effect"], as_effect=True)
            if why:
                raise ValueError(f"windows of whole days are tested on daily summaries: {why}")
        set_id = self.meta.insert_rival_set(
            {
                "title": spec["title"],
                "effect": spec["effect"],
                "since": since.isoformat(),
                "until": until.isoformat() if until else None,
                "window_seconds": spec["window_seconds"],
                "stratify": spec["stratify"],
                "exclude": [_span(s) for s in spec.get("exclude", [])],
                "anomaly_id": spec.get("anomaly_id"),
            }
        )
        # Every set carries these two, so belief is never forced onto a listed cause.
        for kind, title in (("null", NULL_TITLE), ("catch_all", CATCH_ALL_TITLE)):
            self.meta.insert_hypothesis(
                {"rival_set_id": set_id, "kind": kind, "title": title, "source": "system"}
            )
        for h in spec.get("hypotheses", []):
            self.add_hypothesis(set_id, h)
        return set_id

    def add_hypothesis(self, set_id: int, spec: dict[str, Any]) -> int:
        rs = self.meta.get_rival_set(set_id)
        if rs is None:
            raise KeyError(set_id)
        if spec["lag_max_seconds"] < spec["lag_min_seconds"]:
            raise ValueError("lag_max_seconds must be at least lag_min_seconds")
        # A condition read off the effect itself would explain it perfectly and
        # say nothing: "power is high when power is high".
        effect, condition = rs["effect"], spec["condition"]
        own = effect.get("series")
        if own and (
            condition.get("series") == own
            or (condition["kind"] == "anomaly" and condition.get("entity") == own.partition(":")[2])
        ):
            raise ValueError("a condition cannot be a reading of the effect itself")
        signals.check_location(condition, self.ctx)
        if self._daily(rs["window_seconds"]):
            why = signals.daily_refusal(condition, as_effect=False)
            if why:
                raise ValueError(f"windows of whole days are tested on daily summaries: {why}")
        found = _span(spec["discovered_from"]) if spec.get("discovered_from") else None
        if found and found not in rs["exclude"]:
            # Data that suggested a hypothesis must not also be used to confirm it.
            self.meta.update_rival_set(set_id, {"exclude": rs["exclude"] + [found]})
        new_id = self.meta.insert_hypothesis(
            {
                "rival_set_id": set_id,
                "kind": "cause",
                "title": spec["title"],
                "condition": _plain(spec["condition"]),
                "lag_min_seconds": spec["lag_min_seconds"],
                "lag_max_seconds": spec["lag_max_seconds"],
                "direction": spec.get("direction"),
                "prior": spec.get("prior", 1.0),
                "rationale": spec.get("rationale"),
                "source": spec.get("source", "user"),
                "discovered_from": found,
            }
        )
        if spec.get("source") == "agent":
            # An agent can offer as many explanations as it likes, so they share
            # one unit of prior: offering more must not buy more belief.
            offered = [h for h in self.meta.list_hypotheses(rival_set_id=set_id) if h["source"] == "agent"]
            for h in offered:
                self.meta.update_hypothesis(h["id"], {"prior": 1.0 / len(offered)})
        return new_id

    def _daily(self, window_seconds: int) -> bool:
        return self.history is not None and window_seconds % DAY == 0

    def describe(self, set_id: int) -> dict[str, Any] | None:
        rs = self.meta.get_rival_set(set_id)
        if rs is None:
            return None
        hypotheses = self.meta.list_hypotheses(rival_set_id=set_id)
        hypotheses.sort(key=lambda h: (-(h["posterior"] or 0), h["id"]))
        evidence = self.meta.list_evidence(set_id, limit=1)
        return {**rs, "hypotheses": hypotheses, "evidence": evidence[0] if evidence else None}

    # Testing

    def evaluate(self, set_id: int, now: datetime | None = None) -> dict[str, Any]:
        """Test every rival against history and store the resulting evidence."""
        now = now or datetime.now(UTC)
        rs = self.meta.get_rival_set(set_id)
        if rs is None:
            raise KeyError(set_id)
        rivals_rows = [h for h in self.meta.list_hypotheses(rival_set_id=set_id) if h["status"] != "stale"]
        end = _ts(rs["until"]) if rs["until"] else now.timestamp() - 60
        daily = self._daily(rs["window_seconds"])
        if daily:
            # The grid is the site's local days, read from the daily summaries.
            history = self.history
            assert history is not None
            while True:  # bring the summaries up to date first
                done = history.roll_up(now)
                if not done["hours"] or not done["behind"]:
                    break
            bucket, width = DAY, rs["window_seconds"] // DAY
            lo = math.ceil(history.first_day_from(_ts(rs["since"])) / width) * width
            hi = min(history.days_done_by(end), history.days_done_by(now.timestamp())) // width * width

            def read(spec: dict[str, Any], a: int, b: int, effect: bool = False) -> tuple[np.ndarray, str]:
                return signals.evaluate_daily(spec, self.ctx, history, a, b, as_effect=effect)
        else:
            # Whole windows inside [since, until), aligned to the clock.
            bucket, width = self.bucket, rs["window_seconds"] // self.bucket
            lo = math.ceil(_ts(rs["since"]) / bucket / width) * width
            hi = int(end // bucket) // width * width

            def read(spec: dict[str, Any], a: int, b: int, effect: bool = False) -> tuple[np.ndarray, str]:
                return signals.evaluate(spec, self.ctx, a, b)

        if hi - lo < width:
            raise ValueError("the range holds no complete window yet")
        if hi - lo > MAX_BUCKETS:
            raise ValueError("the range is too long for this window size")
        count = (hi - lo) // width
        if daily:
            edges = history.day_starts(lo, hi)
            starts = edges[: hi - lo : width].astype(float)
            covered = (
                datetime.fromtimestamp(int(edges[0]), UTC),
                datetime.fromtimestamp(int(edges[-1]), UTC),
            )
        else:
            starts = (lo + np.arange(count) * width) * bucket
            covered = (bucket_time(lo, bucket), bucket_time(hi, bucket))

        # The effect, one value per window. An on/off effect is counted when it
        # begins, not for as long as it lasts: on buckets, one extra bucket in
        # front shows where it began; the daily summaries say so themselves.
        front = 0 if daily else 1
        raw, kind = read(rs["effect"], lo - front, hi, effect=True)
        if kind == "bool":
            began = raw if daily else raw[1:] & ~raw[:-1]
            y = began.reshape(count, width).any(axis=1)
            valid = np.ones(count, dtype=bool)
        elif kind == "count":
            y = raw[front:].reshape(count, width).sum(axis=1)
            valid = np.ones(count, dtype=bool)
        else:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                y = np.nanmean(raw[front:].reshape(count, width), axis=1)
            valid = np.isfinite(y)
        for span in rs["exclude"]:
            valid &= ~((starts < _ts(span["until"])) & (starts + rs["window_seconds"] > _ts(span["since"])))
        if valid.sum() < 2:
            raise ValueError("there is not enough data for the effect in the range")

        # Each cause's condition, per window, allowing for its lag.
        causes = [h for h in rivals_rows if h["kind"] == "cause"]
        reach = max((math.ceil(h["lag_max_seconds"] / bucket) for h in causes), default=0)
        rivals: list[Rival] = []
        for h in rivals_rows:
            rival = Rival(h["id"], h["kind"], h["prior"], direction=h["direction"])
            if h["kind"] == "cause" and h["condition"]["kind"] != "after":
                # A change point switches once by definition: it is judged as one.
                rival.min_switches = MIN_SWITCHES
            if h["kind"] == "cause":
                held, _ = read(h["condition"], lo - reach, hi)
                total = np.concatenate([[0], np.cumsum(held > 0)])
                near = h["lag_min_seconds"] // bucket
                far = math.ceil(h["lag_max_seconds"] / bucket)
                first = np.arange(count) * width + reach
                a = np.clip(first - far, 0, len(held))
                b = np.clip(first + width - near, 0, len(held))
                rival.condition = (total[np.maximum(a, b)] - total[a]) > 0
            rivals.append(rival)

        if daily:
            local = (lo + np.arange(count, dtype=np.int64) * width) * DAY
        else:
            local = local_times(lo, hi, bucket, self.ctx.zone)[::width]
        if daily:
            # Over years, anything with a yearly cycle passes for a cause that
            # follows the seasons: windows are compared within the same month.
            stratified = "time_of_year" if rs["stratify"] != "none" else None
            month = local.astype("datetime64[s]").astype("datetime64[M]").astype(np.int64) % 12
            strata = month if stratified else np.zeros(count, dtype=np.int64)
        else:
            stratified = "time_of_day" if rs["stratify"] != "none" and rs["window_seconds"] < BLOCK else None
            strata = (local % 86400) // BLOCK if stratified else np.zeros(count, dtype=np.int64)
        clock = "time of year" if daily else "time of day"
        stretch = BLOCK if stratified == "time_of_day" else 86400
        if rs["window_seconds"] >= stretch:
            stretch = 7 * rs["window_seconds"]
        cells = local // stretch
        day_phase = (local % 86400) // 3600 if rs["window_seconds"] < 86400 else None

        def run(mask: np.ndarray):
            subset = [
                Rival(
                    r.id,
                    r.kind,
                    r.prior,
                    None if r.condition is None else r.condition[mask],
                    r.direction,
                    r.min_switches,
                )
                for r in rivals
            ]
            phase = None if day_phase is None else day_phase[mask]
            return compare(y[mask].astype(float), kind, subset, strata[mask], cells[mask], phase, clock=clock)

        results, facts = run(valid)

        # A second reading from data that arrived after every hypothesis was
        # written down: it cannot have shaped them.
        after = None
        if causes:
            latest = max(_ts(h["registered_at"]) for h in causes)
            later = valid & (starts >= latest)
            if later.sum() >= MIN_WINDOWS:
                later_results, later_facts = run(later)
                after = {
                    "windows": later_facts["windows"],
                    "posteriors": {str(k): round(r.posterior, 4) for k, r in later_results.items()},
                }

        tried = self._interventional(
            set_id, causes, rivals, y, kind, valid, starts, rs["window_seconds"], day_phase
        )

        body = {
            "test": "history",
            # Watching what happened shows association. Only an intervention shows cause.
            "mode": "observational",
            "since": covered[0].isoformat(),
            "until": covered[1].isoformat(),
            # bucket: from raw events. daily: from the daily summaries (4.8).
            "resolution": "daily" if daily else "bucket",
            "window_seconds": rs["window_seconds"],
            "stratified_by": stratified,
            "excluded_windows": int(count - valid.sum()),
            **facts,
            "results": {
                str(k): {
                    "posterior": round(r.posterior, 4),
                    "log_evidence": round(r.log_evidence, 3),
                    **r.detail,
                }
                for k, r in results.items()
            },
            "after_registration": after,
            "interventional": {str(k): v for k, v in tried.items()},
        }
        body["id"] = self.meta.insert_evidence(set_id, body)

        for h in rivals_rows:
            r = results[h["id"]]
            status = "testing"
            if "untestable" in r.detail or "too_slow" in r.detail:
                status = "testing"  # the data cannot speak to it either way
            elif r.detail.get("overshadowed"):
                status = "testing"  # redundant beside another hypothesis, not false
            elif r.posterior <= REFUTED:
                status = "refuted"
            elif (
                r.posterior >= SUPPORTED
                and facts["windows"] >= MIN_WINDOWS
                and (h["kind"] != "cause" or enough_support(r, facts["windows"]))
            ):
                status = "supported"
            # A deliberate test outranks any amount of watching: it is the only
            # evidence that separates a cause from something that travels with it.
            basis = "observational"
            verdict = tried.get(h["id"], {}).get("verdict")
            if verdict:
                status, basis = verdict, "interventional"
            self.meta.update_hypothesis(h["id"], {"posterior": r.posterior, "status": status, "basis": basis})
        self.meta.update_rival_set(set_id, {"evaluated_at": now.isoformat()})
        if self.on_evaluated:
            self.on_evaluated(
                set_id,
                {
                    "y": y[valid].astype(float),
                    "kind": kind,
                    "conditions": {r.id: r.condition[valid] for r in rivals if r.condition is not None},
                    "discount": facts["discount"],
                    "window_seconds": rs["window_seconds"],
                    "now": now,
                },
            )
        return body

    def _interventional(
        self, set_id, causes, rivals, y, kind, valid, starts, window, day_phase
    ) -> dict[int, dict[str, Any]]:
        """Judge each cause on the windows where its condition was deliberately
        held on or off, apart from everything merely observed."""
        out: dict[int, dict[str, Any]] = {}
        spans = self.meta.list_interventions(rival_set_id=set_id)
        natural = {r.id: r.condition for r in rivals if r.condition is not None}
        for h in causes:
            mine = [s for s in spans if s["hypothesis_id"] == h["id"]]
            if not mine:
                continue
            forced = {True: np.zeros(len(y), dtype=bool), False: np.zeros(len(y), dtype=bool)}
            for s in mine:
                forced[s["held"]] |= (starts >= _ts(s["since"])) & (starts + window <= _ts(s["until"]))
            touched = forced[True] | forced[False]
            # Holding the condition both ways is the full test. Holding it one
            # way (undoing a change, say) is compared with how things ran
            # untouched: a reversal, which is weaker but still a test.
            on = forced[True] if forced[True].any() else natural[h["id"]] & ~touched
            off = forced[False] if forced[False].any() else ~natural[h["id"]] & ~touched
            n_on, n_off = int((on & valid).sum()), int((off & valid).sum())
            design = "two_sided" if forced[True].any() and forced[False].any() else "reversal"
            result: dict[str, Any] = {
                "design": design,
                "windows_held": n_on,
                "windows_not_held": n_off,
                "windows_forced": int((touched & valid).sum()),
            }
            if result["windows_forced"] and n_on and n_off:
                # The test is judged against predictions fixed before it ran.
                # If the condition is a cause, the forced windows should look
                # like the untouched windows of the same kind. If it is not,
                # forcing it should have made no difference.
                free = valid & ~touched
                yv = y.astype(float)
                seen_on, seen_off = yv[free & natural[h["id"]]], yv[free & ~natural[h["id"]]]
                family = FAMILIES[kind](yv[free])

                def predicted(new: np.ndarray, seen: np.ndarray, family=family) -> float:
                    return family.logml(np.concatenate([seen, new])) - family.logml(seen)

                new_on, new_off = yv[valid & forced[True]], yv[valid & forced[False]]
                if design == "two_sided":
                    as_cause = predicted(new_on, seen_on) + predicted(new_off, seen_off)
                    as_none = predicted(np.concatenate([new_on, new_off]), yv[free])
                elif len(new_off):  # undone: does it return to how it was without the condition?
                    as_cause, as_none = predicted(new_off, seen_off), predicted(new_off, seen_on)
                else:  # applied: does it move to how it is with the condition?
                    as_cause, as_none = predicted(new_on, seen_on), predicted(new_on, seen_off)
                phase = None if day_phase is None else day_phase[valid]
                weight = autocorrelation_discount(yv[valid], phase) * (as_cause - as_none)
                p = 1 / (1 + math.exp(-min(max(weight, -700), 700)))
                held_level = family.level(yv[valid & on])
                result["probability"] = round(p, 4)
                result["difference"] = held_level - family.level(yv[valid & off])
                if result["windows_forced"] >= MIN_SUPPORT:
                    if p >= SUPPORTED:
                        result["verdict"] = "supported"
                    elif p <= DISPROVED:
                        result["verdict"] = "refuted"
            out[h["id"]] = result
        return out

    def add_intervention(self, spec: dict[str, Any]) -> int:
        """Record that a hypothesis's condition was deliberately held on or off."""
        h = self.meta.get_hypothesis(spec["hypothesis_id"])
        if h is None or h["kind"] != "cause":
            raise KeyError(spec["hypothesis_id"])
        return self.meta.insert_intervention(
            {
                "rival_set_id": h["rival_set_id"],
                "hypothesis_id": h["id"],
                "since": spec["since"].isoformat(),
                "until": spec["until"].isoformat(),
                "held": spec["held"],
                "recommendation_id": spec.get("recommendation_id"),
                "note": spec.get("note"),
            }
        )

    def open_sets(self) -> list[int]:
        """The open sets that are still taking in new data."""
        return [rs["id"] for rs in self.meta.list_rival_sets(status="open") if rs["until"] is None]

    def evaluate_open(self, now: datetime | None = None) -> int:
        """Re-test every open set that is still taking in new data. All of
        them in one go: the runtime re-tests them one at a time instead
        (`Runtime.retest`), so that nothing else waits for the whole pass."""
        done = 0
        for set_id in self.open_sets():
            try:
                self.evaluate(set_id, now)
                done += 1
            except ValueError:
                pass  # nothing to test yet
        return done


def _plain(value: Any) -> Any:
    """Make datetimes inside a spec storable as JSON."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items() if v is not None}
    return value


def _span(span: dict[str, Any]) -> dict[str, str]:
    return {"since": _plain(span["since"]), "until": _plain(span["until"])}
