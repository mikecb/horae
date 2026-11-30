"""A small joint-embedding predictive model of a site, for the GPU machine.

It is the experiment set against the fitted baseline. An encoder turns the
last few steps of history into a latent state. A predictor moves that state
forward one step at a time, given the drivers and lever settings of each
step. It is trained to land where a slowly-following copy of the encoder
puts the real future, so what is learned is the dynamics of the latent
state, not the readings themselves. A linear read-out turns a latent state
back into the targets.

Nothing is kept here between requests: fitting returns the weights, and
predicting takes them.
"""

from __future__ import annotations

import base64
import io
from typing import Any

import numpy as np

LATENT, HIDDEN = 32, 128
ROLLOUT = 8  # steps the predictor is unrolled in training
MIN_WINDOWS = 200


class TooLittle(ValueError):
    """There is not enough clean history to train on."""


def _nets(torch, features: int, actions: int, targets: int, context: int):
    nn = torch.nn
    encoder = nn.Sequential(
        nn.Flatten(), nn.Linear(context * features, HIDDEN), nn.GELU(), nn.Linear(HIDDEN, LATENT)
    )
    predictor = nn.Sequential(
        nn.Linear(LATENT + actions, HIDDEN),
        nn.GELU(),
        nn.Linear(HIDDEN, HIDDEN),
        nn.GELU(),
        nn.Linear(HIDDEN, LATENT),
    )
    readout = nn.Sequential(nn.Linear(LATENT, HIDDEN), nn.GELU(), nn.Linear(HIDDEN, targets))
    return encoder, predictor, readout


def _pack(arrays: dict[str, np.ndarray]) -> str:
    buffer = io.BytesIO()
    np.savez_compressed(buffer, **{k: np.asarray(v, dtype=np.float32) for k, v in arrays.items()})
    return base64.b64encode(buffer.getvalue()).decode()


def _unpack(text: str) -> dict[str, np.ndarray]:
    # Plain arrays only: weights come back from another machine and are never unpickled.
    with np.load(io.BytesIO(base64.b64decode(text)), allow_pickle=False) as found:
        return {k: found[k] for k in found.files}


class Jepa:
    name = "jepa"

    def __init__(self, epochs: int = 150, seed: int = 0):
        import torch

        self.torch = torch
        self.epochs = epochs
        self.seed = seed
        self.device = "cuda" if torch.cuda.is_available() else "cpu"

    def fit(
        self, targets: np.ndarray, drivers: np.ndarray, levers: np.ndarray, context: int, horizon: int
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        torch = self.torch
        torch.manual_seed(self.seed)
        both = np.hstack([targets, drivers, levers]).astype(np.float32)
        ok = np.isfinite(both).all(axis=1)
        mean = np.nanmean(np.where(ok[:, None], both, np.nan), axis=0)
        scale = np.maximum(np.nanstd(np.where(ok[:, None], both, np.nan), axis=0), 1e-6)
        z = (both - mean) / scale
        t = targets.shape[1]
        # Starting points whose whole window, and the steps unrolled after it, are known.
        run = np.zeros(len(ok) + 1, dtype=int)
        for i in range(len(ok)):
            run[i + 1] = run[i] + 1 if ok[i] else 0
        ends = np.array(
            [k for k in range(context - 1, len(ok) - ROLLOUT) if run[k + ROLLOUT + 1] >= context + ROLLOUT]
        )
        if len(ends) < MIN_WINDOWS:
            raise TooLittle(f"only {len(ends)} usable stretches of history; {MIN_WINDOWS} are needed")
        cut = int(len(ends) * 0.85)
        train, held = ends[:cut], ends[cut:]

        x = torch.tensor(z, device=self.device)
        features, actions = z.shape[1], z.shape[1] - t
        encoder, predictor, readout = (n.to(self.device) for n in _nets(torch, features, actions, t, context))
        follower = _nets(torch, features, actions, t, context)[0].to(self.device)
        follower.load_state_dict(encoder.state_dict())
        for p in follower.parameters():
            p.requires_grad_(False)
        params = [*encoder.parameters(), *predictor.parameters(), *readout.parameters()]
        optimizer = torch.optim.AdamW(params, lr=2e-3, weight_decay=1e-4)
        steps = self.epochs * max(1, len(train) // 256)
        schedule = torch.optim.lr_scheduler.OneCycleLR(optimizer, max_lr=2e-3, total_steps=steps)
        offsets = torch.arange(-context + 1, 1, device=self.device)

        def windows(at):  # [B] -> [B, context, F]
            return x[at[:, None] + offsets]

        generator = torch.Generator(device="cpu").manual_seed(self.seed)
        train_at = torch.tensor(train, device=self.device)
        for step in range(steps):
            pick = train_at[torch.randint(len(train_at), (256,), generator=generator).to(self.device)]
            state = encoder(windows(pick))
            # The read-out learns from the latent state without shaping it.
            loss = torch.nn.functional.mse_loss(readout(state.detach()), x[pick, :t])
            # Keep the latent state from collapsing to a point.
            spread = torch.sqrt(state.var(dim=0) + 1e-4)
            loss = loss + torch.relu(1.0 - spread).mean()
            for j in range(1, ROLLOUT + 1):
                state = state + predictor(torch.cat([state, x[pick + j, t:]], dim=1))
                with torch.no_grad():
                    goal = follower(windows(pick + j))
                loss = loss + torch.nn.functional.mse_loss(state, goal) / ROLLOUT
                # Reading the targets off a predicted state also teaches the predictor:
                # without it the latent state keeps too little of what a lever does at once.
                loss = loss + torch.nn.functional.mse_loss(readout(state), x[pick + j, :t]) / ROLLOUT
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()
            schedule.step()
            rate = 0.99 if step < steps // 2 else 0.999
            with torch.no_grad():
                for slow, fast in zip(follower.parameters(), encoder.parameters()):
                    slow.mul_(rate).add_(fast, alpha=1 - rate)

        weights = {}
        for name, net in (("encoder", encoder), ("predictor", predictor), ("readout", readout)):
            for key, value in net.state_dict().items():
                weights[f"{name}.{key}"] = value.detach().cpu().numpy()
        packed = {
            "context": context,
            "targets": t,
            "drivers": drivers.shape[1],
            "levers": levers.shape[1],
            "mean": mean.tolist(),
            "scale": scale.tolist(),
            "weights": _pack(weights),
        }
        # How far off it is at each step ahead, on stretches it was not trained on.
        errors = []
        for k in held:
            if k + horizon >= len(ok) or not ok[k + 1 : k + horizon + 1].all():
                continue
            future = both[k + 1 : k + horizon + 1]
            got = self._roll(
                packed,
                both[k - context + 1 : k + 1],
                future[:, t : t + drivers.shape[1]],
                future[None, :, t + drivers.shape[1] :],
            )
            errors.append(got[0] - future[:, :t])
        if errors:
            sd = np.sqrt((np.array(errors) ** 2).mean(axis=0))
            sd = np.maximum.accumulate(sd, axis=0)  # no surer further out than nearer
        else:
            sd = np.tile(scale[:t], (horizon, 1))
        packed["sd"] = sd.tolist()
        report = {
            "windows_used": int(len(train)),
            "held_back": int(len(errors)),
            "final_loss": float(loss.detach()),
        }
        return packed, report

    def predict(
        self, params: dict[str, Any], recent: np.ndarray, future_drivers: np.ndarray, schedules: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        mean = self._roll(params, recent, future_drivers, schedules)
        sd = np.asarray(params["sd"], dtype=float)
        horizon = mean.shape[1]
        if horizon > len(sd):  # further than it was checked: at least as unsure as the furthest checked
            grow = np.sqrt(np.arange(len(sd) + 1, horizon + 1) / len(sd))[:, None]
            sd = np.vstack([sd, sd[-1] * grow])
        return mean, sd[:horizon]

    def _roll(
        self, params: dict[str, Any], recent: np.ndarray, future_drivers: np.ndarray, schedules: np.ndarray
    ) -> np.ndarray:
        """Targets over the horizon for each schedule. ``recent`` is [context, F]."""
        torch = self.torch
        context, t = params["context"], params["targets"]
        mean, scale = (
            np.asarray(params["mean"], dtype=np.float32),
            np.asarray(params["scale"], dtype=np.float32),
        )
        features = len(mean)
        encoder, predictor, readout = _nets(torch, features, features - t, t, context)
        weights = _unpack(params["weights"])
        for name, net in (("encoder", encoder), ("predictor", predictor), ("readout", readout)):
            state = {
                k.split(".", 1)[1]: torch.tensor(v) for k, v in weights.items() if k.startswith(name + ".")
            }
            net.load_state_dict(state)
            net.to(self.device).eval()
        if len(recent) < context or not np.isfinite(recent[-context:]).all():
            raise TooLittle(f"the last {context} steps must all be known to predict from them")
        window = torch.tensor((recent[-context:].astype(np.float32) - mean) / scale, device=self.device)
        p, horizon, _ = schedules.shape
        d = future_drivers.shape[1]
        drivers = (future_drivers.astype(np.float32) - mean[t : t + d]) / scale[t : t + d]
        levers = (schedules.astype(np.float32) - mean[t + d :]) / scale[t + d :]
        acts = torch.tensor(
            np.concatenate([np.broadcast_to(drivers, (p, horizon, d)), levers], axis=2), device=self.device
        )
        out = np.empty((p, horizon, t), dtype=np.float32)
        with torch.no_grad():
            state = encoder(window[None]).expand(p, -1)
            for h in range(horizon):
                state = state + predictor(torch.cat([state, acts[:, h]], dim=1))
                out[:, h] = readout(state).cpu().numpy()
        return out * scale[:t] + mean[:t]
