"""Rival sets: creating them, adding hypotheses, and testing them against history."""

from __future__ import annotations

import math
import warnings
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np

from horae import signals
from horae.belief.evaluate import MIN_WINDOWS, Rival, compare, enough_support
from horae.series import bucket_time, local_times
from horae.store import EventStore, MetaStore

SUPPORTED = 0.9
REFUTED = 0.01
MAX_BUCKETS = 150_000
BLOCK = 21_600  # stratify by six-hour blocks of the local day

NULL_TITLE = "Coincidence: the effect is unrelated to any listed cause"
CATCH_ALL_TITLE = "A cause that has not been proposed"


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


class Beliefs:
    def __init__(self, events: EventStore, meta: MetaStore, bucket: int, history_days: int):
        self.meta = meta
        self.bucket = bucket
        self.history_days = history_days
        self.ctx = signals.Context(events, meta, bucket)

    # Records

    def create_set(self, spec: dict[str, Any], now: datetime | None = None) -> int:
        now = now or datetime.now(timezone.utc)
        if spec["window_seconds"] % self.bucket:
            raise ValueError(f"window_seconds must be a multiple of {self.bucket}")
        since = spec.get("since") or now - timedelta(days=self.history_days)
        until = spec.get("until")
        if until and until <= since:
            raise ValueError("until must be after since")
        set_id = self.meta.insert_rival_set({
            "title": spec["title"],
            "effect": spec["effect"],
            "since": since.isoformat(),
            "until": until.isoformat() if until else None,
            "window_seconds": spec["window_seconds"],
            "stratify": spec["stratify"],
            "exclude": [_span(s) for s in spec.get("exclude", [])],
            "anomaly_id": spec.get("anomaly_id"),
        })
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
        found = _span(spec["discovered_from"]) if spec.get("discovered_from") else None
        if found and found not in rs["exclude"]:
            # Data that suggested a hypothesis must not also be used to confirm it.
            self.meta.update_rival_set(set_id, {"exclude": rs["exclude"] + [found]})
        return self.meta.insert_hypothesis({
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
        })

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
        now = now or datetime.now(timezone.utc)
        rs = self.meta.get_rival_set(set_id)
        if rs is None:
            raise KeyError(set_id)
        rivals_rows = [h for h in self.meta.list_hypotheses(rival_set_id=set_id) if h["status"] != "stale"]
        bucket, width = self.bucket, rs["window_seconds"] // self.bucket

        # Whole windows inside [since, until), aligned to the clock.
        end = _ts(rs["until"]) if rs["until"] else now.timestamp() - 60
        lo = math.ceil(_ts(rs["since"]) / bucket / width) * width
        hi = int(end // bucket) // width * width
        if hi - lo < width:
            raise ValueError("the range holds no complete window yet")
        if hi - lo > MAX_BUCKETS:
            raise ValueError("the range is too long for this window size")
        count = (hi - lo) // width
        starts = (lo + np.arange(count) * width) * bucket

        # The effect, one value per window. One extra bucket in front lets an
        # on/off effect be counted when it begins, not for as long as it lasts.
        raw, kind = signals.evaluate(rs["effect"], self.ctx, lo - 1, hi)
        if kind == "bool":
            began = raw[1:] & ~raw[:-1]
            y = began.reshape(count, width).any(axis=1)
            valid = np.ones(count, dtype=bool)
        elif kind == "count":
            y = raw[1:].reshape(count, width).sum(axis=1)
            valid = np.ones(count, dtype=bool)
        else:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                y = np.nanmean(raw[1:].reshape(count, width), axis=1)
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
            if h["kind"] == "cause":
                held, _ = signals.evaluate(h["condition"], self.ctx, lo - reach, hi)
                total = np.concatenate([[0], np.cumsum(held > 0)])
                near = h["lag_min_seconds"] // bucket
                far = math.ceil(h["lag_max_seconds"] / bucket)
                first = np.arange(count) * width + reach
                a = np.clip(first - far, 0, len(held))
                b = np.clip(first + width - near, 0, len(held))
                rival.condition = (total[np.maximum(a, b)] - total[a]) > 0
            rivals.append(rival)

        local = local_times(lo, hi, bucket)[::width]
        stratified = rs["stratify"] == "time_of_day" and rs["window_seconds"] < BLOCK
        strata = (local % 86400) // BLOCK if stratified else np.zeros(count, dtype=np.int64)
        stretch = BLOCK if stratified else 86400
        if rs["window_seconds"] >= stretch:
            stretch = 7 * rs["window_seconds"]
        cells = local // stretch
        day_phase = (local % 86400) // 3600 if rs["window_seconds"] < 86400 else None

        def run(mask: np.ndarray):
            subset = [
                Rival(r.id, r.kind, r.prior, None if r.condition is None else r.condition[mask], r.direction)
                for r in rivals
            ]
            phase = None if day_phase is None else day_phase[mask]
            return compare(y[mask].astype(float), kind, subset, strata[mask], cells[mask], phase)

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

        body = {
            "test": "history",
            # Watching what happened shows association. Only an intervention shows cause.
            "mode": "observational",
            "since": bucket_time(lo, bucket).isoformat(),
            "until": bucket_time(hi, bucket).isoformat(),
            "window_seconds": rs["window_seconds"],
            "stratified_by": "time_of_day" if stratified else None,
            "excluded_windows": int(count - valid.sum()),
            **facts,
            "results": {
                str(k): {"posterior": round(r.posterior, 4), "log_evidence": round(r.log_evidence, 3), **r.detail}
                for k, r in results.items()
            },
            "after_registration": after,
        }
        body["id"] = self.meta.insert_evidence(set_id, body)

        for h in rivals_rows:
            r = results[h["id"]]
            status = "testing"
            if "untestable" in r.detail:
                status = "testing"  # the data cannot speak to it either way
            elif r.posterior <= REFUTED:
                status = "refuted"
            elif r.posterior >= SUPPORTED and facts["windows"] >= MIN_WINDOWS:
                if h["kind"] != "cause" or enough_support(r, facts["windows"]):
                    status = "supported"
            self.meta.update_hypothesis(
                h["id"], {"posterior": r.posterior, "status": status, "basis": "observational"}
            )
        self.meta.update_rival_set(set_id, {"evaluated_at": now.isoformat()})
        return body

    def evaluate_open(self, now: datetime | None = None) -> int:
        """Re-test every open set that is still taking in new data."""
        done = 0
        for rs in self.meta.list_rival_sets(status="open"):
            if rs["until"] is None:
                try:
                    self.evaluate(rs["id"], now)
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
