"""API records for rival sets, hypotheses and evidence."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from horae.models import to_utc
from horae.signals import Condition, Effect


class Span(BaseModel):
    since: datetime
    until: datetime

    @model_validator(mode="after")
    def _check(self) -> Span:
        self.since, self.until = to_utc(self.since), to_utc(self.until)
        if self.until <= self.since:
            raise ValueError("until must be after since")
        return self


class HypothesisIn(BaseModel):
    """A claim that the effect behaves differently when a condition holds.

    It cannot be edited once registered: what it predicts is fixed before it is tested.
    """

    title: str = Field(min_length=1)
    condition: Condition
    lag_min_seconds: int = Field(default=0, ge=0, description="Shortest delay from condition to effect.")
    lag_max_seconds: int = Field(default=0, ge=0, description="Longest delay from condition to effect.")
    direction: Literal["increases", "decreases"] | None = Field(
        default=None, description="Which way the condition is claimed to move the effect."
    )
    prior: float = Field(
        default=1.0, gt=0, description="Weight before evidence, relative to the other rivals."
    )
    rationale: str | None = None
    source: Literal["user", "statistical", "llm", "agent"] = Field(
        default="user",
        description=(
            "Who offered it. Hypotheses from an agent share one unit of prior between "
            "them, as the built-in language model's do, whatever prior is sent."
        ),
    )
    discovered_from: Span | None = Field(
        default=None,
        description="The data that suggested this hypothesis. It is left out of every test of the set.",
    )


class RivalSetIn(BaseModel):
    """An effect to explain, and the hypotheses competing to explain it."""

    title: str = Field(min_length=1)
    effect: Effect
    since: datetime | None = Field(default=None, description="Defaults to the detection history window.")
    until: datetime | None = Field(default=None, description="Leave unset to keep testing as data arrives.")
    window_seconds: int = Field(default=3600, ge=60)
    stratify: Literal["time_of_day", "time_of_year", "none"] = Field(
        default="time_of_day",
        description=(
            "Compare windows only within the same part of the day, so a daily rhythm cannot pass for a "
            "cause; windows of whole days are compared within the same month of the year instead. "
            "time_of_day and time_of_year both mean this; none turns it off."
        ),
    )
    anomaly_id: int | None = Field(default=None, description="The anomaly that prompted the question.")
    exclude: list[Span] = Field(default_factory=list)
    hypotheses: list[HypothesisIn] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> RivalSetIn:
        self.since = to_utc(self.since) if self.since else None
        self.until = to_utc(self.until) if self.until else None
        return self


class Hypothesis(BaseModel):
    id: int
    rival_set_id: int
    kind: Literal["cause", "null", "catch_all"]
    title: str
    condition: dict[str, Any] | None = None
    lag_min_seconds: int = 0
    lag_max_seconds: int = 0
    direction: str | None = None
    prior: float
    rationale: str | None = None
    source: str
    discovered_from: dict[str, Any] | None = None
    status: Literal["proposed", "registered", "testing", "supported", "refuted", "stale"]
    posterior: float | None = Field(default=None, description="Probability among the rivals, after evidence.")
    basis: Literal["observational", "interventional"] | None = Field(
        default=None,
        description="observational: associated with the effect. interventional: shown to cause it.",
    )
    registered_at: datetime
    updated: datetime


class RivalSet(BaseModel):
    id: int
    title: str
    effect: dict[str, Any]
    since: datetime
    until: datetime | None = None
    window_seconds: int
    stratify: str
    exclude: list[dict[str, Any]]
    notes: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Remarks from the proposer, including proposals that could not be made testable.",
    )
    anomaly_id: int | None = None
    status: Literal["open", "closed"]
    outcome: Literal["explained", "expected", "coincidence", "unanswerable"] | None = Field(
        default=None,
        description="How the question ended or, while it is open, how it would end. None: not answered yet.",
    )
    outcome_why: str | None = Field(default=None, description="Why that outcome, or why it stays open.")
    outcome_at: datetime | None = None
    created: datetime
    evaluated_at: datetime | None = None
    hypotheses: list[Hypothesis] = Field(default_factory=list, description="Most probable first.")
    evidence: dict[str, Any] | None = Field(default=None, description="The latest test.")


class InterventionIn(BaseModel):
    """A stretch in which a hypothesis's condition was deliberately held on or off."""

    hypothesis_id: int
    since: datetime
    until: datetime
    held: bool = Field(description="True if the condition was held on, false if held off.")
    recommendation_id: int | None = None
    note: str | None = None

    @model_validator(mode="after")
    def _check(self) -> InterventionIn:
        self.since, self.until = to_utc(self.since), to_utc(self.until)
        if self.until <= self.since:
            raise ValueError("until must be after since")
        return self


class Intervention(BaseModel):
    id: int
    rival_set_id: int
    hypothesis_id: int
    since: datetime
    until: datetime
    held: bool
    recommendation_id: int | None = None
    note: str | None = None
    created: datetime


class Recommendation(BaseModel):
    """Something Horae suggests a person do. Horae itself does nothing."""

    id: int
    rival_set_id: int
    hypothesis_id: int | None = None
    kind: Literal["test", "remedy", "investigate", "schedule"]
    title: str
    reason: str
    plan: dict[str, Any] | None = None
    lever: str | None = Field(default=None, description="The declared lever this relies on, as pack/id.")
    effort: int | None = Field(default=None, description="1 (trivial) to 5 (a project).")
    risk: str | None = None
    expected_information_bits: float | None = None
    chance_decisive: float | None = Field(
        default=None, description="Chance the test settles whether the condition is a cause."
    )
    score: float
    effects: list[dict[str, Any]] | None = Field(
        default=None,
        description="What it would do to each objective it touches, in that objective's own units.",
    )
    executable: bool = Field(
        default=False, description="A client can carry this out if a person approves it."
    )
    posterior_at: float | None = Field(
        default=None, description="The hypothesis's probability when this was last recommended."
    )
    status: Literal["open", "accepted", "approved", "rejected", "done", "cancelled", "withdrawn"]
    decider: dict[str, Any] | None = Field(
        default=None,
        description=(
            "What the learned decision model makes of this option, when it is shown: the "
            "probability it is the one to take next. The rules' order stands unless `ranking`."
        ),
    )
    outcome: str | None = None
    created: datetime
    updated: datetime
    decided_at: datetime | None = None


class Approval(BaseModel):
    start: datetime | None = Field(
        default=None, description="When a test should begin. Defaults to the next window."
    )

    @model_validator(mode="after")
    def _check(self) -> Approval:
        self.start = to_utc(self.start) if self.start else None
        return self


class Action(BaseModel):
    """A request for a client to change something. Horae never does it itself."""

    id: int
    recommendation_id: int
    rival_set_id: int
    hypothesis_id: int | None = None
    lever: str
    kind: Literal["test", "remedy", "schedule", "restore", "rollback"]
    entity: str
    operation: dict[str, Any] = Field(description="What to do, e.g. set_state of an entity to a state.")
    held: bool | None = Field(
        default=None, description="Whether this puts the hypothesis's condition on or off."
    )
    undo_state: str | None = Field(default=None, description="The state the entity was in before the plan.")
    not_before: datetime
    hold_until: datetime | None = None
    status: Literal["approved", "dispatched", "succeeded", "failed", "refused", "expired", "cancelled"]
    approved_by: str | None = None
    claimed_by: str | None = None
    claimed_at: datetime | None = None
    completed_at: datetime | None = None
    previous_state: str | None = None
    note: str | None = None
    rolls_back: int | None = None
    created: datetime


class Plan(BaseModel):
    recommendation: Recommendation
    actions: list[Action]


class ActionResult(BaseModel):
    outcome: Literal["succeeded", "failed", "refused"]
    previous_state: str | None = Field(default=None, description="The state the entity was in just before.")
    note: str | None = None


class Decision(BaseModel):
    note: str | None = Field(default=None, description="Why, or what happened.")


class RivalSetPatch(BaseModel):
    status: Literal["open", "closed"]


class SuggestionIn(BaseModel):
    """A person's idea about what moves the effect, in their own words."""

    text: str = Field(min_length=3, max_length=1000)


class HypothesisPatch(BaseModel):
    status: Literal["stale"] = Field(description="Retire a hypothesis. It is left out of later tests.")
