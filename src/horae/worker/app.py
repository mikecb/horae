"""Forecast server, for the machine with the GPU.

It serves TimesFM over a small HTTP API so the Horae core can stay on a
machine without one. Run it with ``horae worker``.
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
    """TimesFM 2.5 (200M, PyTorch)."""

    def __init__(
        self, repo: str = "google/timesfm-2.5-200m-pytorch", max_context: int = 2048, max_horizon: int = 256
    ):
        import timesfm
        import torch

        torch.set_float32_matmul_precision("high")
        self.name = repo.rsplit("/", 1)[-1]
        self.max_horizon = max_horizon
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self._model = timesfm.TimesFM_2p5_200M_torch.from_pretrained(repo)
        self._model.compile(
            timesfm.ForecastConfig(
                max_context=max_context,
                max_horizon=max_horizon,
                normalize_inputs=True,
                use_continuous_quantile_head=True,
                force_flip_invariance=True,
                infer_is_positive=True,
                fix_quantile_crossing=True,
            )
        )

    def forecast(self, histories, horizon):
        _, quantiles = self._model.forecast(horizon=horizon, inputs=histories)
        # Last axis: 0 is the mean, then the 10th to 90th percentiles.
        quantiles = np.asarray(quantiles)
        return quantiles[:, :, 5], quantiles[:, :, 1], quantiles[:, :, 9]


class ForecastRequest(BaseModel):
    histories: list[list[float]] = Field(min_length=1, max_length=4096)
    horizon: int = Field(ge=1)
    bucket_seconds: int | None = None


class ForecastResponse(BaseModel):
    model: str
    median: list[list[float]]
    q10: list[list[float]]
    q90: list[list[float]]


def create_worker_app(backend: Backend | None = None, token: str | None = None) -> FastAPI:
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
        app.state.backend = backend or TimesFM(
            os.environ.get("HORAE_WORKER_MODEL", "google/timesfm-2.5-200m-pytorch"),
            int(os.environ.get("HORAE_WORKER_MAX_CONTEXT", "2048")),
        )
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
        return {"status": "ok", "model": b.name, "device": getattr(b, "device", None)}

    @app.post("/v1/forecast", response_model=ForecastResponse, dependencies=[Depends(authorize)])
    async def forecast(body: ForecastRequest, request: Request) -> ForecastResponse:
        b: Backend = request.app.state.backend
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
