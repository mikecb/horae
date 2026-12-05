"""Model server, for the machine with the GPU.

It serves TimesFM forecasts, and a learned world model, over a small HTTP API
so the Horae core can stay on a machine without a GPU. It keeps nothing about
any site between requests. Run it with ``horae worker``.
"""

from __future__ import annotations

import asyncio
import os
import secrets
from contextlib import asynccontextmanager
from typing import Protocol

import numpy as np
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

MIN_POINTS = 32  # TimesFM needs at least this much context


class Backend(Protocol):
    name: str
    max_horizon: int

    def forecast(
        self, histories: list[np.ndarray], horizon: int
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Return (median, q10, q90), each [S, horizon]."""
        ...


class TimesFM:
    """TimesFM 3 (PyTorch)."""

    def __init__(
        self,
        repo: str = "google/timesfm-3.0-pytorch",
        max_context: int = 15360,
        max_horizon: int = 256,
        batch: int = 128,
    ):
        import timesfm3
        import torch

        torch.set_float32_matmul_precision("high")
        self.name = repo.rsplit("/", 1)[-1]
        self.max_context = max_context
        self.max_horizon = max_horizon
        self.batch = batch
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        # Series run through the model together, ``batch`` at a time. With
        # one at a time a forecast of every series takes minutes even on a
        # large GPU.
        self._model = timesfm3.TimesFM3Forecaster.from_pretrained(
            repo, device=self.device, per_core_batch_size=batch
        )
        quantiles = [round(q, 2) for q in self._model.config.quantiles]
        self._columns = [quantiles.index(q) for q in (0.5, 0.1, 0.9)]

    def forecast(self, histories, horizon):
        out = self._model.predict_batch(
            contexts=[h[-self.max_context :] for h in histories],
            horizon=horizon,
            return_quantiles=True,
            use_symmetric_averaging=True,  # f(-x) = -f(x), so a dip is treated as a rise is
            make_positive=True,  # a series that has never been negative is not forecast to be
            sort_quantiles=True,
        )
        quantiles = np.stack([o.quantiles for o in out])  # [S, horizon, quantile]
        return tuple(quantiles[:, :, c] for c in self._columns)


class ForecastRequest(BaseModel):
    histories: list[list[float]] = Field(min_length=1, max_length=4096)
    horizon: int = Field(ge=1)
    bucket_seconds: int | None = None


class ForecastResponse(BaseModel):
    model: str
    median: list[list[float]]
    q10: list[list[float]]
    q90: list[list[float]]


class WorldBackend(Protocol):
    name: str

    def fit(
        self, targets: np.ndarray, drivers: np.ndarray, levers: np.ndarray, context: int, horizon: int
    ) -> tuple[dict, dict]:
        """Train on a site's history. Returns the weights and a report."""
        ...

    def predict(
        self, params: dict, recent: np.ndarray, future_drivers: np.ndarray, schedules: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """Return the mean [P, H, T] and its standard deviation [H, T]."""
        ...


Rows = list[list[float | None]]


class WorldFit(BaseModel):
    targets: Rows = Field(min_length=1, max_length=200_000)
    drivers: Rows
    levers: Rows
    context: int = Field(default=16, ge=1, le=256)
    horizon: int = Field(default=48, ge=1, le=192)


class WorldPredict(BaseModel):
    params: dict
    targets: Rows
    drivers: Rows
    levers: Rows
    future_drivers: list[list[float]]
    schedules: list[list[list[float]]] = Field(min_length=1, max_length=4096)


def _array(rows: Rows, n: int) -> np.ndarray:
    """Rows as an array with NaN for unknown, [n, 0] when there are no columns."""
    if not rows or not rows[0]:
        return np.empty((n, 0))
    return np.array([[np.nan if v is None else v for v in row] for row in rows], dtype=float)


def create_worker_app(
    backend: Backend | None = None, token: str | None = None, world: WorldBackend | None = None
) -> FastAPI:
    token = os.environ.get("HORAE_WORKER_TOKEN", "") if token is None else token
    bearer = HTTPBearer(auto_error=False)

    def authorize(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> None:
        if not token:
            return
        presented = credentials.credentials if credentials else ""
        if not secrets.compare_digest(presented.encode(), token.encode()):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing or invalid bearer token")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        name = os.environ.get("HORAE_WORKER_MODEL", "google/timesfm-3.0-pytorch")
        # "none" serves world models only, for a machine that does not hold TimesFM.
        app.state.backend = backend or (
            None
            if name == "none"
            else TimesFM(
                name,
                int(os.environ.get("HORAE_WORKER_MAX_CONTEXT", "15360")),
                batch=int(os.environ.get("HORAE_WORKER_BATCH", "128")),
            )
        )
        app.state.world = world
        app.state.lock = asyncio.Lock()  # one batch on the GPU at a time
        yield

    app = FastAPI(
        title="Horae forecast server",
        lifespan=lifespan,
        openapi_url="/v1/openapi.json",
        docs_url="/v1/docs",
        redoc_url=None,
    )

    @app.get("/v1/health", dependencies=[Depends(authorize)])
    async def health(request: Request) -> dict:
        b = request.app.state.backend
        return {
            "status": "ok",
            "model": b.name if b else None,
            "device": getattr(b, "device", None),
            "batch": getattr(b, "batch", None),
            "world_model": "jepa",
        }

    def world_backend(request: Request) -> WorldBackend:
        if request.app.state.world is None:
            from horae.worker.jepa import Jepa  # needs torch, so only when first asked for

            request.app.state.world = Jepa()
        return request.app.state.world

    @app.post("/v1/world/fit", dependencies=[Depends(authorize)])
    async def world_fit(body: WorldFit, request: Request) -> dict:
        """Train a world model on one site's history and return its weights.
        Nothing is kept here: the caller stores them and sends them back."""
        n = len(body.targets)
        arrays = (_array(body.targets, n), _array(body.drivers, n), _array(body.levers, n))
        w = world_backend(request)
        async with request.app.state.lock:
            try:
                params, report = await asyncio.to_thread(w.fit, *arrays, body.context, body.horizon)
            except ValueError as exc:
                raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        return {"model": w.name, "params": params, "report": report}

    @app.post("/v1/world/predict", dependencies=[Depends(authorize)])
    async def world_predict(body: WorldPredict, request: Request) -> dict:
        n = len(body.targets)
        recent = np.hstack([_array(body.targets, n), _array(body.drivers, n), _array(body.levers, n)])
        future = np.asarray(body.future_drivers, dtype=float).reshape(len(body.schedules[0]), -1)
        schedules = np.asarray(body.schedules, dtype=float)
        w = world_backend(request)
        async with request.app.state.lock:
            try:
                mean, sd = await asyncio.to_thread(w.predict, body.params, recent, future, schedules)
            except ValueError as exc:
                raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        return {"model": w.name, "mean": mean.tolist(), "sd": sd.tolist()}

    @app.post("/v1/forecast", response_model=ForecastResponse, dependencies=[Depends(authorize)])
    async def forecast(body: ForecastRequest, request: Request) -> ForecastResponse:
        b: Backend | None = request.app.state.backend
        if b is None:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "this server holds no forecast model")
        if body.horizon > b.max_horizon:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"horizon is at most {b.max_horizon}")
        histories = [np.asarray(h, dtype=np.float32) for h in body.histories]
        for h in histories:
            if len(h) < MIN_POINTS or not np.isfinite(h).all():
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    f"each history needs at least {MIN_POINTS} finite values",
                )
        async with request.app.state.lock:
            median, q10, q90 = await asyncio.to_thread(b.forecast, histories, body.horizon)
        return ForecastResponse(model=b.name, median=median.tolist(), q10=q10.tolist(), q90=q90.tolist())

    return app
