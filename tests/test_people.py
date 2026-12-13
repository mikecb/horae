"""Approving is a person's (horae #35): a person's own token from the identity
provider, or a client that fronts people naming the person who clicked."""

import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from conftest import make_settings
from horae import oidc
from horae.access import Access, AccessError
from horae.api import create_app

ISSUER = "https://id.example.test"


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def jwks(key):
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    return {"keys": [public | {"kid": "k1", "alg": "RS256", "use": "sig"}]}


def token(key, **claims):
    now = int(time.time())
    body = {"iss": ISSUER, "iat": now, "exp": now + 3600} | claims
    return jwt.encode(body, key, algorithm="RS256", headers={"kid": "k1"})


def bearer(tok, person=None):
    out = {"Authorization": f"Bearer {tok}"}
    if person is not None:
        out["X-Horae-Person"] = person
    return out


def app(tmp_path, key, **settings):
    path = tmp_path / "access.json"
    path.write_text(
        json.dumps(
            {
                "sites": {"rental": {}},
                "tokens": [
                    {"name": "ha", "token": "t-ha", "roles": ["read", "execute", "approve"], "fronts": True},
                    {"name": "agent", "token": "t-agent", "roles": ["read", "propose", "execute"]},
                    {"name": "owner", "token": "t-owner", "roles": ["read", "approve"]},
                    {
                        "name": "rental-ha",
                        "site": "rental",
                        "token": "t-rha",
                        "roles": ["approve"],
                        "fronts": True,
                    },
                ],
                "people": [{"name": "jo", "subject": "u-jo", "roles": ["read"]}],
            }
        )
    )
    made = create_app(
        make_settings(
            tmp_path / "data",
            tokens=frozenset(),
            access_file=str(path),
            oidc_issuer=ISSUER,
            oidc_person_clients="portal",
            people="mike=u-mike",
            **settings,
        )
    )
    client = TestClient(made)
    client.__enter__()
    client.app.state.access.verifier = oidc.Verifier(ISSUER, "horae", jwks=jwks(key))
    return client


def test_a_person_approves_with_their_own_token(tmp_path, key):
    c = app(tmp_path, key)
    try:
        mike = token(key, sub="u-mike", aud="horae")
        assert c.get("/v1/whoami", headers=bearer(mike)).json() == {
            "name": "person:mike",
            "site": "default",
            "roles": ["approve", "propose", "read"],
            "person": "mike",
            "fronts": False,
        }
        assert c.post("/v1/actions/halt", headers=bearer(mike)).status_code == 200
        assert c.get("/v1/audit", headers=bearer(mike)).json()[0]["actor"] == "person:mike"
        # Signed in at a client people sign in at, as Pocket ID issues it.
        at_portal = token(key, sub="u-mike", aud="portal")
        assert c.post("/v1/actions/resume", headers=bearer(at_portal)).status_code == 200

        refused = {
            "not declared": token(key, sub="u-someone", aud="horae"),
            "an agent acting for him": token(key, sub="u-mike", aud="horae", act={"sub": "agent"}),
            "made out elsewhere": token(key, sub="u-mike", aud="nomos"),
            "expired": token(key, sub="u-mike", aud="horae", exp=int(time.time()) - 3600),
            "a service's own": token(key, sub="client-portal", aud="portal", client_id="portal"),
        }
        for why, tok in refused.items():
            assert c.get("/v1/whoami", headers=bearer(tok)).status_code == 401, why
        # A person holds only their roles.
        jo = token(key, sub="u-jo", aud="horae")
        assert c.get("/v1/events", headers=bearer(jo)).status_code == 200
        assert c.post("/v1/actions/halt", headers=bearer(jo)).status_code == 403
        # A person does not name someone else.
        assert c.post("/v1/actions/halt", headers=bearer(mike, "jo")).status_code == 403
    finally:
        c.__exit__(None, None, None)


def test_a_fronting_client_approves_only_by_naming_the_person(tmp_path, key):
    c = app(tmp_path, key)
    try:
        bare = c.post("/v1/actions/halt", headers=bearer("t-ha"))
        assert bare.status_code == 403 and "X-Horae-Person" in bare.json()["detail"]
        # It still does its own work without naming anyone.
        assert c.post("/v1/actions/1/claim", headers=bearer("t-ha")).status_code == 404
        assert c.get("/v1/whoami", headers=bearer("t-ha")).json()["roles"] == ["execute", "read"]

        assert c.post("/v1/actions/halt", headers=bearer("t-ha", "mike")).status_code == 200
        actor = c.get("/v1/audit", headers=bearer("t-ha")).json()[0]["actor"]
        assert actor == "person:mike via ha"
        # Only what both may: jo has no approve.
        assert c.post("/v1/actions/resume", headers=bearer("t-ha", "jo")).status_code == 403
        # Only people declared for its own site.
        assert c.post("/v1/actions/resume", headers=bearer("t-ha", "nobody")).status_code == 403
        assert c.post("/v1/actions/halt", headers=bearer("t-rha", "mike")).status_code == 403
        # Only a fronting client may name a person.
        named = c.post("/v1/actions/resume", headers=bearer("t-owner", "mike"))
        assert named.status_code == 403 and "fronts" in named.json()["detail"]
        assert c.post("/v1/actions/halt", headers=bearer("t-agent", "mike")).status_code == 403
        # A token that fronts nobody still approves as itself until people are required.
        assert c.post("/v1/actions/resume", headers=bearer("t-owner")).status_code == 200
    finally:
        c.__exit__(None, None, None)


def test_approving_can_be_made_to_need_a_person(tmp_path, key):
    c = app(tmp_path, key, approve_needs_person=True)
    try:
        refused = c.post("/v1/actions/halt", headers=bearer("t-owner"))
        assert refused.status_code == 403 and "needs a person" in refused.json()["detail"]
        assert c.get("/v1/events", headers=bearer("t-owner")).status_code == 200
        assert c.post("/v1/actions/halt", headers=bearer("t-ha", "mike")).status_code == 200
        mike = token(key, sub="u-mike", aud="horae")
        assert c.post("/v1/actions/resume", headers=bearer(mike)).status_code == 200
    finally:
        c.__exit__(None, None, None)


@pytest.mark.parametrize(
    "content, settings",
    [
        ({"people": [{"name": "Mike!", "subject": "u-1"}]}, {}),
        ({"people": [{"name": "mike"}]}, {}),
        ({"people": [{"name": "mike", "subject": "u-1", "site": "elsewhere"}]}, {}),
        ({"people": [{"name": "mike", "subject": "u-1", "roles": ["root"]}]}, {}),
        ({"people": [{"name": "a", "subject": "u-1"}, {"name": "b", "subject": "u-1"}]}, {}),
        ({"tokens": [{"name": "ha", "token": "t", "roles": ["read"], "fronts": "yes"}]}, {}),
        ({}, {"people": "mike=u-1", "oidc_issuer": ""}),
        ({}, {"fronting": "nobody"}),
    ],
)
def test_bad_people_are_refused(tmp_path, content, settings):
    path = tmp_path / "access.json"
    path.write_text(json.dumps(content))
    base = {"oidc_issuer": ISSUER, "access_file": str(path)} | settings
    with pytest.raises(AccessError):
        Access(make_settings(tmp_path / "data", **base))
