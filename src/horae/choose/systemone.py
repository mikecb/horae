"""A client for decision models served over the System One API: Cloudflare's
Clef on Workers AI, TypeSafe's Jev, or anything else speaking it.

The request carries a ``state`` (here a JSON object describing where things
stand) and named ``questions``. Horae asks one ``choice`` question, whose
``criteria`` map each option id to a description of it.

The field names here follow published tutorials, which could not be checked
against the providers' own schema pages from where this was written. Reading
the answer is deliberately lenient, and anything it cannot read is an error,
never a guess. Check one real call (``GET /v1/decider`` reports the last error)
before relying on it.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

import httpx

from horae.choose import DecisionError

QUESTION = "next"


class SystemOne:
    def __init__(self, url: str, key: str = "", model: str = "", timeout: float = 30.0):
        if not url:
            raise DecisionError("HORAE_DECIDER_URL is not set")
        self.url = url
        self.model = model
        self.name = model or url.rstrip("/").rsplit("/", 1)[-1]
        self._headers = {"Authorization": f"Bearer {key}"} if key else {}
        self._timeout = timeout

    def request(self, state: dict[str, Any], instructions: str, options: dict[str, str]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "state": state,
            "questions": {QUESTION: {"type": "choice", "instructions": instructions, "criteria": options}},
        }
        if self.model:
            body["model"] = self.model
        return body

    def choose(self, state: dict[str, Any], instructions: str, options: dict[str, str]) -> dict[str, float]:
        try:
            response = httpx.post(
                self.url,
                json=self.request(state, instructions, options),
                headers=self._headers,
                timeout=self._timeout,
            )
        except httpx.HTTPError as e:
            raise DecisionError(f"could not reach the decision model: {e}") from e
        if response.status_code >= 400:
            raise DecisionError(f"the decision model answered {response.status_code}: {response.text[:300]}")
        try:
            return read_answer(response.json(), list(options))
        except ValueError as e:
            raise DecisionError(f"could not read the decision model's answer: {e}") from e


def read_answer(body: Any, options: list[str]) -> dict[str, float]:
    """The probability of each option, from a System One response."""
    if isinstance(body, dict) and "result" in body and isinstance(body["result"], dict):
        body = body["result"]  # the Workers AI envelope
    if not isinstance(body, dict):
        raise ValueError("the answer is not a JSON object")
    answers = body.get("answers", body.get("questions", body))
    answer = answers.get(QUESTION) if isinstance(answers, dict) else None
    if not isinstance(answer, dict):
        raise ValueError(f"no answer to question {QUESTION!r}")
    found = None
    for key in ("probabilities", "distribution", "options", "criteria", "labels"):
        value = answer.get(key)
        if isinstance(value, dict):
            found = {k: _number(v) for k, v in value.items()}
            break
        if isinstance(value, list):
            found = {
                str(x.get("label") or x.get("option") or x.get("id")): _number(x.get("probability"))
                for x in value
                if isinstance(x, dict)
            }
            break
    if found is None:
        raise ValueError("no probabilities in the answer")
    probs = {k: found.get(k) for k in options}
    if any(p is None or p < 0 for p in probs.values()) or set(found) - set(options):
        raise ValueError(f"the answer's options {sorted(found)} are not the ones asked about")
    total = sum(probs.values())
    if total <= 0:
        raise ValueError("the probabilities are all zero")
    return {k: p / total for k, p in probs.items()}


def _number(value: Any) -> float | None:
    if isinstance(value, dict):
        value = value.get("probability", value.get("p"))
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class Limited:
    """Caps calls per hour, and remembers the last error for the health report."""

    def __init__(self, model: Any, max_per_hour: int):
        self.model = model
        self.name = model.name
        self.max_per_hour = max_per_hour
        self.last_error: str | None = None
        self._calls: deque[float] = deque()
        self._lock = threading.Lock()

    def calls_last_hour(self) -> int:
        cutoff = time.monotonic() - 3600
        with self._lock:
            while self._calls and self._calls[0] < cutoff:
                self._calls.popleft()
            return len(self._calls)

    def choose(self, state: dict[str, Any], instructions: str, options: dict[str, str]) -> dict[str, float]:
        if self.calls_last_hour() >= self.max_per_hour:
            raise DecisionError(f"the limit of {self.max_per_hour} decision-model calls an hour was reached")
        with self._lock:
            self._calls.append(time.monotonic())
        try:
            found = self.model.choose(state, instructions, options)
        except DecisionError as e:
            self.last_error = str(e)
            raise
        self.last_error = None
        return found
