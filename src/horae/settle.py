"""Settling: how a question ends.

Step 3 of the ecosystem model (design 4.10). A rival set opened for an anomaly
was tested for ever: nothing in the code closed one. Here each gets an
outcome once the evidence it already has allows one:

- explained: a cause is supported, and the anomaly has ended.
- expected: the series' role says that what was seen is how it behaves.
- coincidence: no proposed cause did better than chance, the anomaly has
  ended, and nothing new has arrived for a while.
- unanswerable: no rival is left that the data can speak to, and nothing new
  has arrived for a while.

It decides nothing about the hypotheses: their standing is the Bayesian
core's. It reads that standing and says whether more testing can change it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from horae.store.meta import MetaStore

OUTCOMES = ("explained", "expected", "coincidence", "unanswerable")
MODES = ("off", "shadow", "on")


def _when(iso: str) -> datetime:
    found = datetime.fromisoformat(iso)
    return found if found.tzinfo else found.replace(tzinfo=UTC)


class Settler:
    """Says how each open question of one site would end, and in mode "on"
    ends it."""

    def __init__(self, meta: MetaStore, *, mode: str = "shadow", quiet_days: int = 7, roles: bool = True):
        if mode not in MODES:
            raise ValueError(f"HORAE_SETTLING must be one of {', '.join(MODES)}")
        self.meta, self.mode, self.quiet_days = meta, mode, quiet_days
        self.roles = roles  # whether placing is in use, so that a role can speak

    # Reading: safe off the event loop.

    def judge(self, rs: dict[str, Any], now: datetime) -> tuple[str | None, str]:
        """The outcome one open set would end with, or None, and why."""
        effect = rs["effect"]
        if rs["until"] is not None or rs["anomaly_id"] is None or effect.get("kind") != "series":
            return None, "a person's question: it ends when they close it"
        series = effect["series"]
        quiet = timedelta(days=self.quiet_days)
        if rs.get("held_since") and now - _when(rs["held_since"]) < quiet:
            return None, "reopened by a person"
        hypotheses = [h for h in self.meta.list_hypotheses(rival_set_id=rs["id"]) if h["status"] != "stale"]
        causes = [h for h in hypotheses if h["kind"] == "cause"]
        ongoing = bool(self.meta.list_anomalies(status="open", series=series, origin="live", limit=1))

        supported = [h for h in causes if h["status"] == "supported"]
        if supported:
            if ongoing:
                return None, "a cause is supported, and the anomaly has not ended"
            return "explained", f"supported: {supported[0]['title']}"

        role = self.meta.get_role(series) if self.roles else None
        behaviour = role["behaviour"] if role else None
        if behaviour == "none":
            return "expected", f"placed as none ({role['basis']}): a change in it says nothing"
        if behaviour in ("drain", "fill"):
            rate = self.meta.get_rate(series)
            if rate and rate["status"] == "ok":
                return "expected", f"placed as a {behaviour}: it is meant to move, and its rate is ordinary"
            if rate and rate["status"] in ("fast", "slow"):
                return None, f"placed as a {behaviour}, and its rate is {rate['status']}"

        if ongoing:
            return None, "the anomaly has not ended"
        latest = [rs["created"], *(h["registered_at"] for h in hypotheses)]
        last = self.meta.list_anomalies(series=series, origin="live", limit=1)
        if last:
            latest.append(last[0]["end_time"])
        if now - max(_when(t) for t in latest) < quiet:
            return None, f"something new in the last {self.quiet_days} days"

        if any(h["kind"] == "null" and h["status"] == "supported" for h in hypotheses):
            return "coincidence", "no proposed cause did better than chance"
        evidence = self.meta.list_evidence(rs["id"], limit=1)
        results = evidence[0]["results"] if evidence else {}
        live = [
            h
            for h in causes
            if h["status"] != "refuted"
            and not {"untestable", "too_slow"} & set(results.get(str(h["id"]), {"untestable": True}))
        ]
        if live:
            return None, f"{len(live)} cause(s) still being tested"
        if not causes:
            return "unanswerable", "no cause was ever proposed"
        refuted = sum(1 for h in causes if h["status"] == "refuted")
        return "unanswerable", f"of {len(causes)} causes, {refuted} refuted and the rest cannot be tested"

    def survey(self, now: datetime | None = None) -> list[dict[str, Any]]:
        now = now or datetime.now(UTC)
        found = []
        for rs in self.meta.list_rival_sets(status="open", limit=1_000_000):
            outcome, why = self.judge(rs, now)
            found.append({"id": rs["id"], "outcome": outcome, "why": why})
        return found

    def summary(self) -> dict[str, Any]:
        """How the site's questions stand: how many have ended and how, how
        many would, and why the rest stay open."""
        ended: dict[str, int] = {}
        would: dict[str, int] = {}
        waiting: dict[str, int] = {}
        total = 0
        for rs in self.meta.list_rival_sets(limit=1_000_000):
            if rs["anomaly_id"] is None:
                continue
            total += 1
            if rs["status"] == "closed":
                key = rs.get("outcome") or "closed by a person"
                ended[key] = ended.get(key, 0) + 1
            elif rs.get("outcome"):
                would[rs["outcome"]] = would.get(rs["outcome"], 0) + 1
            else:
                key = rs.get("outcome_why") or "not looked at yet"
                key = "causes still being tested" if key.endswith("still being tested") else key
                waiting[key] = waiting.get(key, 0) + 1
        good = sum(by.get("explained", 0) + by.get("expected", 0) for by in (ended, would))
        return {
            "mode": self.mode,
            "quiet_days": self.quiet_days,
            "settled_at": self.meta.get_value("settled_at"),
            "questions": total,
            "ended": dict(sorted(ended.items())),
            "would_end": dict(sorted(would.items())),
            "open_because": dict(sorted(waiting.items(), key=lambda kv: -kv[1])),
            # The measure the design sets for going on past step 3.
            "explained_or_expected": good,
            "share_explained_or_expected": round(good / total, 3) if total else None,
        }

    # Writing: through Runtime.write.

    def store(self, found: list[dict[str, Any]], now: datetime | None = None) -> dict[str, int]:
        """Keep each verdict with its set. In mode "on" a set with an outcome
        is closed: it is no longer re-tested, and its open recommendations are
        withdrawn. Its hypotheses and evidence stay."""
        now = now or datetime.now(UTC)
        out: dict[str, int] = {"open": 0}
        for row in found:
            rs = self.meta.get_rival_set(row["id"])
            if rs is None or rs["status"] != "open":
                continue
            changes: dict[str, Any] = {"outcome": row["outcome"], "outcome_why": row["why"]}
            if row["outcome"] != rs.get("outcome"):
                changes["outcome_at"] = now.isoformat() if row["outcome"] else None
            if row["outcome"] is None:
                out["open"] += 1
            else:
                out[row["outcome"]] = out.get(row["outcome"], 0) + 1
                if self.mode == "on":
                    changes["status"] = "closed"
                    for rec in self.meta.list_recommendations(rival_set_id=row["id"], status="open"):
                        self.meta.update_recommendation(rec["id"], {"status": "withdrawn"})
            self.meta.update_rival_set(row["id"], changes)
        self.meta.set_value("settled_at", now.isoformat())
        return out

    def reopen(self, effect: dict[str, Any], anomaly: dict[str, Any]) -> int | None:
        """The same series has broken again: the one question about it, if
        settling ended it, is opened again with what it had learned."""
        for rs in self.meta.list_rival_sets(status="closed", limit=1_000_000):  # newest first
            if rs["effect"] == effect and rs["until"] is None and rs.get("outcome"):
                note = {
                    "source": "system",
                    "text": f"Reopened: it had ended as {rs['outcome']} ({rs['outcome_why']}), "
                    f"and the series broke again at {anomaly.get('start_time')}.",
                }
                self.meta.update_rival_set(
                    rs["id"],
                    {
                        "status": "open",
                        "outcome": None,
                        "outcome_why": None,
                        "outcome_at": None,
                        "anomaly_id": anomaly.get("id"),
                        "notes": [*rs["notes"], note],
                    },
                )
                return rs["id"]
        return None
