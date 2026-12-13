"""Who may do what, and in which site.

Every token belongs to one site and carries a set of roles. Every API route
needs one role. A route nobody has mapped is refused, so a new endpoint is
closed until someone decides who it is for.

Approving is a person's (horae #35). A person may sign in with the identity
provider and present their own token, or a client that fronts people, such as
the Home Assistant integration, may name the person who clicked. A fronting
client approves only when it names a person declared for its site who holds
`approve` themselves, and the audit log records both.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from horae import oidc
from horae.config import Settings
from horae.feeds import FEEDS
from horae.series import zone

ROLES = ("read", "ingest", "propose", "execute", "approve")
DEFAULT_SITE = "default"
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
# Settings a site may not override: where things live and who may connect.
_FIXED = {
    "data_dir",
    "host",
    "port",
    "tokens",
    "auth_disabled",
    "access_file",
    "oidc_issuer",
    "oidc_audience",
    "feed_readers",
    "people",
    "oidc_person_clients",
    "fronting",
    "approve_needs_person",
}
# Roles a person declared in the environment holds.
PERSON_ROLES = frozenset({"read", "propose", "approve"})

# The role each route needs. Anything that only reads needs "read" and is
# not listed. Anything else must appear here, or it is refused.
ROUTE_ROLES: dict[tuple[str, str], str | tuple[str, ...]] = {
    # A connector announces itself, whichever part it plays.
    ("POST", "/v1/connectors"): ("ingest", "execute"),
    # Connectors send what they see.
    ("POST", "/v1/events"): "ingest",
    ("POST", "/v1/backfill"): "ingest",
    ("POST", "/v1/summaries"): "ingest",
    ("POST", "/v1/aliases"): "ingest",
    ("POST", "/v1/entities"): "ingest",
    ("DELETE", "/v1/entities/{entity_id:path}"): "ingest",
    ("POST", "/v1/relations"): "ingest",
    ("DELETE", "/v1/relations"): "ingest",
    # Agents and people pose questions and offer explanations.
    ("POST", "/v1/rival-sets"): "propose",
    ("PATCH", "/v1/rival-sets/{set_id}"): "propose",
    ("POST", "/v1/rival-sets/{set_id}/hypotheses"): "propose",
    ("POST", "/v1/rival-sets/{set_id}/suggestions"): "propose",
    ("POST", "/v1/rival-sets/{set_id}/evaluate"): "propose",
    ("PATCH", "/v1/hypotheses/{hypothesis_id}"): "propose",
    ("POST", "/v1/anomalies/{anomaly_id}/investigate"): "propose",
    ("POST", "/v1/interventions"): "propose",
    ("POST", "/v1/replays"): "propose",
    # A client carries out what was approved.
    ("POST", "/v1/actions/{action_id}/claim"): "execute",
    ("POST", "/v1/actions/{action_id}/result"): "execute",
    # A person decides.
    ("POST", "/v1/recommendations/{rec_id}/accept"): "approve",
    ("POST", "/v1/recommendations/{rec_id}/reject"): "approve",
    ("POST", "/v1/recommendations/{rec_id}/done"): "approve",
    ("POST", "/v1/recommendations/{rec_id}/approve"): "approve",
    ("POST", "/v1/recommendations/{rec_id}/cancel"): "approve",
    ("POST", "/v1/actions/{action_id}/rollback"): "approve",
    ("POST", "/v1/actions/halt"): "approve",
    ("POST", "/v1/actions/resume"): "approve",
    ("POST", "/v1/objectives"): "approve",
    ("PUT", "/v1/objectives/{objective_id}"): "approve",
    ("DELETE", "/v1/objectives/{objective_id}"): "approve",
    # Saying what a signal is outranks every other basis, so a person says it.
    ("POST", "/v1/roles"): "approve",
    ("PUT", "/v1/roles/{series:path}"): "approve",
    ("DELETE", "/v1/roles/{series:path}"): "approve",
    # Declaring what may be planned over is a decision; asking it questions is not.
    ("POST", "/v1/world-models"): "approve",
    ("DELETE", "/v1/world-models/{model_id}"): "approve",
    ("POST", "/v1/world-models/{model_id}/fit"): "propose",
    ("POST", "/v1/world-models/{model_id}/predict"): "propose",
    ("POST", "/v1/world-models/{model_id}/plan"): "propose",
}


def role_for(method: str, path: str) -> tuple[str, ...]:
    """The roles any one of which opens a route. Empty if it has been given none."""
    if method in ("GET", "HEAD"):
        return ("read",)
    needed = ROUTE_ROLES.get((method, path), ())
    return (needed,) if isinstance(needed, str) else needed


class AccessError(ValueError):
    """The access configuration is wrong."""


@dataclass(frozen=True)
class Grant:
    """What one token may do."""

    name: str
    site: str
    roles: frozenset[str]
    digest: bytes = field(repr=False, default=b"")
    # Feeds this grant may read without the read role: a service client of the
    # identity provider, which may read only these.
    feeds: frozenset[str] = frozenset()
    # The person this grant is, or acts for; and whether it is a client that
    # fronts people and so approves only by naming one.
    person: str | None = None
    fronts: bool = False


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


class Access:
    """Tokens, their roles and sites, and each site's settings."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.grants: list[Grant] = []
        self.site_settings: dict[str, Settings] = {DEFAULT_SITE: settings}
        # Service clients of the identity provider, by client id: each reads
        # the feeds named for it, in one site.
        self.readers: dict[str, Grant] = {}
        self.verifier: oidc.Verifier | None = None
        # People, by the subject their identity provider gives them, and by
        # site and name for a fronting client naming one.
        self.people: dict[str, Grant] = {}
        self.people_named: dict[tuple[str, str], Grant] = {}
        self.person_clients = frozenset(
            c.strip() for c in settings.oidc_person_clients.split(",") if c.strip()
        )

        # Tokens given in the environment are the owner's: every role, on the
        # default site. This is how a single-site set-up has always worked.
        fronting = {n.strip() for n in settings.fronting.split(",") if n.strip()}
        for entry in settings.tokens:
            name, _, token = entry.rpartition(":")
            name = name or "client"
            self.grants.append(
                Grant(name, DEFAULT_SITE, frozenset(ROLES), _digest(token), fronts=name in fronting)
            )
        unknown = fronting - {g.name for g in self.grants}
        if unknown:
            raise AccessError(f"HORAE_FRONTING_TOKENS names {sorted(unknown)}, which HORAE_TOKENS does not")

        for part in filter(None, (p.strip() for p in settings.people.split(";"))):
            name, _, subject = part.partition("=")
            self._add_person(name.strip(), subject.strip(), DEFAULT_SITE, PERSON_ROLES)

        for part in filter(None, (p.strip() for p in settings.feed_readers.split(";"))):
            client, _, names = part.partition("=")
            self._add_reader(client.strip(), DEFAULT_SITE, [n.strip() for n in names.split(",") if n.strip()])

        if settings.access_file:
            self._load(Path(settings.access_file))
        if self.readers or self.people:
            if not settings.oidc_issuer:
                raise AccessError("feed readers or people are named but HORAE_OIDC_ISSUER is not set")
            self.verifier = oidc.Verifier(settings.oidc_issuer, settings.oidc_audience)
        seen: set[bytes] = set()
        for g in self.grants:
            if g.digest in seen:
                raise AccessError(f"the token for {g.name!r} is used more than once")
            seen.add(g.digest)

    def _load(self, path: Path) -> None:
        try:
            data = json.loads(path.read_text())
        except OSError as exc:
            raise AccessError(f"cannot read the access file {path}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise AccessError(f"the access file {path} is not valid JSON: {exc}") from exc
        allowed = {f.name for f in fields(Settings)} - _FIXED
        for name, overrides in (data.get("sites") or {}).items():
            if not _NAME.match(name):
                raise AccessError(f"site name {name!r} must be lowercase letters, digits, - or _")
            unknown = set(overrides or {}) - allowed
            if unknown:
                raise AccessError(f"site {name!r} sets {sorted(unknown)}, which a site cannot override")
            base = self.settings
            if name != DEFAULT_SITE:
                # Its own directory, and no syslog listener unless it names
                # ports of its own: two sites cannot share one.
                base = replace(
                    base, data_dir=base.data_dir / "sites" / name, syslog_udp_port=0, syslog_tcp_port=0
                )
            for key, bound in (("latitude", 90), ("longitude", 180)):
                value = (overrides or {}).get(key)
                if value is not None and (
                    isinstance(value, bool) or not isinstance(value, int | float) or abs(value) > bound
                ):
                    raise AccessError(f"site {name!r}: {key} must be a number from -{bound} to {bound}")
            if (overrides or {}).get("timezone") is not None:
                try:
                    zone(str(overrides["timezone"]))
                except ValueError as exc:
                    raise AccessError(f"site {name!r}: {exc}") from exc
            self.site_settings[name] = replace(base, **(overrides or {}))
        for entry in data.get("tokens") or []:
            name, site = entry.get("name") or "", entry.get("site", DEFAULT_SITE)
            roles = frozenset(entry.get("roles") or [])
            if not _NAME.match(name):
                raise AccessError(f"token name {name!r} must be lowercase letters, digits, - or _")
            if site not in self.site_settings:
                raise AccessError(f"token {name!r} is for site {site!r}, which is not declared")
            if not roles or roles - set(ROLES):
                raise AccessError(f"token {name!r} needs roles from {', '.join(ROLES)}")
            if "sha256" in entry:
                try:
                    digest = bytes.fromhex(entry["sha256"])
                except ValueError as exc:
                    raise AccessError(f"token {name!r} has a sha256 that is not hex") from exc
                if len(digest) != 32:
                    raise AccessError(f"token {name!r} has a sha256 of the wrong length")
            elif entry.get("token"):
                digest = _digest(entry["token"])
            else:
                raise AccessError(f"token {name!r} needs a token or its sha256")
            fronts = entry.get("fronts", False)
            if not isinstance(fronts, bool):
                raise AccessError(f"token {name!r}: fronts is true or false")
            self.grants.append(Grant(name, site, roles, digest, fronts=fronts))
        for entry in data.get("people") or []:
            site = entry.get("site", DEFAULT_SITE)
            name = entry.get("name") or ""
            if site not in self.site_settings:
                raise AccessError(f"person {name!r} is for site {site!r}, which is not declared")
            roles = frozenset(entry.get("roles") or PERSON_ROLES)
            if roles - set(ROLES):
                raise AccessError(f"person {name!r} needs roles from {', '.join(ROLES)}")
            self._add_person(name, entry.get("subject") or "", site, roles)
        for entry in data.get("feed_readers") or []:
            site = entry.get("site", DEFAULT_SITE)
            if site not in self.site_settings:
                who = entry.get("client")
                raise AccessError(f"feed reader {who!r} is for site {site!r}, which is not declared")
            self._add_reader(entry.get("client") or "", site, entry.get("feeds") or [])

    def _add_reader(self, client: str, site: str, feeds: list[str]) -> None:
        if not client or not isinstance(client, str):
            raise AccessError("a feed reader needs the client id the identity provider gave it")
        if client in self.readers:
            raise AccessError(f"feed reader {client!r} is named more than once; a client reads one site")
        if not feeds or not set(feeds) <= set(FEEDS):
            raise AccessError(f"feed reader {client!r} needs feeds from {', '.join(FEEDS)}")
        self.readers[client] = Grant(f"client:{client}", site, frozenset(), feeds=frozenset(feeds))

    def _add_person(self, name: str, subject: str, site: str, roles: frozenset[str]) -> None:
        if not _NAME.match(name):
            raise AccessError(f"person name {name!r} must be lowercase letters, digits, - or _")
        if not subject or not isinstance(subject, str):
            raise AccessError(f"person {name!r} needs the subject their identity provider gives them")
        if subject in self.people:
            raise AccessError(f"the subject of person {name!r} is named more than once")
        if (site, name) in self.people_named:
            raise AccessError(f"person {name!r} is named twice in site {site!r}")
        grant = Grant(f"person:{name}", site, roles, person=name)
        self.people[subject] = grant
        self.people_named[(site, name)] = grant

    def person(self, presented: str) -> Grant | None:
        """The grant of a declared person presenting their own token, or None."""
        if self.verifier is None or not self.people:
            return None
        try:
            subject = self.verifier.person(presented, self.person_clients)
        except oidc.Unauthenticated:
            return None
        return self.people.get(subject)

    def acting(self, grant: Grant, named: str | None) -> Grant:
        """What a request may do. A fronting client that names a person may do
        what both it and that person may, recorded as the person by way of the
        client; one that names nobody may do everything but approve. Naming a
        person is only for a fronting client, and only for one of its site.
        With `approve_needs_person`, a token that is not a person, and names
        none, does not approve."""
        if named is not None:
            if not grant.fronts:
                raise PermissionError("only a client that fronts people may name one")
            person = self.people_named.get((grant.site, named.strip()))
            if person is None:
                raise PermissionError(f"no person {named.strip()!r} is declared for this site")
            return replace(
                grant,
                name=f"{person.name} via {grant.name}",
                roles=grant.roles & person.roles,
                person=person.person,
            )
        if grant.fronts or (self.settings.approve_needs_person and grant.person is None):
            return replace(grant, roles=grant.roles - {"approve"})
        return grant

    def feed_reader(self, presented: str) -> Grant | None:
        """The grant of an identity provider's service client named as a feed
        reader, or None. Accepted on the feeds alone."""
        if self.verifier is None:
            return None
        try:
            client = self.verifier.client(presented)
        except oidc.Unauthenticated:
            return None
        return self.readers.get(client)

    def check(self, presented: str) -> Grant | None:
        """The grant for a token, or None. Takes the same time whichever matches."""
        digest = _digest(presented)
        found = None
        for g in self.grants:
            if secrets.compare_digest(digest, g.digest):
                found = g
        return found

    @property
    def anonymous(self) -> Grant:
        """Who a request is when authentication is switched off, for development."""
        return Grant("anonymous", DEFAULT_SITE, frozenset(ROLES))


def new_token(name: str | None, site: str, roles: list[str]) -> tuple[str, dict[str, Any] | None]:
    """A fresh token and, if it was given a name, the entry to add to the access
    file. The entry holds the token's hash, so the file need not be kept secret."""
    token = secrets.token_urlsafe(32)
    if name is None:
        return token, None
    if not _NAME.match(name) or not _NAME.match(site):
        raise AccessError("names must be lowercase letters, digits, - or _")
    if not roles or set(roles) - set(ROLES):
        raise AccessError(f"roles must come from {', '.join(ROLES)}")
    return token, {"name": name, "site": site, "roles": sorted(roles), "sha256": _digest(token).hex()}
