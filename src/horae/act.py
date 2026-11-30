"""Actions: asking a client to change something, once a person has approved.

Horae holds no credentials for the system it watches and never touches it.
It publishes a request; a client (the Home Assistant integration, for a home)
claims it, carries it out and reports what happened. Every step is audited.

A plan is approved as a whole. A test plan holds a device in each of its two
states for a set of windows, in random order, and then puts it back. Each
stretch it holds is recorded as a deliberate test, which is what lets the
belief engine say the condition causes the effect.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import numpy as np

from horae import operations, signals
from horae.belief.service import Beliefs
from horae.decide import Planner
from horae.packs import Lever
from horae.store import EventStore, MetaStore

TTL = 600  # seconds a due action may wait to be claimed, or a claimed one to report
REMEDY_WINDOWS = 6  # windows after a remedy that count as the condition held off
ACTIVE = ("approved", "dispatched")
FORWARD = ("test", "remedy", "schedule")  # kinds that change things; restores and rollbacks undo
HOLDING = ("test", "schedule")  # kinds that end with the device put back as it was


class ActionError(ValueError):
    """The request cannot be carried out as things stand."""


class Actions:
    def __init__(self, events: EventStore, meta: MetaStore, beliefs: Beliefs, planner: Planner, mode: str):
        if mode not in ("off", "approve"):
            raise ValueError(f"HORAE_ACTIONS must be off or approve, not {mode!r}")
        self.events = events
        self.meta = meta
        self.beliefs = beliefs
        self.planner = planner
        self.mode = mode
        self._announced: set[int] = set()  # actions already announced as due

    @property
    def enabled(self) -> bool:
        return self.mode == "approve"

    def halted(self) -> bool:
        return self.meta.get_value("actions_halted") == "1"

    # Approval

    def approve(
        self, rec_id: int, actor: str, now: datetime, start: datetime | None = None
    ) -> dict[str, Any]:
        """Approve a recommendation's plan and publish its actions."""
        if not self.enabled:
            raise ActionError("actions are switched off; set HORAE_ACTIONS=approve to allow them")
        if self.halted():
            raise ActionError("actions are halted")
        rec = self.meta.get_recommendation(rec_id)
        if rec is None:
            raise KeyError(rec_id)
        if rec["status"] not in ("open", "accepted") or rec["kind"] not in FORWARD:
            raise ActionError(f"a {rec['kind']} recommendation that is {rec['status']} cannot be approved")
        if rec["kind"] == "schedule":
            return self._approve_schedule(rec, actor, now, start)
        h = self.meta.get_hypothesis(rec["hypothesis_id"])
        rs = self.meta.get_rival_set(rec["rival_set_id"])
        lever, entity, state, other = self._target(h["condition"])
        if any(a["status"] in ACTIVE for a in self.meta.list_actions(entity=entity)):
            raise ActionError(f"another plan is already acting on {entity}")
        day_ago = (now - timedelta(days=1)).isoformat()
        recent = {
            a["recommendation_id"]
            for a in self.meta.list_actions(entity=entity)
            if a["created"] >= day_ago and a["kind"] in FORWARD
        }
        if len(recent) >= lever.max_per_day:
            raise ActionError(f"{entity} has had {lever.max_per_day} plans in the last day, its limit")
        prior = self.events.state_changes(entity, now, now)
        if not prior or prior[0][1] not in lever.states:
            raise ActionError(f"Horae has not seen the state of {entity}, so it could not put it back")
        before = prior[0][1]
        self._check_preconditions(lever, entity, now)
        if not self.planner.can_be_carried_out(lever, h["condition"], now):
            raise ActionError(f"no connector in touch has said it can {lever.operation} {entity}")

        common = {
            "recommendation_id": rec_id,
            "rival_set_id": rec["rival_set_id"],
            "hypothesis_id": h["id"],
            "lever": f"{lever.pack}/{lever.id}",
            "entity": entity,
            "undo_state": before,
            "approved_by": actor,
            "created": now.isoformat(),
        }

        def request(kind: str, to: str, at: datetime, held: bool | None, until: datetime | None) -> None:
            self.meta.insert_action(
                {
                    **common,
                    "kind": kind,
                    "operation": operations.make(lever.operation, entity=entity, state=to),
                    "held": held,
                    "not_before": at.isoformat(),
                    "hold_until": until.isoformat() if until else None,
                }
            )

        window = timedelta(seconds=rs["window_seconds"])
        if rec["kind"] == "test":
            width = rs["window_seconds"]
            first = start or now + timedelta(seconds=60)
            # Windows are judged on the clock, so each step begins on a boundary.
            first = datetime.fromtimestamp(-(-first.timestamp() // width) * width, now.tzinfo)
            order = [True] * rec["plan"]["windows_held"] + [False] * rec["plan"]["windows_not_held"]
            # The order is random so that it cannot line up with anything else
            # that follows a pattern.
            np.random.default_rng(rec_id).shuffle(order)
            for i, held in enumerate(order):
                at = first + i * window
                request("test", state if held else other, at, held, at + window)
            request("restore", before, first + len(order) * window, None, None)
        else:
            request("remedy", other, now, False, now + REMEDY_WINDOWS * window)

        self.meta.update_recommendation(rec_id, {"status": "approved", "decided_at": now.isoformat()})
        self.meta.audit(actor, "plan.approved", recommendation_id=rec_id, detail={"entity": entity})
        return self.describe(rec_id)

    def _approve_schedule(
        self, rec: dict[str, Any], actor: str, now: datetime, seen: datetime | None
    ) -> dict[str, Any]:
        """Turn a planned schedule into actions: each change of each lever at
        its time, then everything put back as it was when the horizon ends."""
        plan = rec["plan"]
        start = datetime.fromisoformat(plan["start"])
        step = timedelta(seconds=plan["step_seconds"])
        # The plan is made again as things change, so the person says which
        # one they looked at, and one that has gone out of date is not run.
        if seen is not None and seen.tzinfo is None:
            seen = seen.replace(tzinfo=start.tzinfo)
        if seen is None or seen != start:
            raise ActionError(f"say which plan is approved by sending its start, {plan['start']}")
        if now >= start + 2 * step:
            raise ActionError("this plan is out of date; a new one will replace it shortly")
        end = start + len(plan["schedule"]) * step
        day_ago = (now - timedelta(days=1)).isoformat()
        requests: list[dict[str, Any]] = []
        for i, lv in enumerate(plan["levers"]):
            entity = lv["entity"]
            condition = {"kind": "state", "entity": entity, "state": lv["on"]}
            lever = self.planner.lever_for(condition)
            if lever is None or f"{lever.pack}/{lever.id}" != lv["lever"] or not lever.actuated:
                raise ActionError(f"no declared lever lets a client set {entity}")
            if any(a["status"] in ACTIVE for a in self.meta.list_actions(entity=entity)):
                raise ActionError(f"another plan is already acting on {entity}")
            recent = {
                a["recommendation_id"]
                for a in self.meta.list_actions(entity=entity)
                if a["created"] >= day_ago and a["kind"] in FORWARD
            }
            if len(recent) >= lever.max_per_day:
                raise ActionError(f"{entity} has had {lever.max_per_day} plans in the last day, its limit")
            prior = self.events.state_changes(entity, now, now)
            if not prior or prior[0][1] not in lever.states:
                raise ActionError(f"Horae has not seen the state of {entity}, so it could not put it back")
            before = prior[0][1]
            if before != plan["before"][i]:
                raise ActionError(f"{entity} has changed since this plan was made")
            self._check_preconditions(lever, entity, now)
            if not self.planner.can_be_carried_out(lever, condition, now):
                raise ActionError(f"no connector in touch has said it can {lever.operation} {entity}")
            common = {
                "recommendation_id": rec["id"],
                "rival_set_id": 0,
                "hypothesis_id": None,
                "lever": lv["lever"],
                "entity": entity,
                "undo_state": before,
                "approved_by": actor,
                "created": now.isoformat(),
            }
            state = before
            for change in plan["steps"]:
                if change["entity"] != entity or change["state"] == state:
                    continue
                state = change["state"]
                requests.append(
                    {
                        **common,
                        "kind": "schedule",
                        "operation": operations.make(lever.operation, entity=entity, state=state),
                        "not_before": max(datetime.fromisoformat(change["at"]), now).isoformat(),
                    }
                )
            if state != before:
                requests.append(
                    {
                        **common,
                        "kind": "restore",
                        "operation": operations.make(lever.operation, entity=entity, state=before),
                        "not_before": end.isoformat(),
                    }
                )
        if not requests:
            raise ActionError("this plan changes nothing")
        for request in sorted(requests, key=lambda r: r["not_before"]):
            self.meta.insert_action(request)
        self.meta.update_recommendation(rec["id"], {"status": "approved", "decided_at": now.isoformat()})
        entities = [lv["entity"] for lv in plan["levers"]]
        self.meta.audit(actor, "plan.approved", recommendation_id=rec["id"], detail={"entities": entities})
        return self.describe(rec["id"])

    def describe(self, rec_id: int) -> dict[str, Any]:
        return {
            "recommendation": self.meta.get_recommendation(rec_id),
            "actions": self.meta.list_actions(recommendation_id=rec_id),
        }

    def _target(self, condition: dict[str, Any]) -> tuple[Lever, str, str, str]:
        lever = self.planner.lever_for(condition)
        state = condition.get("state")
        other = lever.other_state(state) if lever and isinstance(state, str) else None
        if lever is None or not lever.actuated or lever.one_sided or other is None:
            raise ActionError("no declared lever lets a client set this condition; it is done by hand")
        return lever, condition["entity"], state, other

    def _check_preconditions(self, lever: Lever, entity: str, now: datetime) -> None:
        bucket = self.beliefs.bucket
        hi = int(now.timestamp()) // bucket + 1
        for rule in lever.preconditions:
            spec = {
                k: v.replace("{entity}", entity) if isinstance(v, str) else v
                for k, v in rule["signal"].items()
            }
            values, _ = signals.evaluate(spec, self.beliefs.ctx, hi - 2, hi)
            if bool(np.nan_to_num(values).any()) != bool(rule.get("must_be", True)):
                raise ActionError(rule.get("reason") or "a precondition of this lever does not hold")

    # The client's side

    def due(self, now: datetime) -> list[dict[str, Any]]:
        """Approved actions whose time has come."""
        halted = self.halted()
        return [
            a
            for a in self.meta.list_actions(status="approved")
            if a["not_before"] <= now.isoformat() and not (halted and a["kind"] in FORWARD)
        ]

    def claim(self, action_id: int, actor: str, now: datetime) -> dict[str, Any]:
        """Take an action to carry out, so that no other client does too."""
        a = self._get(action_id)
        if a["status"] != "approved":
            raise ActionError(f"an action that is {a['status']} cannot be claimed")
        if a["not_before"] > now.isoformat():
            raise ActionError(f"this action is not due until {a['not_before']}")
        if self.halted() and a["kind"] in FORWARD:
            raise ActionError("actions are halted")
        connectors = self.planner.connectors
        # Claiming shows the connector is in touch, so only what it registered
        # matters here: a restore must not wait on a missed heartbeat.
        if not (connectors and connectors.registered(actor, a["operation"]["operation"], a["entity"])):
            raise ActionError(f"{actor} has not registered that it can do this to {a['entity']}")
        self.meta.update_action(
            action_id, {"status": "dispatched", "claimed_by": actor, "claimed_at": now.isoformat()}
        )
        self.meta.audit(
            actor, "action.claimed", recommendation_id=a["recommendation_id"], action_id=action_id
        )
        return self._get(action_id)

    def result(
        self,
        action_id: int,
        outcome: str,
        actor: str,
        now: datetime,
        previous_state: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Record what happened to a claimed action, and deal with the consequences."""
        a = self._get(action_id)
        if a["status"] != "dispatched":
            raise ActionError(f"an action that is {a['status']} cannot report a result")
        self.meta.update_action(
            action_id,
            {
                "status": outcome,
                "completed_at": now.isoformat(),
                "previous_state": previous_state,
                "note": note,
            },
        )
        rec_id = a["recommendation_id"]
        self.meta.audit(
            actor,
            f"action.{outcome}",
            recommendation_id=rec_id,
            action_id=action_id,
            detail={"note": note} if note else None,
        )
        if outcome != "succeeded":
            self._abandon(rec_id, actor, now, f"action {action_id} {outcome}" + (f": {note}" if note else ""))
            return self._get(action_id)

        until = a["hold_until"] and datetime.fromisoformat(a["hold_until"])
        if a["held"] is not None and until and until > now:
            # The stretch this action holds is a deliberate test of the hypothesis.
            # A step carried out promptly counts from when it was due, so that
            # its whole window is used; a late one counts from when it happened.
            due = datetime.fromisoformat(a["not_before"])
            since = due if now - due <= 0.1 * (until - due) else now
            self.beliefs.add_intervention(
                {
                    "hypothesis_id": a["hypothesis_id"],
                    "since": since,
                    "until": until,
                    "held": a["held"],
                    "recommendation_id": rec_id,
                    "note": f"action {action_id}",
                }
            )
        if not any(x["status"] in ACTIVE for x in self.meta.list_actions(recommendation_id=rec_id)):
            rec = self.meta.get_recommendation(rec_id)
            if rec["status"] == "approved":
                self.meta.update_recommendation(rec_id, {"status": "done", "outcome": "carried out"})
                self.planner.remedy_done(rec, now)
                self.meta.audit("horae", "plan.done", recommendation_id=rec_id)
            self._retest(a["rival_set_id"], now)
        return self._get(action_id)

    # Undoing

    def cancel(self, rec_id: int, actor: str, now: datetime, reason: str | None) -> dict[str, Any]:
        """Stop an approved plan and put back anything it changed."""
        rec = self.meta.get_recommendation(rec_id)
        if rec is None:
            raise KeyError(rec_id)
        if rec["status"] != "approved":
            raise ActionError(f"a recommendation that is {rec['status']} has no plan to cancel")
        self._abandon(rec_id, actor, now, "cancelled" + (f": {reason}" if reason else ""))
        return self.describe(rec_id)

    def rollback(self, action_id: int, actor: str, now: datetime) -> dict[str, Any]:
        """Ask for a remedy that was carried out to be undone."""
        a = self._get(action_id)
        if a["kind"] != "remedy" or a["status"] != "succeeded":
            raise ActionError("only a remedy that was carried out can be rolled back")
        if any(
            x["rolls_back"] == action_id
            for x in self.meta.list_actions(recommendation_id=a["recommendation_id"])
        ):
            raise ActionError("this action has already been rolled back")
        new_id = self._undo(a, a["previous_state"] or a["undo_state"], "rollback", actor, now, action_id)
        self.meta.audit(
            actor, "action.rollback_requested", recommendation_id=a["recommendation_id"], action_id=new_id
        )
        return self._get(new_id)

    def halt(self, actor: str, now: datetime, reason: str | None) -> int:
        """Stop everything in progress. Devices already changed are put back,
        and nothing new can be approved or carried out until resumed."""
        self.meta.set_value("actions_halted", "1")
        self.meta.audit(actor, "actions.halted", detail={"reason": reason} if reason else None)
        plans = {
            a["recommendation_id"]
            for a in self.meta.list_actions()
            if a["status"] in ACTIVE and a["kind"] in FORWARD
        }
        for rec_id in plans:
            self._abandon(rec_id, actor, now, "halted")
        return len(plans)

    def resume(self, actor: str) -> None:
        self.meta.set_value("actions_halted", "0")
        self.meta.audit(actor, "actions.resumed")

    def tick(self, now: datetime) -> int:
        """Announce actions as they fall due, and give up on any that nobody
        claimed or reported on in time."""
        for a in self.due(now):
            if a["id"] not in self._announced:
                self._announced.add(a["id"])
                self.meta.emit("action.due", action_id=a["id"], recommendation_id=a["recommendation_id"])
        gone = 0
        limit = (now - timedelta(seconds=TTL)).isoformat()
        for a in self.meta.list_actions():
            late = (a["status"] == "approved" and a["not_before"] < limit) or (
                a["status"] == "dispatched" and a["claimed_at"] < limit
            )
            if not late:
                continue
            outcome = "expired" if a["status"] == "approved" else "failed"
            self.meta.update_action(
                a["id"], {"status": outcome, "completed_at": now.isoformat(), "note": "timed out"}
            )
            self.meta.audit(
                "horae", f"action.{outcome}", recommendation_id=a["recommendation_id"], action_id=a["id"]
            )
            self._abandon(a["recommendation_id"], "horae", now, f"action {a['id']} timed out")
            gone += 1
        return gone

    # Internals

    def _get(self, action_id: int) -> dict[str, Any]:
        a = self.meta.get_action(action_id)
        if a is None:
            raise KeyError(action_id)
        return a

    def _undo(self, a: dict[str, Any], to: str, kind: str, actor: str, now: datetime, of: int | None) -> int:
        return self.meta.insert_action(
            {
                "recommendation_id": a["recommendation_id"],
                "rival_set_id": a["rival_set_id"],
                "hypothesis_id": a["hypothesis_id"],
                "lever": a["lever"],
                "kind": kind,
                "entity": a["entity"],
                "operation": operations.undo_of(a["operation"], previous=to),
                "undo_state": None,
                "not_before": now.isoformat(),
                "approved_by": actor,
                "rolls_back": of,
                "created": now.isoformat(),
            }
        )

    def _abandon(self, rec_id: int, actor: str, now: datetime, reason: str) -> None:
        """End a plan early: drop what has not happened, undo what has."""
        actions = self.meta.list_actions(recommendation_id=rec_id)
        for a in actions:
            if a["status"] == "approved" and a["kind"] in FORWARD + ("restore",):
                self.meta.update_action(a["id"], {"status": "cancelled", "completed_at": now.isoformat()})
        # Each device the plan changed is put back, once.
        for entity in dict.fromkeys(a["entity"] for a in actions):
            mine = [a for a in actions if a["entity"] == entity]
            changed = [a for a in mine if a["kind"] in HOLDING and a["status"] in ("succeeded", "dispatched")]
            restoring = any(
                a["kind"] == "restore" and a["status"] in ("dispatched", "succeeded") for a in mine
            )
            if changed and not restoring:
                self._undo(changed[0], changed[0]["undo_state"], "restore", actor, now, None)
        # Stretches that were going to be held are cut short at this moment.
        tested = actions[0]["rival_set_id"] if actions else 0
        for span in self.meta.list_interventions(rival_set_id=tested) if tested else []:
            if span["recommendation_id"] == rec_id and span["until"] > now.isoformat():
                self.meta.shorten_intervention(span["id"], max(now.isoformat(), span["since"]))
        rec = self.meta.get_recommendation(rec_id)
        if rec and rec["status"] == "approved":
            self.meta.update_recommendation(rec_id, {"status": "cancelled", "outcome": reason})
        self.meta.audit(actor, "plan.abandoned", recommendation_id=rec_id, detail={"reason": reason})
        if actions:
            self._retest(actions[0]["rival_set_id"], now)

    def _retest(self, set_id: int, now: datetime) -> None:
        if not set_id:
            return  # a schedule answers no question
        try:
            self.beliefs.evaluate(set_id, now)
        except ValueError:
            pass
