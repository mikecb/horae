"""A learned world model served from the GPU machine.

The server keeps nothing. Fitting returns the learned weights, which are
stored in the site's own store and sent back with every request to predict,
so nothing learned from one site can reach another through it.
"""

from __future__ import annotations

import threading
from typing import Any

import httpx
import numpy as np

from horae.world import Data, NotFitted

_clients: dict[str, httpx.Client] = {}
_clients_lock = threading.Lock()


def _client(url: str) -> httpx.Client:
    """A client kept for this server, so its connection is reused."""
    with _clients_lock:
        if url not in _clients:
            _clients[url] = httpx.Client()
        return _clients[url]


def _plain(a: np.ndarray) -> list:
    """An array as JSON, with None where a value is unknown."""
    return np.where(np.isfinite(a), a, None).tolist() if a.size else a.tolist()


class RemoteWorld:
    name = "jepa"

    def __init__(
        self,
        url: str,
        token: str = "",
        params: dict[str, Any] | None = None,
        horizon: int = 48,
        timeout: float = 900,
    ):
        self.url = url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._timeout = timeout
        self.params = params
        self.horizon = horizon
        self.context = int(params["context"]) if params else 16

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        # One connection kept per server: planning sends dozens of requests in a row.
        response = _client(self.url).post(
            self.url + path, json=body, headers=self._headers, timeout=self._timeout
        )
        if response.status_code == 409:
            raise NotFitted(response.json().get("detail", "not enough history"))
        response.raise_for_status()
        return response.json()

    def fit(self, data: Data) -> dict[str, Any]:
        body = {
            "targets": _plain(data.targets),
            "drivers": _plain(data.drivers),
            "levers": _plain(data.levers),
            "context": self.context,
            "horizon": self.horizon,
        }
        found = self._post("/v1/world/fit", body)
        self.params = found["params"]
        self.context = int(self.params["context"])
        return found["report"]

    def predict(
        self, recent: Data, drivers: np.ndarray, schedules: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        if self.params is None:
            raise NotFitted("the model has not been fitted")
        tail = recent.rows(max(recent.n - self.context, 0), recent.n)
        body = {
            "params": self.params,
            "targets": _plain(tail.targets),
            "drivers": _plain(tail.drivers),
            "levers": _plain(tail.levers),
            "future_drivers": drivers.tolist(),
            "schedules": schedules.tolist(),
        }
        found = self._post("/v1/world/predict", body)
        return np.asarray(found["mean"], dtype=float), np.asarray(found["sd"], dtype=float)

    def dump(self) -> dict[str, Any]:
        return self.params or {}

    def health(self) -> dict[str, Any]:
        response = _client(self.url).get(self.url + "/v1/health", headers=self._headers, timeout=5.0)
        response.raise_for_status()
        return response.json()
