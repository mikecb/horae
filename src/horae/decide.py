"""The planner: what is worth testing or doing next, and why.

For each open rival set it weighs three kinds of recommendation:

- *test*: deliberately hold a cause's condition on and off, and see whether
  the effect follows. Ranked by how much it is expected to teach, per effort.
- *remedy*: act on a cause that is supported, when the effect is unwanted.
- *investigate*: look for more candidates, when no listed cause explains it.

Horae only recommends. A person decides, acts, and reports back.
"""

from __future__ import annotations

from datetime import datetime
from math import exp
from typing import Any

import numpy as np

from horae.belief.likelihood import FAMILIES
from horae.belief.service import SUPPORTED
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

    def lever_for(self, condition: dict[str, Any]) -> Lever | None:
        return next((lv for lv in self.levers if lv.fits(condition)), None)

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
                wanted.append(self._investigate(rs, unlisted))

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
        name = self._name(h["condition"])
        state = h["condition"].get("state")
        common = {
            # Whether a client could carry this out once a person approves it.
            "executable": int(
                self.actions_enabled
                and lever.actuated
                and not lever.one_sided
                and isinstance(state, str)
                and lever.other_state(state) is not None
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
                        f"windows of {hours:g} hours and the opposite for {n}, at times chosen "
                        f"without regard to the effect. Report each stretch to Horae."
                    )
                out.append(
                    {
                        **common,
                        "kind": "test",
                        "title": f"Test whether {name} is a cause",
                        "reason": (
                            f"“{h['title']}” stands at {belief:.0%} from watching alone, which cannot tell a "
                            f"cause from something that travels with one. This test is expected to yield "
                            f"{gain:.2f} bits and has a {settles:.0%} chance of settling it either way."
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

        advice = lever.remedy_for(h["condition"])
        difference = float(y[held].mean() - y[~held].mean()) if held.any() and (~held).any() else 0.0
        unwanted = anomaly is not None and (difference > 0) == (anomaly["direction"] == "high")
        if advice and h["status"] == "supported" and belief >= SUPPORTED and unwanted:
            sure = (
                "shown by a deliberate test"
                if h["basis"] == "interventional"
                else "associated, not yet shown to cause it"
            )
            when = h["condition"].get("time")
            out.append(
                {
                    **common,
                    "kind": "remedy",
                    "title": advice.format(name=name, time=when),
                    "reason": (
                        f"“{h['title']}” is supported at {belief:.0%} ({sure}). When it holds, the effect is "
                        f"{difference:+.3g} per window, in the direction of the anomaly that raised this."
                    ),
                    "plan": {"steps": advice.format(name=name, time=when)},
                    "expected_information_bits": None,
                    "chance_decisive": None,
                    # A remedy for a supported cause outranks any test.
                    "score": round(1 + belief / (1 + lever.effort), 4),
                }
            )
        return out

    @staticmethod
    def _investigate(rs, unlisted) -> dict[str, Any]:
        p = unlisted["posterior"]
        return {
            "hypothesis_id": unlisted["id"],
            "kind": "investigate",
            "title": "Look for other causes",
            "reason": (
                f"No listed cause explains the effect: “a cause that has not been proposed” stands at "
                f"{p:.0%}. The effect comes and goes in a way none of them accounts for."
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
        return self.meta.get_recommendation(rec_id)
