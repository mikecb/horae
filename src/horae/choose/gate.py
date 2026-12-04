"""When a decision model has earned a say: compared with the rules, on the
choices people actually made.

Every labelled decision gives a pair: did the rules' top choice match what the
person chose, and did the model's? Only decisions where the two disagree carry
information about which is better. If they were equally good, each of those
would go the model's way with probability one half, so the exact one-sided
binomial test on them gives a p-value that is never too small. The model is
admitted only with enough labelled decisions, enough disagreements, and that
test passed.
"""

from __future__ import annotations

from math import comb
from typing import Any

MIN_LABELLED = 30
MIN_DISAGREEMENTS = 8
ALPHA = 0.05


def one_sided_p(wins: int, n: int) -> float:
    """P(at least ``wins`` of ``n`` fair coin flips land heads)."""
    return sum(comb(n, k) for k in range(wins, n + 1)) / 2**n if n else 1.0


def assess(pairs: list[tuple[bool, bool]], briers: list[float] | None = None) -> dict[str, Any]:
    """``pairs`` holds (rules matched the person, model matched the person)."""
    n = len(pairs)
    model_only = sum(1 for r, m in pairs if m and not r)
    rules_only = sum(1 for r, m in pairs if r and not m)
    disagreements = model_only + rules_only
    p = one_sided_p(model_only, disagreements)
    ready = n >= MIN_LABELLED and disagreements >= MIN_DISAGREEMENTS and p < ALPHA
    if n < MIN_LABELLED:
        why = f"{n} of the {MIN_LABELLED} choices by a person it needs"
    elif disagreements < MIN_DISAGREEMENTS:
        why = f"only {disagreements} choices where it and the rules differed; {MIN_DISAGREEMENTS} are needed"
    elif not ready:
        why = f"not clearly better than the rules where they differed (p = {p:.3f})"
    else:
        why = f"chose as the person did more often than the rules ({model_only} to {rules_only}, p = {p:.3f})"
    return {
        "labelled": n,
        "rules_agree": sum(r for r, _ in pairs) / n if n else None,
        "model_agree": sum(m for _, m in pairs) / n if n else None,
        "model_only": model_only,
        "rules_only": rules_only,
        "p_value": round(p, 4),
        "brier": round(sum(briers) / len(briers), 4) if briers else None,
        "ready": ready,
        "why": why,
    }
