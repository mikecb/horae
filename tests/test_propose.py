import json
import stat
import time
from datetime import UTC, datetime, timedelta

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from conftest import AUTH, make_settings
from horae import llm
from horae.api import create_app
from horae.belief.service import Beliefs
from horae.propose import PROPOSAL_SCHEMA, Proposer
from horae.store import EventStore, MetaStore
from test_belief import ev

BUCKET = 300
T0 = datetime(2026, 11, 2, tzinfo=UTC)
DAYS = 21
HOURS = DAYS * 24
NOW = T0 + timedelta(days=DAYS, minutes=30)  # the anomaly is running at this moment
START = T0 + timedelta(days=DAYS)  # ...and began here


def hour(h, minutes=0):
    return T0 + timedelta(hours=int(h), minutes=minutes)


@pytest.fixture
def scene(tmp_path):
    """Three weeks in which an open back door cools the hall, a decoy switch
    flips at random, and then the door opens once more and an anomaly begins."""
    events = EventStore(tmp_path / "e.duckdb")
    meta = MetaStore(tmp_path / "m.sqlite")
    rng = np.random.default_rng(1)
    door = rng.random(HOURS) < 0.12
    decoy = rng.random(HOURS) < 0.3
    rows = []
    for h in range(HOURS):
        base = 21 + 1.5 * np.sin(2 * np.pi * (h % 24) / 24)
        for m in range(0, 60, 5):
            rows.append(ev(hour(h, m), "sensor.hall", value=float(base - door[h] + rng.normal(0, 0.15))))
        for name, flags in (("binary_sensor.back_door", door), ("switch.decoy", decoy)):
            if flags[h] != (flags[h - 1] if h else False):
                rows.append(ev(hour(h), name, state="on" if flags[h] else "off"))
    # The lead-up: everything settles, then the door opens ten minutes before.
    rows += [
        ev(START - timedelta(minutes=70), "binary_sensor.back_door", state="off"),
        ev(START - timedelta(minutes=65), "switch.decoy", state="off"),
        ev(START - timedelta(minutes=40), "gateway", message="firmware updated to 4.1", kind="change"),
        ev(START - timedelta(minutes=10), "binary_sensor.back_door", state="on"),
        ev(START - timedelta(minutes=5), "switch.decoy", state="on"),
        ev(START - timedelta(minutes=20), "ap.hall", message="client roamed", template_id=3),
    ]
    rows += [ev(START + timedelta(minutes=m), "sensor.hall", value=19.0) for m in range(0, 30, 5)]
    events.insert(rows, dedupe=False)
    meta.upsert_entities(
        [
            {"id": i}
            for i in ("sensor.hall", "binary_sensor.back_door", "switch.decoy", "gateway", "area.hall")
        ]
    )
    meta.upsert_relations(
        [
            {"subject": "sensor.hall", "predicate": "located_in", "object": "area.hall"},
            {"subject": "binary_sensor.back_door", "predicate": "located_in", "object": "area.hall"},
        ]
    )
    anomaly = {
        "series": "reading:sensor.hall",
        "entity": "sensor.hall",
        "start_time": START.isoformat(),
        "end_time": (START + timedelta(minutes=25)).isoformat(),
        "status": "open",
        "direction": "low",
        "peak_score": 9.5,
        "peak_time": START.isoformat(),
        "peak_observed": 19.0,
        "peak_expected": 21.0,
        "model": "baseline",
        "origin": "live",
    }
    anomaly["id"] = meta.insert_anomaly(anomaly)
    beliefs = Beliefs(events, meta, BUCKET, 28)
    yield events, meta, beliefs, Proposer(events, meta, beliefs, 7200), anomaly
    events.close()
    meta.close()


def by_title(beliefs, set_id):
    return {h["title"]: h for h in beliefs.describe(set_id)["hypotheses"]}


def test_candidates_are_weighted_by_time_and_topology(scene):
    *_, proposer, anomaly = scene
    found = proposer.candidates(anomaly)
    titles = [c.title for c in found]
    assert titles[0] == "binary_sensor.back_door is on"  # same room, minutes before
    assert set(titles) == {
        "binary_sensor.back_door is on",
        "switch.decoy is on",
        "Since the change on gateway: firmware updated to 4.1",
    }
    door, decoy = found[0], next(c for c in found if c.entity == "switch.decoy")
    assert door.weight > 1.9 * decoy.weight  # the decoy is nearer in time but unrelated
    assert door.lag_max_seconds == 600 and door.condition["kind"] == "state"


def test_statistical_proposals_are_tested_without_the_incident(scene):
    events, meta, beliefs, proposer, anomaly = scene
    outcome = proposer.propose_statistical(anomaly, NOW)
    assert outcome["considered"] == 3 and outcome["added"] == 3
    set_id = outcome["rival_set_id"]
    rs = beliefs.describe(set_id)
    hyps = by_title(beliefs, set_id)
    causes = [h for h in rs["hypotheses"] if h["kind"] == "cause"]

    # The candidates share one unit of prior, so each shrinks as more are scanned.
    assert np.isclose(sum(h["prior"] for h in causes), 1.0)
    assert all(h["source"] == "statistical" and h["direction"] == "decreases" for h in causes)

    # The lead-up and the anomaly itself are kept out of the test...
    assert rs["exclude"] == [{"since": (START - timedelta(hours=2)).isoformat(), "until": NOW.isoformat()}]
    assert rs["evidence"]["windows"] == HOURS - 2
    # ...and the door is still supported, because history shows the same thing.
    door = hyps["binary_sensor.back_door is on"]
    assert door["status"] == "supported" and door["posterior"] > 0.99
    assert hyps["switch.decoy is on"]["status"] == "refuted"
    # A one-off change has no history to be judged on yet.
    update = hyps["Since the change on gateway: firmware updated to 4.1"]
    assert "untestable" in rs["evidence"]["results"][str(update["id"])]

    # Investigating again reuses the set and adds nothing twice.
    again = proposer.propose_statistical(anomaly, NOW)
    assert again == {"rival_set_id": set_id, "considered": 3, "added": 0}
    assert len(beliefs.describe(set_id)["exclude"]) == 1


def proposal(**fields):
    base = dict.fromkeys(PROPOSAL_SCHEMA["properties"]["hypotheses"]["items"]["required"])
    return {**base, "title": "t", "rationale": "r", "lag_max_seconds": 0, "direction": "either", **fields}


def test_llm_proposals_are_compiled_grounded_or_kept_as_notes(scene):
    events, meta, beliefs, proposer, anomaly = scene
    set_id = proposer.propose_statistical(anomaly, NOW)["rival_set_id"]
    output = {
        "hypotheses": [
            proposal(
                title="Cold hall follows a roam burst",
                condition_kind="event",
                template_id=3,
                lag_max_seconds=900,
                direction="decreases",
                rationale="x" * 900,
            ),
            proposal(
                title="Outdoor cold snap", condition_kind="exceeds", series="reading:sensor.outdoor", below=0
            ),
            proposal(
                title="Window left open", condition_kind="state", entity="binary_sensor.window", state="on"
            ),
            proposal(
                title="Door again", condition_kind="state", entity="binary_sensor.back_door", state="on"
            ),
            proposal(title="Bad limit", condition_kind="exceeds", series="reading:sensor.hall"),
            proposal(title="Too early", condition_kind="after", time="2020-01-01T00:00:00Z"),
        ][:5],
        "notes": ["The thermostat schedule may differ at weekends."],
    }
    outcome = proposer.admit(set_id, anomaly, output, NOW)
    assert outcome == {"rival_set_id": set_id, "proposed": 5, "added": 1, "notes": 4}

    hyps = by_title(beliefs, set_id)
    roam = hyps["Cold hall follows a roam burst"]
    assert roam["source"] == "llm" and np.isclose(roam["prior"], 1 / 5)
    assert roam["condition"] == {"kind": "event", "template_id": 3}
    assert roam["lag_max_seconds"] == 900 and roam["direction"] == "decreases"
    assert len(roam["rationale"]) == 500 and roam["posterior"] is not None
    assert "Door again" not in hyps  # the same condition is already in the set

    notes = {n["text"]: n for n in beliefs.describe(set_id)["notes"]}
    assert "not_testable_because" not in notes["The thermostat schedule may differ at weekends."]
    assert "no series 'reading:sensor.outdoor'" in notes["Outdoor cold snap"]["not_testable_because"]
    assert "no entity 'binary_sensor.window'" in notes["Window left open"]["not_testable_because"]
    assert "above, below or both" in notes["Bad limit"]["not_testable_because"]


def test_context_describes_the_scene(scene):
    events, meta, beliefs, proposer, anomaly = scene
    set_id = proposer.propose_statistical(anomaly, NOW)["rival_set_id"]
    text = proposer.context(set_id, anomaly)
    for expected in (
        "series: reading:sensor.hall",
        "direction: low",
        "binary_sensor.back_door | unknown |  | 2",
        "relation: sensor.hall located_in area.hall",
        "reading:sensor.hall\n",
        "binary_sensor.back_door | on |",
        "| change | gateway | None | firmware updated to 4.1",
        "| log | ap.hall | 3 | client roamed",
        "<already_proposed>\nbinary_sensor.back_door is on",
    ):
        assert expected in text, expected
    assert len(text) < 6000


# Providers


def fake_cli(tmp_path, body: str) -> str:
    path = tmp_path / "claude"
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def test_claude_code_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-be-passed")
    record = tmp_path / "seen"
    script = (
        f'printf "%s\\n" "$@" > {record}; echo "key=${{ANTHROPIC_API_KEY:-unset}} cwd=$(pwd)" >> {record}; '
        f"cat >> {record}; "
        'echo \'{"type":"result","is_error":false,"result":"ok",'
        '"structured_output":{"hypotheses":[],"notes":["n"]}}\''
    )
    provider = llm.ClaudeCode(model="opus", binary=fake_cli(tmp_path, script))
    assert provider.complete("SYSTEM", "the prompt body", PROPOSAL_SCHEMA) == {
        "hypotheses": [],
        "notes": ["n"],
    }
    seen = record.read_text()
    args = seen.splitlines()
    for flag in (
        "--print",
        "--output-format",
        "--json-schema",
        "--safe-mode",
        "--no-session-persistence",
        "--tools",
    ):
        assert flag in args
    assert args[args.index("--system-prompt") + 1] == "SYSTEM"
    assert args[args.index("--tools") + 1] == "" and args[args.index("--model") + 1] == "opus"
    assert json.loads(args[args.index("--json-schema") + 1]) == PROPOSAL_SCHEMA
    assert "key=unset" in seen and "horae-llm-" in seen  # no API key, run in an empty directory
    assert seen.endswith("the prompt body")  # the prompt arrives on standard input

    failing = llm.ClaudeCode(
        binary=fake_cli(tmp_path, 'echo \'{"is_error":true,"result":"usage limit reached"}\'')
    )
    with pytest.raises(llm.LLMError, match="usage limit reached"):
        failing.complete("s", "p", {})
    garbled = llm.ClaudeCode(binary=fake_cli(tmp_path, "echo not logged in >&2; exit 1"))
    with pytest.raises(llm.LLMError, match="exited 1: not logged in"):
        garbled.complete("s", "p", {})
    with pytest.raises(llm.LLMError, match="not installed"):
        llm.ClaudeCode(binary=str(tmp_path / "missing")).complete("s", "p", {})
    slow = llm.ClaudeCode(binary=fake_cli(tmp_path, "sleep 5"), timeout=0.2)
    with pytest.raises(llm.LLMError, match="did not answer"):
        slow.complete("s", "p", {})


def test_ollama_provider():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        if seen["model"] == "missing":
            return httpx.Response(404, text="model not found")
        return httpx.Response(200, json={"message": {"content": '{"hypotheses": [], "notes": []}'}})

    provider = llm.Ollama("llama3.1", "http://gpu:11434/")
    provider._client = httpx.Client(transport=httpx.MockTransport(handler))
    assert provider.complete("SYS", "PROMPT", PROPOSAL_SCHEMA) == {"hypotheses": [], "notes": []}
    assert seen["format"] == PROPOSAL_SCHEMA and seen["stream"] is False
    assert [m["role"] for m in seen["messages"]] == ["system", "user"]
    provider.model = "missing"
    with pytest.raises(llm.LLMError, match="404"):
        provider.complete("s", "p", {})
    with pytest.raises(llm.LLMError, match="HORAE_LLM_MODEL"):
        llm.Ollama("")


class Scripted:
    name = "scripted"
    model = "test"

    def __init__(self, output=None, error=None):
        self.output, self.error, self.prompts = output, error, []

    def complete(self, system, prompt, schema):
        self.prompts.append(prompt)
        if self.error:
            raise llm.LLMError(self.error)
        return self.output


def test_rate_cap_and_build():
    limited = llm.Limited(Scripted({"ok": 1}), max_per_hour=2)
    assert limited.complete("s", "p", {}) == {"ok": 1}
    limited.complete("s", "p", {})
    with pytest.raises(llm.LLMError, match="limit of 2"):
        limited.complete("s", "p", {})
    assert limited.status()["calls_last_hour"] == 2
    failing = llm.Limited(Scripted(error="boom"), 5)
    with pytest.raises(llm.LLMError):
        failing.complete("s", "p", {})
    assert failing.status()["last_error"] == "boom"

    assert llm.build("", "", "", 6) is None
    assert llm.build("claude-code", "", "", 6).name == "claude-code"
    with pytest.raises(llm.LLMError, match="unknown LLM backend"):
        llm.build("gpt", "", "", 6)


def test_investigate_endpoint_with_llm(tmp_path):
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    start = now - timedelta(days=10)
    rng = np.random.default_rng(2)
    fan = rng.random(240) < 0.2
    events = []
    for h in range(240):
        t = start + timedelta(hours=h)
        if fan[h] != (fan[h - 1] if h else False):
            events.append(
                {
                    "time": t.isoformat(),
                    "source": "t",
                    "entity": "fan.attic",
                    "state": "on" if fan[h] else "off",
                }
            )
        for m in range(0, 60, 10):
            events.append(
                {
                    "time": (t + timedelta(minutes=m)).isoformat(),
                    "source": "t",
                    "entity": "sensor.power",
                    "value": float(300 + 150 * fan[h] + rng.normal(0, 10)),
                }
            )
    events.append(
        {
            "time": (now - timedelta(minutes=30)).isoformat(),
            "source": "t",
            "entity": "fan.attic",
            "state": "on",
        }
    )
    scripted = Scripted(
        {
            "hypotheses": [
                proposal(
                    title="Fan running",
                    condition_kind="state",
                    entity="fan.attic",
                    state="on",
                    direction="increases",
                ),
                proposal(
                    title="Power above 400",
                    condition_kind="exceeds",
                    series="reading:sensor.power",
                    above=400,
                ),
                proposal(
                    title="Fan idle",
                    condition_kind="state",
                    entity="fan.attic",
                    state="off",
                    direction="decreases",
                ),
            ],
            "notes": ["Check the tariff."],
        }
    )
    with TestClient(create_app(make_settings(tmp_path)), headers=AUTH) as c:
        rt = c.app.state.runtime
        c.post("/v1/backfill", json={"events": events})
        anomaly_id = rt.meta.insert_anomaly(
            {
                "series": "reading:sensor.power",
                "entity": "sensor.power",
                "start_time": (now - timedelta(minutes=20)).isoformat(),
                "end_time": now.isoformat(),
                "status": "open",
                "direction": "high",
                "peak_score": 12.0,
                "peak_time": (now - timedelta(minutes=20)).isoformat(),
                "model": "baseline",
                "origin": "live",
            }
        )
        assert c.get("/v1/health").json()["llm"] == {"backend": None, "error": None}
        first = c.post(f"/v1/anomalies/{anomaly_id}/investigate").json()
        assert first["added"] == 1 and first["llm"] == "not_configured"

        rt.llm = llm.Limited(scripted, 6)
        second = c.post(f"/v1/anomalies/{anomaly_id}/investigate").json()
        assert second["rival_set_id"] == first["rival_set_id"] and second["llm"] == "pending"
        deadline = time.time() + 10
        while time.time() < deadline:
            rs = c.get(f"/v1/rival-sets/{first['rival_set_id']}").json()
            if len(rs["notes"]) == 2:
                break
            time.sleep(0.05)
        titles = {h["title"]: h for h in rs["hypotheses"]}
        assert titles["Fan idle"]["source"] == "llm" and np.isclose(titles["Fan idle"]["prior"], 1 / 3)
        # A condition that is just the effect restated is turned away.
        assert "Power above 400" not in titles
        assert "Fan running" not in titles  # same condition as the statistical candidate
        # "Fan idle" and "fan.attic is on" describe one cause from two sides.
        # Whichever fits more sharply is supported; the other is never refuted.
        pair = [titles["fan.attic is on"]["status"], titles["Fan idle"]["status"]]
        assert "supported" in pair and "refuted" not in pair
        assert rs["notes"] == [
            {"source": "llm", "text": "Check the tariff."},
            {
                "source": "llm",
                "text": "Power above 400",
                "not_testable_because": "a condition cannot be a reading of the effect itself",
            },
        ]
        assert "<anomaly>" in scripted.prompts[0] and "fan.attic | on" in scripted.prompts[0]
        assert c.get("/v1/health").json()["llm"]["calls_last_hour"] == 1
        assert c.post("/v1/anomalies/999/investigate").status_code == 404


def test_unavailable_backend_does_not_stop_startup(tmp_path):
    settings = make_settings(tmp_path, llm_backend="ollama")  # no model named
    with TestClient(create_app(settings), headers=AUTH) as c:
        health = c.get("/v1/health").json()
        assert health["status"] == "ok" and "HORAE_LLM_MODEL" in health["llm"]["error"]


# A person's suggestion, in their own words


def test_a_suggestion_is_written_down_as_the_persons_hypotheses(scene):
    events, meta, beliefs, proposer, anomaly = scene
    set_id = proposer.propose_statistical(anomaly, NOW)["rival_set_id"]
    idea = "It gets cold at weekends, when the heating runs a different schedule."
    note = proposer.note_suggestion(set_id, idea)
    assert note == {"source": "user", "text": idea}

    prompt = proposer.suggestion_context(set_id, idea, NOW)
    assert "<anomaly>" in prompt and f"<person_suggestion>\n{idea}\n</person_suggestion>" in prompt
    assert "location: not given" in prompt

    output = {
        "hypotheses": [
            proposal(title="Weekends", condition_kind="calendar", weekdays=[5, 6], direction="decreases"),
            proposal(title="Short days", condition_kind="calendar", daylight_below=9),
            proposal(title="Weekend mornings", condition_kind="calendar", weekdays=[5, 6], hour_from=6),
            proposal(title="A fourth reading", condition_kind="calendar", months=[1]),
        ],
        "notes": ["A heating schedule entity would make this sharper."],
    }
    outcome = proposer.admit_suggestion(set_id, idea, output, NOW)
    assert outcome == {"rival_set_id": set_id, "proposed": 3, "added": 1, "notes": 3}

    weekends = by_title(beliefs, set_id)["Weekends"]
    assert weekends["source"] == "user" and np.isclose(weekends["prior"], 1 / 3)
    assert weekends["condition"] == {"kind": "calendar", "weekdays": [5, 6]}
    assert weekends["rationale"].startswith(f"Suggested by a person: “{idea}”. r")
    assert weekends["discovered_from"] is not None  # prompted by the anomaly, like its other candidates

    notes = {n["text"]: n for n in beliefs.describe(set_id)["notes"]}
    assert notes[idea]["source"] == "user"
    assert "HORAE_LATITUDE" in notes["Short days"]["not_testable_because"]
    assert "hour_from and hour_to" in notes["Weekend mornings"]["not_testable_because"]
    assert "A fourth reading" not in notes  # at most three readings of one idea


def test_a_suggestion_for_a_set_with_no_anomaly(scene):
    events, meta, beliefs, proposer, anomaly = scene
    set_id = beliefs.create_set(
        {
            "title": "Why is the hall cold?",
            "effect": {"kind": "series", "series": "reading:sensor.hall"},
            "since": T0,
            "window_seconds": 3600,
            "stratify": "time_of_day",
        },
        NOW,
    )
    beliefs.ctx.latitude, beliefs.ctx.longitude = 51.5, -0.13
    prompt = proposer.suggestion_context(set_id, "the sun on the window", NOW)
    assert "<effect>" in prompt and "series: reading:sensor.hall" in prompt
    assert "binary_sensor.back_door | unknown" in prompt  # in the same area as the effect
    assert "reading:sensor.hall" in prompt.split("<series>")[1]
    assert "location: latitude 51.5, longitude -0.13" in prompt
    output = {"hypotheses": [proposal(title="Sun up", condition_kind="calendar", sun="up")], "notes": []}
    proposer.admit_suggestion(set_id, "the sun on the window", output, NOW)
    sun = by_title(beliefs, set_id)["Sun up"]
    assert sun["condition"] == {"kind": "calendar", "sun": "up"} and sun["discovered_from"] is None


def test_suggestion_endpoint(tmp_path):
    scripted = Scripted(
        {
            "hypotheses": [proposal(title="Spring", condition_kind="calendar", months=[3, 4, 5])],
            "notes": [],
        }
    )
    with TestClient(create_app(make_settings(tmp_path)), headers=AUTH) as c:
        rt = c.app.state.runtime
        rs = c.post(
            "/v1/rival-sets",
            json={
                "title": "Birdsong",
                "effect": {"kind": "series", "series": "template:1"},
                "window_seconds": 3600,
            },
        ).json()
        url = f"/v1/rival-sets/{rs['id']}/suggestions"
        assert c.get("/v1/health").json()["calendar"] == {"day_length": False, "sun": False}
        first = c.post(url, json={"text": "more birds in spring"})
        assert first.status_code == 202
        assert first.json() == {
            "rival_set_id": rs["id"],
            "note": {"source": "user", "text": "more birds in spring"},
            "llm": "not_configured",
        }
        assert c.get(f"/v1/rival-sets/{rs['id']}").json()["notes"] == [
            {"source": "user", "text": "more birds in spring"}
        ]

        rt.llm = llm.Limited(scripted, 6)
        assert c.post(url, json={"text": "the birds sing in spring"}).json()["llm"] == "pending"
        deadline = time.time() + 10
        while time.time() < deadline:
            found = c.get(f"/v1/rival-sets/{rs['id']}").json()["hypotheses"]
            if any(h["title"] == "Spring" for h in found):
                break
            time.sleep(0.05)
        spring = next(h for h in found if h["title"] == "Spring")
        assert spring["source"] == "user" and spring["condition"]["months"] == [3, 4, 5]
        assert "<person_suggestion>\nthe birds sing in spring\n" in scripted.prompts[0]

        assert c.post("/v1/rival-sets/999/suggestions", json={"text": "hello"}).status_code == 404
        assert c.post(url, json={"text": ""}).status_code == 422
        assert c.post(url, json={"text": "x" * 1001}).status_code == 422


def test_llm_calendar_proposals_compile():
    since, now = T0, NOW
    fields = Proposer._compile(
        proposal(condition_kind="calendar", months=[4, 5], weekdays=None, sun="up", series="ignored"),
        set(),
        set(),
        since,
        now,
    )
    assert fields["condition"] == {"kind": "calendar", "months": [4, 5], "sun": "up"}
