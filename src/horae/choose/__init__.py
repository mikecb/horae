"""Decision models: a learned model that chooses among options.

Horae's choices are made by explicit rules (``decide.py``, ``objectives.py``,
``world/plan.py``). A decision model is asked the same question beside them:
given where things stand, which of the options the rules already allow should
a person take next? It returns a probability for each option.

It is held to the same limits as every other learned model in Horae:

- It only chooses among options the rules have already found eligible. It
  never adds an option, never makes anything executable, never approves.
- It never sets the probability of a hypothesis. Its probabilities are over
  choices, not over causes.
- Until its record shows it agrees with the person's own choices clearly more
  often than the rules do, it is only watched (``shadow``) or shown
  (``advise``). Even then (``rank``) it only reorders options of the same
  urgency: a limit in trouble still comes first.
"""

from __future__ import annotations

from typing import Any, Protocol

WAIT = "wait"  # the option of doing nothing yet


class DecisionError(Exception):
    """The decision model could not be asked, or gave no usable answer."""


class DecisionModel(Protocol):
    name: str

    def choose(self, state: dict[str, Any], instructions: str, options: dict[str, str]) -> dict[str, float]:
        """A probability for each option id, summing to one."""
        ...
