"""Service clients and people of an OpenID Connect provider.

A sibling system (Aletheia, Nomos) reads Horae's feeds as a service identity
from the company's identity provider, not with a Horae token. The provider
can be any that publishes OpenID discovery and signs its tokens with a
published key; Pocket ID is the one in use.

Such a token is accepted on the feeds alone, and only for a client granted
feeds by name in the access file or ``HORAE_FEED_READERS``. It is either made
out to Horae (``HORAE_OIDC_AUDIENCE``), or, as Pocket ID issues a
client-credentials token, made out to the reading client itself with that
client as its subject. A token that acts for a person, or names a verified
person, is not a service's and is refused.

A person signs in too, to approve (horae #35): their own token, made out to Horae
or to a client named as one people sign in at, and acting for no one else. An
agent's token acting for a person (an ``act`` claim) is not that person.
"""

from __future__ import annotations

import json
import threading
import urllib.request

import jwt

# Asymmetric signatures only: never HS*, never none.
ALGORITHMS = ["RS256", "RS384", "RS512", "ES256", "ES384", "PS256", "EdDSA"]
LEEWAY = 60
MAX_DOCUMENT = 1 << 20


class Unauthenticated(Exception):
    """The token is malformed, expired, from another issuer, or not a service's."""


def _get_json(url: str) -> dict:
    if not url.startswith("https://") and not url.startswith("http://localhost"):
        raise Unauthenticated("the identity provider is not reached over https")
    with urllib.request.urlopen(url, timeout=10) as r:  # noqa: S310 - checked https above
        body = r.read(MAX_DOCUMENT + 1)
    if len(body) > MAX_DOCUMENT:
        raise Unauthenticated("the identity provider's answer is too large")
    doc = json.loads(body)
    if not isinstance(doc, dict):
        raise Unauthenticated("the identity provider's answer is not a JSON object")
    return doc


def _audiences(claims: dict) -> list:
    aud = claims.get("aud")
    return [aud] if isinstance(aud, str) else list(aud or [])


class Verifier:
    """Checks service tokens from one issuer."""

    def __init__(self, issuer: str, audience: str = "", jwks: dict | None = None, fetch=_get_json):
        self.issuer, self.audience, self.fetch = issuer, audience, fetch
        self._jwks = jwks
        self._fixed = jwks is not None
        self._lock = threading.Lock()

    def _keys(self, refresh: bool) -> list:
        with self._lock:
            if self._jwks is None or (refresh and not self._fixed):
                meta = self.fetch(self.issuer.rstrip("/") + "/.well-known/openid-configuration")
                if meta.get("issuer") != self.issuer:
                    raise Unauthenticated("the issuer's discovery document names another issuer")
                self._jwks = self.fetch(str(meta.get("jwks_uri") or ""))
            jwks = self._jwks
        if not jwks.get("keys"):
            return []  # an issuer between keys publishes none for a moment
        return jwt.PyJWKSet.from_dict(jwks).keys

    def _find(self, kid, refresh: bool = False):
        try:
            keys = self._keys(refresh)
        except Unauthenticated:
            raise
        except Exception as exc:  # noqa: BLE001 - any failure refuses, naming only its kind
            raise Unauthenticated(f"the issuer's keys could not be read ({type(exc).__name__})") from None
        for k in keys:
            if kid is None or k.key_id == kid:
                return k
        return None

    def _claims(self, token: str) -> dict:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError as exc:
            raise Unauthenticated(f"not a token: {exc}") from None
        if header.get("alg") not in ALGORITHMS:
            raise Unauthenticated(f"signature algorithm {header.get('alg')} is not accepted")
        key = self._find(header.get("kid")) or self._find(header.get("kid"), refresh=True)
        if key is None:
            raise Unauthenticated("signed with a key the issuer does not publish")
        try:
            return jwt.decode(
                token,
                key.key,
                algorithms=[header["alg"]],
                issuer=self.issuer,
                leeway=LEEWAY,
                options={"require": ["exp", "iat", "iss", "aud", "sub"], "verify_aud": False},
            )
        except jwt.InvalidTokenError as exc:
            raise Unauthenticated(str(exc)) from None

    def person(self, token: str, clients: frozenset[str] = frozenset()) -> str:
        """The subject of a person's own token: signed by this issuer, not
        expired, made out to Horae or to one of `clients`, acting for no one
        else, and not a service client's own. Otherwise raises Unauthenticated."""
        claims = self._claims(token)
        if "act" in claims:
            raise Unauthenticated("the token acts for someone else, so it is not that person's")
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub:
            raise Unauthenticated("the token names no subject")
        audiences = [a for a in _audiences(claims) if isinstance(a, str)]
        if not ((self.audience and self.audience in audiences) or clients.intersection(audiences)):
            raise Unauthenticated("the token is not made out to Horae or a client people sign in at")
        named = [c for c in (claims.get("azp"), claims.get("client_id"), *audiences) if isinstance(c, str)]
        if any(sub in (c, f"client-{c}", f"{c}@clients") for c in named):
            raise Unauthenticated("a service client's own token is not a person's")
        return sub

    def client(self, token: str) -> str:
        """The service client a token is for, if this issuer signed it, it has
        not expired, it is made out to Horae or to that client itself, and it
        acts for no person. Otherwise raises Unauthenticated."""
        claims = self._claims(token)
        named = {c for c in (claims.get("azp"), claims.get("client_id")) if c}
        if len(named) != 1:
            raise Unauthenticated("the token names no one client, or two that disagree")
        client = named.pop()
        if not isinstance(client, str):
            raise Unauthenticated("the token's client is not a name")
        if "act" in claims or (claims.get("email") and claims.get("email_verified") is True):
            raise Unauthenticated("the token acts for a person, not a service")
        audiences = _audiences(claims)
        if self.audience and self.audience in audiences:
            return client
        if client not in audiences:
            raise Unauthenticated("the token is made out to someone else")
        # Made out to the client itself, as a person's sign-in at that client
        # would be too: only the client's own token, with the client as its
        # subject, is a service's.
        if claims.get("sub") not in (client, f"client-{client}", f"{client}@clients"):
            raise Unauthenticated("a token made out to its own client must be that client's own")
        return client
