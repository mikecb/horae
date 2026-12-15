"""Runtime settings, read from HORAE_* environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _float(env: dict[str, str], name: str, low: float, high: float) -> float | None:
    raw = env.get(name)
    if raw in (None, ""):
        return None
    value = float(raw)
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low:g} and {high:g}")
    return value


def _zone(name: str) -> str:
    from horae.series import zone

    zone(name.strip())  # refuse an unknown zone at start, not at first use
    return name.strip()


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
    # Raw events older than this are deleted, once rolled up into the hourly and
    # daily summaries. 0 keeps everything.
    retention_days: int = 0
    # How long the summaries are kept, in days. 0 keeps them forever.
    keep_hourly_days: int = 1825
    keep_daily_days: int = 0
    # Series are events aggregated into buckets of this many seconds.
    bucket_seconds: int = 300
    # Anomaly detection.
    detect_enabled: bool = True
    detect_threshold: float = 4.0  # deviation, in forecast standard deviations
    detect_min_buckets: int = 3  # consecutive buckets beyond the threshold
    history_days: int = 28  # history a forecast is made from
    forecast_horizon: int = 12  # buckets forecast from each origin
    # Forecast server (TimesFM on the GPU machine). Empty uses the baseline only.
    forecast_url: str = ""
    forecast_token: str = ""
    forecast_context: int = 2048  # buckets of history sent to the forecast server
    forecast_batch: int = 128  # series sent to the forecast server in one request
    # World-model server (the JEPA experiment on the GPU machine). Empty uses the
    # fitted baseline only.
    world_url: str = ""
    world_token: str = ""
    # Proposing hypotheses when an anomaly opens.
    propose_auto: bool = True
    propose_lookback: int = 7200  # seconds before an anomaly searched for candidate causes
    # LLM used to propose hypotheses: "", "claude-code", "anthropic" or "ollama".
    llm_backend: str = ""
    llm_model: str = ""
    llm_max_per_hour: int = 6
    ollama_url: str = "http://127.0.0.1:11434"
    # Learned decision model, asked beside the rules: "off", "shadow" (asked and
    # logged), "advise" (shown beside the rules' choice) or "rank" (orders options
    # of the same urgency, once its record has earned it).
    # The largest request body accepted, in bytes.
    max_body_bytes: int = 32 * 1024 * 1024
    decider: str = "off"
    decider_url: str = ""  # a System One endpoint: Clef on Workers AI, Jev, or one of your own
    decider_key: str = ""
    decider_model: str = ""
    decider_max_per_hour: int = 30
    # Where the site is, in degrees (north and east positive), for conditions on
    # day length and the sun. Unset, those conditions are refused.
    latitude: float | None = None
    longitude: float | None = None
    # The site's time zone, an IANA name. Empty uses the host's. Days, weeks, months
    # and hours of the day are all reckoned in it.
    timezone: str = ""
    # Directory of extra domain packs (JSON). Empty uses the built-in ones only.
    packs_dir: str = ""
    # Placing (design 4.10): off, shadow (place and report) or on (also hold back
    # automatic investigation of anomalies on series not placed as an envelope).
    placing: str = "shadow"
    place_llm_batch: int = 60  # unplaced series the LLM is asked about in one call; 0 never asks
    # Settling (design 4.10, step 3): how a question ends. "off", "shadow" (say how
    # each would end, and end none) or "on" (also close those with an outcome).
    settling: str = "shadow"
    settle_quiet_days: int = 7  # with nothing new for this long, a question can end unanswered
    # Whether Horae may ask a client to act: "off", or "approve" (each plan needs a
    # person's approval first).
    actions: str = "off"
    # A JSON file naming further sites and tokens with limited roles. Empty means one
    # site, and the tokens above with every role.
    access_file: str = ""
    # An OpenID Connect provider whose service clients may read the feeds, the
    # audience its tokens for Horae carry (empty: a client's own token only), and
    # the default site's readers, as `client=feed,feed;client=feed`.
    oidc_issuer: str = ""
    oidc_audience: str = ""
    feed_readers: str = ""
    # People who sign in with the identity provider, for the default site, as
    # `name=subject;name=subject` (each gets read, propose and approve); the
    # clients a person's token may be made out to besides `oidc_audience`; the
    # names of tokens in `tokens` that front people (a fronting client approves
    # only by naming the person who clicked); and whether approving needs a
    # person at all, so that a bare token can no longer approve (docs/access.md).
    people: str = ""
    oidc_person_clients: str = ""
    fronting: str = ""
    approve_needs_person: bool = False
    # The Nomos system this site is, named on every anomaly in the feeds as
    # `site_system`. It is never given as an anomaly's own `system`: that comes
    # from the entity's `nomos_system` attribute or from `nomos_systems`, and is
    # null when neither says. A site in the access file sets its own.
    nomos_system: str = ""
    # Which Nomos system an entity belongs to, without editing each entity:
    # `match=sys_...;match=sys_...`, the first that matches winning, where a
    # match is `entity:GLOB`, `source:NAME`, `kind:KIND` or `area:NAME`
    # (docs/feeds.md). A site in the access file sets its own.
    nomos_systems: str = ""

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        env = dict(os.environ) if env is None else env
        tokens = frozenset(t.strip() for t in env.get("HORAE_TOKENS", "").split(",") if t.strip())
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
            keep_hourly_days=_int(env, "HORAE_KEEP_HOURLY_DAYS", 1825),
            keep_daily_days=_int(env, "HORAE_KEEP_DAILY_DAYS", 0),
            bucket_seconds=_int(env, "HORAE_BUCKET_SECONDS", 300),
            detect_enabled=env.get("HORAE_DETECT_ENABLED", "1") not in ("0", "false", "no"),
            detect_threshold=float(env.get("HORAE_DETECT_THRESHOLD") or 4.0),
            detect_min_buckets=_int(env, "HORAE_DETECT_MIN_BUCKETS", 3),
            history_days=_int(env, "HORAE_HISTORY_DAYS", 28),
            forecast_horizon=_int(env, "HORAE_FORECAST_HORIZON", 12),
            forecast_url=env.get("HORAE_FORECAST_URL", "").rstrip("/"),
            forecast_token=env.get("HORAE_FORECAST_TOKEN", ""),
            forecast_context=_int(env, "HORAE_FORECAST_CONTEXT", 2048),
            forecast_batch=_int(env, "HORAE_FORECAST_BATCH", 128),
            world_url=env.get("HORAE_WORLD_URL", "").rstrip("/"),
            world_token=env.get("HORAE_WORLD_TOKEN", ""),
            propose_auto=env.get("HORAE_PROPOSE_AUTO", "1") not in ("0", "false", "no"),
            propose_lookback=_int(env, "HORAE_PROPOSE_LOOKBACK", 7200),
            llm_backend=env.get("HORAE_LLM_BACKEND", ""),
            llm_model=env.get("HORAE_LLM_MODEL", ""),
            llm_max_per_hour=_int(env, "HORAE_LLM_MAX_PER_HOUR", 6),
            ollama_url=env.get("HORAE_OLLAMA_URL", "http://127.0.0.1:11434"),
            max_body_bytes=_int(env, "HORAE_MAX_BODY_BYTES", 32 * 1024 * 1024),
            decider=env.get("HORAE_DECIDER", "off"),
            decider_url=env.get("HORAE_DECIDER_URL", ""),
            decider_key=env.get("HORAE_DECIDER_KEY", ""),
            decider_model=env.get("HORAE_DECIDER_MODEL", ""),
            decider_max_per_hour=_int(env, "HORAE_DECIDER_MAX_PER_HOUR", 30),
            latitude=_float(env, "HORAE_LATITUDE", -90, 90),
            longitude=_float(env, "HORAE_LONGITUDE", -180, 180),
            timezone=_zone(env.get("HORAE_TIMEZONE", "")),
            packs_dir=env.get("HORAE_PACKS_DIR", ""),
            placing=env.get("HORAE_PLACING", "shadow"),
            place_llm_batch=_int(env, "HORAE_PLACE_LLM_BATCH", 60),
            settling=env.get("HORAE_SETTLING", "shadow"),
            settle_quiet_days=_int(env, "HORAE_SETTLE_QUIET_DAYS", 7),
            actions=env.get("HORAE_ACTIONS", "off"),
            access_file=env.get("HORAE_ACCESS_FILE", ""),
            oidc_issuer=env.get("HORAE_OIDC_ISSUER", "").strip(),
            oidc_audience=env.get("HORAE_OIDC_AUDIENCE", "").strip(),
            feed_readers=env.get("HORAE_FEED_READERS", ""),
            people=env.get("HORAE_PEOPLE", "").strip(),
            oidc_person_clients=env.get("HORAE_OIDC_PERSON_CLIENTS", "").strip(),
            fronting=env.get("HORAE_FRONTING_TOKENS", "").strip(),
            approve_needs_person=env.get("HORAE_APPROVE_NEEDS_PERSON", "") in ("1", "true", "yes"),
            nomos_system=env.get("HORAE_NOMOS_SYSTEM", "").strip(),
            nomos_systems=env.get("HORAE_NOMOS_SYSTEMS", "").strip(),
        )
