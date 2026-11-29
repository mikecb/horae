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
    source: Literal["user", "statistical", "llm"] = "user"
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
    stratify: Literal["time_of_day", "none"] = Field(
        default="time_of_day",
        description=(
            "Compare windows only within the same part of the day, so a daily rhythm cannot pass for a cause."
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
    kind: Literal["test", "remedy", "investigate"]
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
    posterior_at: float | None = Field(
        default=None, description="The hypothesis's probability when this was last recommended."
    )
    status: Literal["open", "accepted", "rejected", "done", "withdrawn"]
    outcome: str | None = None
    created: datetime
    updated: datetime
    decided_at: datetime | None = None


class Decision(BaseModel):
    note: str | None = Field(default=None, description="Why, or what happened.")


class RivalSetPatch(BaseModel):
    status: Literal["open", "closed"]


class HypothesisPatch(BaseModel):
    status: Literal["stale"] = Field(description="Retire a hypothesis. It is left out of later tests.")
