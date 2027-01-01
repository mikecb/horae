"""LLM providers: text in, schema-shaped JSON out.

The model is given no tools. It proposes; everything it says is validated and
tested by Horae before it counts for anything.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import threading
import time
from collections import deque
from typing import Any, Protocol

import httpx

log = logging.getLogger(__name__)


class LLMError(RuntimeError):
    """The provider could not produce a usable answer."""


class LLMLimit(LLMError):
    """The hour's calls are used up: no call was made."""


class LLMProvider(Protocol):
    name: str

    def complete(self, system: str, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        """Return an object matching ``schema``. Raises LLMError on any failure."""
        ...


USAGE = (
    "requests",
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def count(value: Any) -> int | None:
    """A count a provider reported, or None when it reported none."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def used(requests: int | None, reported: Any) -> dict[str, int | None]:
    """The five counts of a call (AGENTS-CONVENTION 2), from what a provider
    reported under Anthropic's names. One it did not report is None."""
    get = reported.get if isinstance(reported, dict) else lambda k: getattr(reported, k, None)
    return {"requests": count(requests)} | {k: count(get(k)) for k in USAGE[1:]}


def ask(
    provider: Any, system: str, prompt: str, schema: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """A provider's answer and what it reported of the call: `model`, `usage`
    and `cost_usd`, each left out when it said nothing. A provider that only
    has `complete` reports nothing."""
    if hasattr(provider, "ask"):
        return provider.ask(system, prompt, schema)
    return provider.complete(system, prompt, schema), {}


class ClaudeCode:
    """Claude through the Claude Code CLI, on the machine's subscription login.

    Runs headless with every tool and customization switched off, so it acts
    as a plain model call. Horae never sees the subscription credentials.
    """

    name = "claude-code"

    def __init__(self, model: str = "", binary: str = "claude", timeout: float = 300.0):
        self.model = model
        self.binary = binary
        self.timeout = timeout

    def complete(self, system: str, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        return self.ask(system, prompt, schema)[0]

    def ask(self, system: str, prompt: str, schema: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        command = [
            self.binary,
            "--print",
            "Follow the system prompt, using the material on standard input.",
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(schema),
            "--system-prompt",
            system,
            "--tools",
            "",
            "--disallowedTools",
            "mcp__*",
            "--safe-mode",  # no project files, skills, hooks or MCP servers
            "--no-session-persistence",
        ]
        if self.model:
            command += ["--model", self.model]
        # With an API key in the environment the CLI would bill that key
        # instead of using the subscription.
        env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        try:
            with tempfile.TemporaryDirectory(prefix="horae-llm-") as empty:
                done = subprocess.run(
                    command,
                    input=prompt,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout,
                    cwd=empty,
                    env=env,
                )
        except FileNotFoundError as exc:
            raise LLMError(f"the {self.binary!r} command is not installed") from exc
        except subprocess.TimeoutExpired as exc:
            raise LLMError(f"Claude Code did not answer within {self.timeout:.0f}s") from exc
        try:
            result = json.loads(done.stdout)
        except json.JSONDecodeError as exc:
            detail = (done.stderr or done.stdout).strip()[:300]
            raise LLMError(f"Claude Code exited {done.returncode}: {detail}") from exc
        if isinstance(result, list):  # some versions print every message; the result is last
            result = next((m for m in reversed(result) if m.get("type") == "result"), {})
        if result.get("is_error") or "structured_output" not in result:
            detail = str(result.get("result") or result.get("subtype") or "no structured output")[:300]
            raise LLMError(f"Claude Code failed: {detail}")
        told: dict[str, Any] = {}
        if isinstance(result.get("usage"), dict):
            told["usage"] = used(result.get("num_turns"), result["usage"])
        models = result.get("modelUsage")
        if isinstance(models, dict) and len(models) == 1:
            told["model"] = next(iter(models))
        cost = result.get("total_cost_usd")
        if isinstance(cost, int | float) and not isinstance(cost, bool):
            told["cost_usd"] = float(cost)
        return result["structured_output"], told


class AnthropicAPI:
    """Claude through the Anthropic API, billed to an API key."""

    name = "anthropic"

    def __init__(self, model: str = "", timeout: float = 300.0):
        try:
            import anthropic
        except ImportError as exc:
            raise LLMError("install the 'anthropic' extra to use the Anthropic API backend") from exc
        self._anthropic = anthropic
        self.model = model or "claude-opus-5-5"
        self._client = anthropic.Anthropic(timeout=timeout)  # credentials come from the environment

    def complete(self, system: str, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        return self.ask(system, prompt, schema)[0]

    def ask(self, system: str, prompt: str, schema: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        anthropic = self._anthropic
        try:
            response = self._client.beta.messages.create(
                model=self.model,
                max_tokens=16000,
                system=system,
                messages=[{"role": "user", "content": prompt}],
                thinking={"type": "adaptive"},
                output_config={"effort": "medium", "format": {"type": "json_schema", "schema": schema}},
                # If a safety classifier declines the request, let the API
                # retry it on its default fallback model.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except anthropic.RateLimitError as exc:
            raise LLMError("the Anthropic API rate limit was reached") from exc
        except anthropic.APIStatusError as exc:
            raise LLMError(f"the Anthropic API returned {exc.status_code}: {exc.message}") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMError("the Anthropic API could not be reached") from exc
        if response.stop_reason == "refusal":
            raise LLMError("the model declined the request")
        if response.stop_reason == "max_tokens":
            raise LLMError("the answer was cut off at the token limit")
        text = next((b.text for b in response.content if b.type == "text"), None)
        if text is None:
            raise LLMError("the model returned no text")
        try:
            answer = json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMError("the model returned text that is not JSON") from exc
        told: dict[str, Any] = {"usage": used(1, getattr(response, "usage", None))}
        if isinstance(getattr(response, "model", None), str):
            told["model"] = response.model  # the fallback model, when the API used it
        return answer, told


class Ollama:
    """A local model served by Ollama."""

    name = "ollama"

    def __init__(self, model: str, url: str = "http://127.0.0.1:11434", timeout: float = 600.0):
        if not model:
            raise LLMError("set HORAE_LLM_MODEL to the Ollama model to use")
        self.model = model
        self.url = url.rstrip("/")
        self._client = httpx.Client(timeout=timeout)

    def complete(self, system: str, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        return self.ask(system, prompt, schema)[0]

    def ask(self, system: str, prompt: str, schema: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            response = self._client.post(
                f"{self.url}/api/chat",
                json={
                    "model": self.model,
                    "stream": False,
                    "format": schema,
                    "options": {"temperature": 0},
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": prompt},
                    ],
                },
            )
            response.raise_for_status()
            body = response.json()
            answer = json.loads(body["message"]["content"])
            usage = {"input_tokens": body.get("prompt_eval_count"), "output_tokens": body.get("eval_count")}
            return answer, {"usage": used(1, usage)}
        except httpx.HTTPStatusError as exc:
            raise LLMError(f"Ollama returned {exc.response.status_code}: {exc.response.text[:200]}") from exc
        except httpx.HTTPError as exc:
            raise LLMError(f"Ollama could not be reached: {type(exc).__name__}") from exc
        except (KeyError, json.JSONDecodeError) as exc:
            raise LLMError("Ollama returned an answer that is not the requested JSON") from exc


class Limited:
    """Caps calls per hour and keeps a little state for the health report."""

    def __init__(self, provider: LLMProvider, max_per_hour: int):
        self.provider = provider
        self.name = provider.name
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

    def complete(self, system: str, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        return self.ask(system, prompt, schema)[0]

    def ask(self, system: str, prompt: str, schema: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """The answer, and what the provider reported of the call."""
        if self.calls_last_hour() >= self.max_per_hour:
            raise LLMLimit(f"the limit of {self.max_per_hour} LLM calls an hour was reached")
        with self._lock:
            self._calls.append(time.monotonic())
        try:
            result = ask(self.provider, system, prompt, schema)
            self.last_error = None
            return result
        except LLMError as exc:
            self.last_error = str(exc)
            raise

    def status(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "model": getattr(self.provider, "model", "") or None,
            "calls_last_hour": self.calls_last_hour(),
            "max_per_hour": self.max_per_hour,
            "last_error": self.last_error,
        }


def build(backend: str, model: str, ollama_url: str, max_per_hour: int) -> Limited | None:
    """Make the configured provider, or None when no LLM is configured."""
    if not backend:
        return None
    if backend == "claude-code":
        provider: LLMProvider = ClaudeCode(model)
    elif backend == "anthropic":
        provider = AnthropicAPI(model)
    elif backend == "ollama":
        provider = Ollama(model, ollama_url)
    else:
        raise LLMError(f"unknown LLM backend {backend!r}: use claude-code, anthropic or ollama")
    return Limited(provider, max_per_hour)
