"""Conjugate likelihoods: the closed-form evidence a group of observations
gives a model, and draws from what the model then believes."""

from __future__ import annotations

from math import lgamma, log, pi

import numpy as np


def _betaln(a: float, b: float) -> float:
    return lgamma(a) + lgamma(b) - lgamma(a + b)


class Bernoulli:
    """Did it happen in this window? A rate with a Beta prior."""

    name = "bernoulli"
    unit = "share of windows"

    def __init__(self, y: np.ndarray):
        # Centre the prior on the overall rate, with the weight of two windows.
        rate = (y.sum() + 0.5) / (len(y) + 1)
        self.a, self.b = 2 * rate, 2 * (1 - rate)

    def logml(self, y: np.ndarray) -> float:
        k, n = float(y.sum()), len(y)
        return _betaln(self.a + k, self.b + n - k) - _betaln(self.a, self.b)

    def sample(self, y: np.ndarray, rng: np.random.Generator, size: int) -> np.ndarray:
        k, n = float(y.sum()), len(y)
        return rng.beta(self.a + k, self.b + n - k, size)

    def predict(self, y: np.ndarray, rng: np.random.Generator, size: int) -> np.ndarray:
        """Draw ``size`` future windows from what ``y`` leads the model to expect."""
        return (rng.random(size) < self.sample(y, rng, 1)[0]).astype(float)

    def level(self, y: np.ndarray) -> float | None:
        return float(y.mean()) if len(y) else None


class Poisson:
    """How many per window? A rate with a Gamma prior."""

    name = "poisson"
    unit = "events per window"

    def __init__(self, y: np.ndarray):
        # Prior mean at the overall rate, with the weight of one window.
        self.a = 1.0
        self.b = 1.0 / max(float(y.mean()) if len(y) else 1.0, 1e-3)

    def logml(self, y: np.ndarray) -> float:
        # The factorial terms are the same under every model, so they are left out.
        s, n = float(y.sum()), len(y)
        return (
            self.a * log(self.b) - lgamma(self.a) + lgamma(self.a + s) - (self.a + s) * log(self.b + n)
        )

    def sample(self, y: np.ndarray, rng: np.random.Generator, size: int) -> np.ndarray:
        return rng.gamma(self.a + float(y.sum()), 1.0 / (self.b + len(y)), size)

    def predict(self, y: np.ndarray, rng: np.random.Generator, size: int) -> np.ndarray:
        return rng.poisson(self.sample(y, rng, 1)[0], size).astype(float)

    def level(self, y: np.ndarray) -> float | None:
        return float(y.mean()) if len(y) else None


class Normal:
    """What level? A mean and variance with a Normal-inverse-gamma prior."""

    name = "normal"
    unit = "mean"

    def __init__(self, y: np.ndarray):
        # Prior centred on the overall mean, with the weight of one window.
        self.mu = float(y.mean()) if len(y) else 0.0
        self.kappa = 1.0
        self.alpha = 1.0
        self.beta = max(float(y.var()) if len(y) else 1.0, 1e-12)

    def _posterior(self, y: np.ndarray) -> tuple[float, float, float, float]:
        n = len(y)
        if n == 0:
            return self.mu, self.kappa, self.alpha, self.beta
        mean = float(y.mean())
        kappa = self.kappa + n
        beta = (
            self.beta
            + 0.5 * float(((y - mean) ** 2).sum())
            + self.kappa * n * (mean - self.mu) ** 2 / (2 * kappa)
        )
        return (self.kappa * self.mu + n * mean) / kappa, kappa, self.alpha + n / 2, beta

    def logml(self, y: np.ndarray) -> float:
        n = len(y)
        if n == 0:
            return 0.0
        _, kappa, alpha, beta = self._posterior(y)
        return (
            lgamma(alpha) - lgamma(self.alpha)
            + self.alpha * log(self.beta) - alpha * log(beta)
            + 0.5 * (log(self.kappa) - log(kappa))
            - n / 2 * log(2 * pi)
        )

    def sample(self, y: np.ndarray, rng: np.random.Generator, size: int) -> np.ndarray:
        mu, kappa, alpha, beta = self._posterior(y)
        return mu + np.sqrt(beta / (alpha * kappa)) * rng.standard_t(2 * alpha, size)

    def predict(self, y: np.ndarray, rng: np.random.Generator, size: int) -> np.ndarray:
        mu, kappa, alpha, beta = self._posterior(y)
        variance = 1.0 / rng.gamma(alpha, 1.0 / beta)
        mean = rng.normal(mu, np.sqrt(variance / kappa))
        return rng.normal(mean, np.sqrt(variance), size)

    def level(self, y: np.ndarray) -> float | None:
        return float(y.mean()) if len(y) else None


FAMILIES = {"bool": Bernoulli, "count": Poisson, "value": Normal}
