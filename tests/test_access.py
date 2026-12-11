import hashlib
import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from conftest import make_settings
from horae.__main__ import main
from horae.access import ROLES, ROUTE_ROLES, Access, AccessError, new_token, role_for
from horae.api import create_app


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def access_file(tmp_path, **content):
    path = tmp_path / "access.json"
    path.write_text(json.dumps(content))
    return str(path)


def event(entity="sensor.x", value=1.0):
    return {
        "events": [{"time": datetime.now(UTC).isoformat(), "source": "t", "entity": entity, "value": value}]
    }


def test_every_route_has_a_role(tmp_path):
    """A route nobody has assigned is refused. This fails when one is added
    without deciding who it is for, or when a mapping outlives its route."""
    app = create_app(make_settings(tmp_path))
    # The published API, as (method, path). A path parameter that swallows
    # slashes is written "{name:path}" in the mapping and "{name}" here.
    published = {
        (method.upper(), path) for path, methods in app.openapi()["paths"].items() for method in methods
    }
    mapped = {(method, path.replace(":path}", "}")): role for (method, path), role in ROUTE_ROLES.items()}
    changing = {k for k in published if k[0] not in ("GET", "HEAD")}
    assert sorted(changing - set(mapped)) == []  # nothing that changes things is unassigned
    assert sorted(set(mapped) - published) == []  # no mapping has outlived its route
    assert {r for (m, p) in ROUTE_ROLES for r in role_for(m, p)} == set(ROLES) - {"read"}
    assert role_for("POST", "/v1/something-new") == () and role_for("GET", "/v1/anything") == ("read",)
    assert role_for("POST", "/v1/connectors") == ("ingest", "execute")


def test_roles_are_enforced(tmp_path):
    path = access_file(
        tmp_path,
        tokens=[
            {"name": "dashboard", "token": "t-read", "roles": ["read"]},
            {"name": "connector", "token": "t-ingest", "roles": ["ingest"]},
            {"name": "agent", "token": "t-agent", "roles": ["read", "propose", "execute"]},
            {"name": "me", "token": "t-me", "roles": ["read", "approve"]},
        ],
    )
    settings = make_settings(tmp_path / "data", tokens=frozenset(), access_file=path, actions="approve")
    with TestClient(create_app(settings)) as c:
        assert c.get("/v1/health").status_code == 401
        assert c.get("/v1/health", headers=bearer("nope")).status_code == 401

        # A connector may send, and nothing else.
        assert c.post("/v1/events", json=event(), headers=bearer("t-ingest")).status_code == 200
        denied = c.get("/v1/events", headers=bearer("t-ingest"))
        assert denied.status_code == 403 and "lacks the read role" in denied.json()["detail"]

        # It may say it is there, but not that it can carry anything out.
        spec = {"system": "unifi", "parts": ["events"]}
        assert c.post("/v1/connectors", json=spec, headers=bearer("t-ingest")).json()["name"] == "connector"
        acting = {
            "system": "unifi",
            "parts": ["actions"],
            "capabilities": [{"operation": "isolate", "entities": ["host.*"]}],
        }
        refused = c.post("/v1/connectors", json=acting, headers=bearer("t-ingest"))
        assert refused.status_code == 403 and "execute" in refused.json()["detail"]
        assert c.post("/v1/connectors", json=acting, headers=bearer("t-agent")).status_code == 200
        for token in ("t-read", "t-me"):
            denied = c.post("/v1/connectors", json=spec, headers=bearer(token))
            assert denied.status_code == 403 and "ingest or execute" in denied.json()["detail"]

        # A dashboard may look, and nothing else.
        assert c.get("/v1/events", headers=bearer("t-read")).status_code == 200
        assert c.post("/v1/events", json=event(), headers=bearer("t-read")).status_code == 403
        assert c.get("/v1/whoami", headers=bearer("t-read")).json() == {
            "name": "dashboard",
            "site": "default",
            "roles": ["read"],
            "person": None,
            "fronts": False,
        }

        # An agent may propose and carry out, but not decide.
        question = {"title": "q", "effect": {"kind": "series", "series": "reading:sensor.x"}}
        assert c.post("/v1/rival-sets", json=question, headers=bearer("t-agent")).status_code == 201
        for route in ("/v1/recommendations/1/approve", "/v1/recommendations/1/accept", "/v1/actions/halt"):
            assert c.post(route, headers=bearer("t-agent")).status_code == 403
        objective = {"name": "o", "kind": "limit", "series": "reading:sensor.x", "min": 0}
        assert c.post("/v1/objectives", json=objective, headers=bearer("t-agent")).status_code == 403
        assert (
            c.post("/v1/actions/1/claim", headers=bearer("t-agent")).status_code == 404
        )  # allowed; no such action

        # The owner may decide, but this token was not given execute.
        assert c.post("/v1/objectives", json=objective, headers=bearer("t-me")).status_code == 201
        assert c.post("/v1/actions/halt", headers=bearer("t-me")).status_code == 200
        assert c.post("/v1/actions/1/claim", headers=bearer("t-me")).status_code == 403
        # The audit log names the token that acted.
        assert c.get("/v1/audit", headers=bearer("t-me")).json()[0]["actor"] == "me"


def test_sites_are_kept_apart(tmp_path):
    path = access_file(
        tmp_path,
        sites={"rental": {}, "work": {"retention_days": 30}},
        tokens=[
            {"name": "rental-all", "token": "t-rental", "site": "rental", "roles": list(ROLES)},
            {
                "name": "work-all",
                "sha256": hashlib.sha256(b"t-work").hexdigest(),
                "site": "work",
                "roles": ["read", "ingest"],
            },
        ],
    )
    data = tmp_path / "data"
    settings = make_settings(data, tokens=frozenset({"home:t-home"}), access_file=path)
    home, rental, work = bearer("t-home"), bearer("t-rental"), bearer("t-work")
    with TestClient(create_app(settings)) as c:
        assert c.get("/v1/whoami", headers=home).json()["site"] == "default"
        assert c.get("/v1/whoami", headers=rental).json() == {
            "name": "rental-all",
            "site": "rental",
            "roles": sorted(ROLES),
            "person": None,
            "fronts": False,
        }
        assert c.get("/v1/health", headers=work).json()["site"] == "work"

        # The same entity name in three sites is three different things.
        c.post("/v1/events", json=event("sensor.hall", 20.0), headers=home)
        c.post("/v1/events", json=event("sensor.hall", 5.0), headers=rental)
        c.post("/v1/events", json=event("sensor.hall", 99.0), headers=rental)
        seen = lambda who: [e["value"] for e in c.get("/v1/events", headers=who).json()["events"]]
        assert seen(home) == [20.0] and sorted(seen(rental)) == [5.0, 99.0] and seen(work) == []
        assert [e["id"] for e in c.get("/v1/entities", headers=work).json()] == []
        assert c.get("/v1/entities/sensor.hall", headers=rental).status_code == 200

        # What one site concludes or declares does not appear in another.
        objective = {"name": "floor", "kind": "limit", "series": "reading:sensor.hall", "min": 60}
        made = c.post("/v1/objectives", json=objective, headers=rental).json()
        assert made["status"]["status"] == "breached"
        assert c.get("/v1/objectives", headers=home).json() == []
        assert c.get(f"/v1/objectives/{made['id']}", headers=home).status_code == 404
        assert c.get("/v1/health", headers=home).json()["objectives"]["breached"] == 0
        assert c.get("/v1/health", headers=rental).json()["objectives"]["breached"] == 1
        # Roles still apply within a site.
        assert c.post("/v1/objectives", json=objective, headers=work).status_code == 403

        # A site's settings are its own, and only the default site listens for syslog.
        sites = c.app.state.sites
        assert sites["work"].settings.retention_days == 30 and sites["rental"].settings.retention_days == 0
        assert sites["rental"].syslog is None

    # Each site has its own database files.
    assert (data / "events.duckdb").exists() and (data / "meta.sqlite").exists()
    for site in ("rental", "work"):
        assert (data / "sites" / site / "events.duckdb").exists()
        assert (data / "sites" / site / "meta.sqlite").exists()


def test_bad_access_files_are_refused(tmp_path):
    base = make_settings(tmp_path / "data")
    bad = [
        ({"tokens": [{"name": "a", "token": "x", "roles": ["root"]}]}, "needs roles"),
        ({"tokens": [{"name": "a", "token": "x", "roles": []}]}, "needs roles"),
        ({"tokens": [{"name": "a", "token": "x", "site": "nowhere", "roles": ["read"]}]}, "not declared"),
        ({"tokens": [{"name": "A b", "token": "x", "roles": ["read"]}]}, "lowercase"),
        ({"tokens": [{"name": "a", "roles": ["read"]}]}, "needs a token"),
        ({"tokens": [{"name": "a", "sha256": "zz", "roles": ["read"]}]}, "not hex"),
        ({"tokens": [{"name": "a", "sha256": "abcd", "roles": ["read"]}]}, "wrong length"),
        (
            {
                "tokens": [
                    {"name": "a", "token": "x", "roles": ["read"]},
                    {"name": "b", "token": "x", "roles": ["read"]},
                ]
            },
            "more than once",
        ),
        # The same token as one given in the environment.
        ({"tokens": [{"name": "a", "token": "test-token", "roles": ["read"]}]}, "more than once"),
        ({"sites": {"Bad Name": {}}}, "lowercase"),
        ({"sites": {"x": {"data_dir": "/elsewhere"}}}, "cannot override"),
        ({"sites": {"x": {"no_such_setting": 1}}}, "cannot override"),
    ]
    for content, message in bad:
        settings = make_settings(tmp_path / "data", access_file=access_file(tmp_path, **content))
        with pytest.raises(AccessError, match=message):
            Access(settings)
    (tmp_path / "broken.json").write_text("{not json")
    with pytest.raises(AccessError, match="not valid JSON"):
        Access(make_settings(tmp_path / "data", access_file=str(tmp_path / "broken.json")))
    with pytest.raises(AccessError, match="cannot read"):
        Access(make_settings(tmp_path / "data", access_file=str(tmp_path / "missing.json")))
    assert Access(base).check("test-token").roles == frozenset(ROLES)  # the plain set-up still works


def test_new_tokens(capsys):
    token, entry = new_token(None, "default", ["read"])
    assert len(token) >= 40 and entry is None
    token, entry = new_token("ha", "home", ["ingest", "read"])
    assert entry == {
        "name": "ha",
        "site": "home",
        "roles": ["ingest", "read"],
        "sha256": hashlib.sha256(token.encode()).hexdigest(),
    }
    with pytest.raises(AccessError):
        new_token("ha", "home", ["root"])

    assert main(["token", "--name", "agent", "--site", "work", "--roles", "read,propose"]) == 0
    out = capsys.readouterr()
    printed = json.loads(out.err.strip().splitlines()[-1])
    assert printed["roles"] == ["propose", "read"] and printed["site"] == "work"
    assert printed["sha256"] == hashlib.sha256(out.out.strip().encode()).hexdigest()
    assert main(["token", "--name", "agent", "--roles", "everything"]) == 2
