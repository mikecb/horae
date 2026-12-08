"""The planner: what is worth testing or doing next, and why.

For each open rival set it weighs three kinds of recommendation:

- *test*: deliberately hold a cause's condition on and off, and see whether
  the effect follows. Ranked by how much it is expected to teach, per effort.
- *remedy*: act on a cause that is supported, when the effect is unwanted.
- *investigate*: look for more candidates, when no listed cause explains it.

Horae only recommends. A person decides, acts, and reports back.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, tzinfo
from math import exp
from typing import Any

import numpy as np

from horae import objectives as goals
from horae import operations, signals
from horae.belief.likelihood import FAMILIES
from horae.belief.service import SUPPORTED
from horae.connectors import Connectors
from horae.packs import Lever
from horae.store import MetaStore

SIMULATIONS = 300
MIN_BITS = 0.05  # a test expected to teach less than this is not worth asking for
DECISIVE = (0.05, 0.9)  # a deliberate test settles the matter outside these
# Watching can establish that a condition goes with an effect, never that it
# causes it. Until a deliberate test has been run, this is the chance given to
# an association being causal, however strong the association.
CAUSAL_IF_ASSOCIATED = 0.5


def _entropy(p: np.ndarray | float) -> np.ndarray:
    p = np.clip(p, 1e-12, 1 - 1e-12)
    return -(p * np.log2(p) + (1 - p) * np.log2(1 - p))


def expected_gain(
    y_on: np.ndarray,
    y_off: np.ndarray,
    kind: str,
    belief: float,
    discount: float,
    n_on: int,
    n_off: int,
    seed: int = 0,
) -> tuple[float, float]:
    """What a test with ``n_on`` windows held on and ``n_off`` held off is
    expected to achieve, by simulating its possible outcomes.

    Returns the expected information about whether the condition is a cause,
    in bits, and the chance the test settles it either way.
    """
    rng = np.random.default_rng(seed)
    y_all = np.concatenate([y_on, y_off])
    family = FAMILIES[kind](y_all)
    base = {name: family.logml(v) for name, v in (("on", y_on), ("off", y_off), ("all", y_all))}
    belief = min(max(belief, 1e-6), 1 - 1e-6)
    prior_odds = belief / (1 - belief)
    after = np.empty(SIMULATIONS)
    settled = 0
    for i in range(SIMULATIONS):
        if rng.random() < belief:  # a world where the condition matters
            new_on, new_off = family.predict(y_on, rng, n_on), family.predict(y_off, rng, n_off)
        elif n_on:  # a world where it does not: forcing it changes nothing
            both = family.predict(y_all, rng, n_on + n_off)
            new_on, new_off = both[:n_on], both[n_on:]
        else:  # ...so undoing it leaves things as they were with it
            new_on, new_off = family.predict(y_on, rng, 0), family.predict(y_on, rng, n_off)
        new = np.concatenate([new_on, new_off])
        # How the new windows shift overall belief, given everything already seen.
        shift = (
            family.logml(np.concatenate([y_on, new_on]))
            - base["on"]
            + family.logml(np.concatenate([y_off, new_off]))
            - base["off"]
            - (family.logml(np.concatenate([y_all, new])) - base["all"])
        )
        odds = prior_odds * exp(min(max(discount * shift, -700), 700))
        after[i] = odds / (1 + odds)
        # The verdict the test itself would return, from even odds. With
        # nothing held on, undoing is judged by whether the effect returns to
        # how it was without the condition or stays as it was with it.
        if n_on:
            alone = shift
        else:
            alone = (family.logml(np.concatenate([y_off, new_off])) - base["off"]) - (
                family.logml(np.concatenate([y_on, new_off])) - base["on"]
            )
        verdict = 1 / (1 + exp(-min(max(discount * alone, -700), 700)))
        settled += verdict <= DECISIVE[0] or verdict >= DECISIVE[1]
    gain = float(_entropy(belief) - _entropy(after).mean())
    return max(gain, 0.0), settled / SIMULATIONS


class Planner:
    def __init__(self, meta: MetaStore, levers: list[Lever], actions_enabled: bool = False):
        self.meta = meta
        self.levers = levers
        self.actions_enabled = actions_enabled
        # Set by the runtime. Without it, recommendations are ranked as before.
        self.objectives: goals.Objectives | None = None
        self.connectors: Connectors | None = None
        self.zone: tzinfo | None = None  # the site's time zone, for wording

    def lever_for(self, condition: dict[str, Any]) -> Lever | None:
        entity = condition.get("entity")
        found = self.meta.get_entity(entity) if entity and self.meta else None
        kind = (found or {}).get("kind")
        # What a connector said a thing is outranks what its id happens to look
        # like: a motion sensor on a door is not a door.
        declared = next((lv for lv in self.levers if lv.fits(condition, kind, by_kind=True)), None)
        return declared or next((lv for lv in self.levers if lv.fits(condition, kind)), None)

    def can_be_carried_out(self, lever: Lever, condition: dict[str, Any], now: datetime) -> bool:
        """Whether a client could do this if a person approved it: actions are
        on, the lever is one a client may set, the operation can be undone, and
        a connector that is in touch has said it can do it to this entity."""
        state = condition.get("state")
        return bool(
            self.actions_enabled
            and lever.actuated
            and not lever.one_sided
            and isinstance(state, str)
            and lever.other_state(state) is not None
            and operations.undoable(lever.operation)
            and self.connectors is not None
            and self.connectors.capable(lever.operation, condition.get("entity") or "", now)
        )

    def refresh_executable(self, now: datetime) -> int:
        """Bring open recommendations in line with the connectors now in touch.
        Returns how many changed."""
        changed = 0
        for rec in self.meta.list_recommendations(status="open"):
            if rec["kind"] == "schedule":
                # Every lever in the schedule needs a connector that can set it.
                signals_ = [
                    {"kind": "state", "entity": lv["entity"], "state": lv["on"]}
                    for lv in (rec["plan"] or {}).get("levers", [])
                ]
                levers = [self.lever_for(s) for s in signals_]
                able = int(
                    bool(levers)
                    and all(lv and self.can_be_carried_out(lv, s, now) for lv, s in zip(levers, signals_))
                )
                if able != int(rec["executable"] or 0):
                    self.meta.update_recommendation(rec["id"], {"executable": able})
                    changed += 1
                continue
            h = self.meta.get_hypothesis(rec["hypothesis_id"]) if rec["hypothesis_id"] else None
            lever = self.lever_for(h["condition"]) if h and h["condition"] else None
            if lever is None:
                continue
            able = int(self.can_be_carried_out(lever, h["condition"], now))
            if able != int(rec["executable"] or 0):
                self.meta.update_recommendation(rec["id"], {"executable": able})
                changed += 1
        return changed

    def plan(self, set_id: int, data: dict[str, Any]) -> list[dict[str, Any]]:
        """Bring the set's recommendations up to date with its latest test."""
        rs = self.meta.get_rival_set(set_id)
        wanted: list[dict[str, Any]] = []
        if rs and rs["status"] == "open":
            hypotheses = self.meta.list_hypotheses(rival_set_id=set_id)
            anomaly = self.meta.get_anomaly(rs["anomaly_id"]) if rs["anomaly_id"] else None
            for h in hypotheses:
                if h["kind"] == "cause" and h["status"] not in ("stale", "refuted"):
                    wanted += self._for_cause(rs, h, anomaly, data)
            unlisted = next((h for h in hypotheses if h["kind"] == "catch_all"), None)
            if unlisted and (unlisted["posterior"] or 0) >= 0.5:
                wanted.append(self._investigate(rs, unlisted, self.subject(rs, anomaly)))

        existing = {
            (r["kind"], r["hypothesis_id"]): r for r in self.meta.list_recommendations(rival_set_id=set_id)
        }
        for rec in wanted:
            old = existing.pop((rec["kind"], rec["hypothesis_id"]), None)
            if old is None:
                self.meta.insert_recommendation({**rec, "rival_set_id": set_id})
            elif old["status"] == "open":
                self.meta.update_recommendation(old["id"], rec)
            # One that was accepted, rejected or done is left as the person left it.
        for old in existing.values():
            if old["status"] == "open":
                self.meta.update_recommendation(old["id"], {"status": "withdrawn"})
        return self.meta.list_recommendations(rival_set_id=set_id, status="open")

    def _name(self, condition: dict[str, Any]) -> str:
        entity = condition.get("entity")
        found = self.meta.get_entity(entity) if entity else None
        return (found or {}).get("name") or entity or "the change"

    def _series_name(self, series: str) -> str:
        kind, _, rest = series.partition(":")
        if kind == "reading":
            return self._name({"entity": rest})
        return f"log lines like template {rest}" if kind == "template" else series

    def subject(self, rs: dict[str, Any], anomaly: dict[str, Any] | None) -> dict[str, str]:
        """What a recommendation is about, in words: the anomaly that raised the
        question if there is one, or else the effect being explained. ``short``
        fits a title; ``text`` opens a reason."""
        effect = rs["effect"]
        kind = effect.get("kind")
        if kind in ("series", "exceeds"):
            short = self._series_name(effect["series"])
        else:
            short = self._name({"entity": effect.get("entity")}) if effect.get("entity") else rs["title"]
        if kind == "exceeds":
            bound = (
                f"above {effect['above']:g}"
                if effect.get("above") is not None
                else f"below {effect['below']:g}"
            )
            short = f"{short} {bound}"
        elif kind == "event" and effect.get("contains"):
            short = f"“{effect['contains']}” in {short}"
        elif kind == "anomaly":
            short = f"anomalies in {short}"
        elif kind == "state":
            short = f"{short} being {effect.get('state')}"
        if anomaly:
            began = datetime.fromisoformat(anomaly["start_time"]).astimezone(self.zone)
            moved = {"high": "rise", "low": "drop"}.get(anomaly.get("direction") or "", "change")
            what = self._series_name(anomaly["series"])
            return {
                "short": what,
                "text": f"The {moved} in {what} that began {began:%a %d %b %H:%M} (anomaly {anomaly['id']}).",
            }
        return {"short": short, "text": f"The question: {rs['title']}."}

    def _for_cause(self, rs, h, anomaly, data) -> list[dict[str, Any]]:
        lever = self.lever_for(h["condition"])
        if lever is None:
            return []  # nothing declared that could set this condition
        held = data["conditions"].get(h["id"])
        if held is None:
            return []
        y = data["y"]
        belief = h["posterior"] or 0.0
        causal = belief if h["basis"] == "interventional" else belief * CAUSAL_IF_ASSOCIATED
        hours = rs["window_seconds"] / 3600
        window = f"{hours:g}-hour" if hours != 1 else "one-hour"
        name = self._name(h["condition"])
        state = h["condition"].get("state")
        about = self.subject(rs, anomaly)
        common = {
            # Whether a client could carry this out once a person approves it.
            "executable": int(
                self.can_be_carried_out(lever, h["condition"], data.get("now") or datetime.now(UTC))
            ),
            "hypothesis_id": h["id"],
            "lever": f"{lever.pack}/{lever.id}",
            "effort": lever.effort,
            "risk": lever.risk,
            "posterior_at": belief,
        }
        out: list[dict[str, Any]] = []

        if h["basis"] != "interventional":
            best = None
            for n in (3, 6):
                n_on = 0 if lever.one_sided else n
                gain, settles = expected_gain(
                    y[held], y[~held], data["kind"], causal, data["discount"], n_on, n
                )
                best = (n, n_on, gain, settles)
                if settles >= 0.7:
                    break
            n, n_on, gain, settles = best
            if gain >= MIN_BITS:
                state = h["condition"].get("state")
                if lever.one_sided:
                    steps = f"{lever.how} Leave it undone for at least {n * hours:g} hours."
                else:
                    steps = (
                        f"{lever.how} Hold it {state if isinstance(state, str) else 'on'} for {n} "
                        f"{window} windows and the opposite for {n}, at times chosen without regard "
                        f"to {about['short']}. Report each stretch to Horae."
                    )
                held_as = f" being {state}" if isinstance(state, str) and not lever.one_sided else ""
                out.append(
                    {
                        **common,
                        "kind": "test",
                        "title": f"Test whether {name}{held_as} affects {about['short']}",
                        "reason": (
                            f"{about['text']} One explanation, “{h['title']}”, stands at {belief:.0%} from "
                            f"watching alone, which cannot tell a cause from something that travels with "
                            f"one. This test is expected to yield {gain:.2f} bits and has a {settles:.0%} "
                            f"chance of settling it either way."
                        ),
                        "plan": {
                            "steps": steps,
                            "windows_held": n_on,
                            "windows_not_held": n,
                            "window_seconds": rs["window_seconds"],
                        },
                        "expected_information_bits": round(gain, 3),
                        "chance_decisive": round(settles, 3),
                        "score": round(gain / (1 + lever.effort), 4),
                    }
                )

        # What the objectives on this effect's series make of removing the
        # condition, and of testing it.
        touched: list[dict[str, Any]] = []
        on_remedy: list[dict[str, Any]] = []
        on_test: list[dict[str, Any]] = []
        now = data.get("now") or datetime.now(UTC)
        test = out[0] if out else None
        if self.objectives and rs["effect"].get("kind") == "series":
            touched = self.objectives.touching(rs["effect"]["series"])
            on_remedy, on_test = goals.effects(
                touched,
                y,
                held,
                rs["window_seconds"],
                causal,
                test["plan"]["windows_held"] if test else 0,
                test["plan"]["windows_not_held"] if test else 0,
                now,
            )
        fix = goals.weigh_remedy(touched, on_remedy)

        if test and touched:
            spent = {o["id"]: self.objectives.test_spending(o, now) for o in touched}
            allowed = goals.weigh_test(touched, on_test, spent)
            test["effects"] = on_test
            if not allowed["eligible"]:
                out.clear()  # the test would cost more than the objectives permit
                test = None

        advice = lever.remedy_for(h["condition"])
        difference = float(y[held].mean() - y[~held].mean()) if held.any() and (~held).any() else 0.0
        unwanted = anomaly is not None and (difference > 0) == (anomaly["direction"] == "high")
        supported = h["status"] == "supported" and belief >= SUPPORTED
        # A cheap fix for something in trouble is done at once. Anything dearer,
        # or in no hurry, is worth a test first.
        act_now = fix["tier"] >= 2 and lever.effort <= 2
        remedy = None
        if advice and supported and fix["eligible"] and (unwanted or fix["tier"] >= 1):
            sure = (
                "shown by a deliberate test"
                if h["basis"] == "interventional"
                else "associated, not yet shown to cause it"
            )
            when = h["condition"].get("time")
            reason = (
                f"{about['text']} “{h['title']}” is supported at {belief:.0%} ({sure}). When it holds, "
                f"{about['short']} is {difference:+.3g} per window"
            )
            reason += ", in the direction of the anomaly that raised this." if unwanted else "."
            if fix["tier"] >= 2:
                reason += f" It serves “{fix['why']}”, which is in trouble."
            elif fix["tier"] == 1:
                reason += f" It saves on “{fix['why']}”."
            if fix["trade"]:
                reason += " It helps one objective at the cost of another of the same rank: your call."
            remedy = {
                **common,
                "kind": "remedy",
                "title": advice.format(name=name, time=when),
                "reason": reason,
                "plan": {"steps": advice.format(name=name, time=when), "predicted_change": -difference},
                "expected_information_bits": None,
                "chance_decisive": None,
                "effects": on_remedy or None,
                # With no objective in play, a remedy for a supported cause
                # outranks any test. With one, urgency decides.
                "score": round(
                    10 * fix["tier"] + fix["helps"] if fix["tier"] else 1 + belief / (1 + lever.effort), 4
                ),
            }
            out.append(remedy)

        if test and fix["tier"] >= 1 and fix["eligible"] and not (remedy and act_now):
            # The objective can wait, or the fix is not cheap: find out first.
            test["score"] = round(10 * fix["tier"] + 1 + min(test["expected_information_bits"], 1.0) / 10, 4)
            test["reason"] += f" It bears on “{fix['why']}”, so it is worth settling before acting."
        return out

    @staticmethod
    def _investigate(rs, unlisted, about: dict[str, str]) -> dict[str, Any]:
        p = unlisted["posterior"]
        return {
            "hypothesis_id": unlisted["id"],
            "kind": "investigate",
            "title": f"Look for other causes of {about['short']}",
            "reason": (
                f"{about['text']} No listed cause explains it: “a cause that has not been proposed” "
                f"stands at {p:.0%}. The effect comes and goes in a way none of them accounts for."
            ),
            "plan": {
                "steps": (
                    "Add hypotheses to the rival set, declare relations between the affected entity and "
                    "its neighbours, or run the investigation again with an LLM configured."
                )
            },
            "executable": 0,
            "lever": None,
            "effort": None,
            "risk": None,
            "expected_information_bits": None,
            "chance_decisive": None,
            "score": round(p, 4),
            "posterior_at": p,
        }

    def decide(self, rec_id: int, status: str, outcome: str | None, now: datetime) -> dict[str, Any] | None:
        rec = self.meta.get_recommendation(rec_id)
        if rec is None:
            return None
        allowed = {"open": {"accepted", "rejected"}, "accepted": {"done", "rejected"}}
        if status not in allowed.get(rec["status"], set()):
            raise ValueError(f"a recommendation that is {rec['status']} cannot become {status}")
        changes: dict[str, Any] = {"status": status, "decided_at": now.isoformat()}
        if outcome:
            changes["outcome"] = outcome
        self.meta.update_recommendation(rec_id, changes)
        if status == "done":
            self.remedy_done(rec, now)
        return self.meta.get_recommendation(rec_id)

    # Predicted against realized

    OUTCOME_WINDOWS = 6  # windows before and after a remedy that are compared

    def _level(self, series: str, start: datetime, end: datetime) -> float | None:
        ctx = self.objectives.ctx
        lo, hi = int(start.timestamp()) // ctx.bucket, int(end.timestamp()) // ctx.bucket
        if hi <= lo:
            return None
        values, _ = signals.evaluate({"kind": "series", "series": series}, ctx, lo, hi)
        values = values[np.isfinite(values)]
        return float(values.mean()) if len(values) else None

    def remedy_done(self, rec: dict[str, Any], now: datetime) -> None:
        """Note what a remedy was predicted to do, so it can be held to it."""
        if rec["kind"] != "remedy":
            return
        rs = self.meta.get_rival_set(rec["rival_set_id"])
        if rec["kind"] != "remedy" or self.objectives is None or rs["effect"].get("kind") != "series":
            return
        span = timedelta(seconds=self.OUTCOME_WINDOWS * rs["window_seconds"])
        series = rs["effect"]["series"]
        self.meta.insert_outcome(
            {
                "recommendation_id": rec["id"],
                "rival_set_id": rs["id"],
                "series": series,
                "predicted_change": (rec.get("plan") or {}).get("predicted_change"),
                "baseline": self._level(series, now - span, now),
                "window_seconds": rs["window_seconds"],
                "done_at": now.isoformat(),
                "due_at": (now + span).isoformat(),
            }
        )

    def measure_outcomes(self, now: datetime) -> int:
        """Fill in what was actually seen after each remedy whose time is up."""
        measured = 0
        for o in self.meta.list_outcomes(pending=True):
            if o["due_at"] > now.isoformat() or self.objectives is None:
                continue
            after = self._level(
                o["series"], datetime.fromisoformat(o["done_at"]), datetime.fromisoformat(o["due_at"])
            )
            realized = after - o["baseline"] if after is not None and o["baseline"] is not None else None
            self.meta.update_outcome(o["id"], {"realized_change": realized, "measured_at": now.isoformat()})
            measured += 1
        return measured
