"""Runtime settings, read from HORAE_* environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _int(env: dict[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    return int(raw) if raw not in (None, "") else default


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path("data")
    host: str = "0.0.0.0"
    port: int = 8750
    # Bearer tokens accepted by the API. Empty means every request is refused
    # unless auth_disabled is set.
    tokens: frozenset[str] = field(default_factory=frozenset)
    auth_disabled: bool = False
    # Syslog listener. A port of 0 disables that transport.
    syslog_host: str = "0.0.0.0"
    syslog_udp_port: int = 5514
    syslog_tcp_port: int = 5514
    # The host is small and shared, so the columnar store is capped.
    duckdb_memory_limit: str = "512MB"
    duckdb_threads: int = 2
    # Raw events older than this are deleted. 0 keeps everything.
    retention_days: int = 0

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ) if env is None else env
        tokens = frozenset(
            t.strip() for t in env.get("HORAE_TOKENS", "").split(",") if t.strip()
        )
        return cls(
            data_dir=Path(env.get("HORAE_DATA_DIR", "data")),
            host=env.get("HORAE_HOST", "0.0.0.0"),
            port=_int(env, "HORAE_PORT", 8750),
            tokens=tokens,
            auth_disabled=env.get("HORAE_AUTH_DISABLED", "") in ("1", "true", "yes"),
            syslog_host=env.get("HORAE_SYSLOG_HOST", "0.0.0.0"),
            syslog_udp_port=_int(env, "HORAE_SYSLOG_UDP_PORT", 5514),
            syslog_tcp_port=_int(env, "HORAE_SYSLOG_TCP_PORT", 5514),
            duckdb_memory_limit=env.get("HORAE_DUCKDB_MEMORY_LIMIT", "512MB"),
            duckdb_threads=_int(env, "HORAE_DUCKDB_THREADS", 2),
            retention_days=_int(env, "HORAE_RETENTION_DAYS", 0),
        )
