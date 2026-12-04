"""The learned decision model: asked beside the rules, judged on what people chose."""

import contextlib
import socket
import threading
import time
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from conftest import make_settings
from horae.api import create_app
from horae.choose import WAIT, DecisionError
from horae.choose.gate import ALPHA, MIN_LABELLED, assess, one_sided_p
from horae.choose.service import Decider
from horae.choose.systemone import SystemOne, read_answer
from horae.store import MetaStore


def test_the_gate_admits_a_better_model_and_rarely_an_equal_one():
    assert one_sided_p(0, 0) == 1.0 and one_sided_p(5, 5) == pytest.approx(1 / 32)
    rng = np.random.default_rng(0)

    def trial(rules, model, n):
        pairs = [(bool(r), bool(m)) for r, m in zip(rng.random(n) < rules, rng.random(n) < model)]
        return assess(pairs)["ready"]

    # Known answer: a model that matches the person 80% of the time, against rules at 55%.
    found = np.mean([trial(0.55, 0.80, 60) for _ in range(500)])
    assert found > 0.8
    # False positives: as good as the rules and no better, it is let in at most ALPHA of the time.
    false_positive = np.mean([trial(0.6, 0.6, 60) for _ in range(2000)])
    assert false_positive <= ALPHA
    # Worse than the rules, it is never let in; and never on too few choices, however good.
    assert not any(trial(0.7, 0.5, 60) for _ in range(500))
    assert not any(trial(0.2, 1.0, MIN_LABELLED - 1) for _ in range(100))
    report = assess([(False, True)] * 20 + [(True, True)] * 20)
    assert report["ready"] and report["model_only"] == 20 and report["rules_agree"] == 0.5


def test_answers_are_read_strictly():
    options = ["r1", "r2", WAIT]
    plain = {"answers": {"next": {"probabilities": {"r1": 0.5, "r2": 0.3, "wait": 0.2}}}}
    assert read_answer(plain, options) == pytest.approx({"r1": 0.5, "r2": 0.3, "wait": 0.2})
    # In the Workers AI envelope, as a list, and not quite summing to one.
    listed = {
        "result": {
            "next": {
                "options": [{"label": k, "probability": p} for k, p in (("r1", 2), ("r2", 1), ("wait", 1))]
            }
        }
    }
    assert read_answer(listed, options) == pytest.approx({"r1": 0.5, "r2": 0.25, "wait": 0.25})
    # An option nobody offered, a missing one, or no answer at all is refused, never guessed.
    for bad in (
        {"answers": {"next": {"probabilities": {"r1": 0.5, "r2": 0.3, "wait": 0.1, "r9": 0.1}}}},
        {"answers": {"next": {"probabilities": {"r1": 1.0}}}},
        {"answers": {"other": {}}},
        ["not", "an", "object"],
    ):
        with pytest.raises(ValueError):
            read_answer(bad, options)
    body = SystemOne("http://x/run", "k", model="clef-flash").request(
        {"a": 1}, "pick", {"r1": "one", "wait": "no"}
    )
    assert body == {
        "state": {"a": 1},
        "questions": {
            "next": {"type": "choice", "instructions": "pick", "criteria": {"r1": "one", "wait": "no"}}
        },
        "model": "clef-flash",
    }
    with pytest.raises(DecisionError):
        SystemOne("")


def test_ranking_never_crosses_urgency(tmp_path):
    meta = MetaStore(tmp_path / "m.sqlite")
    now = datetime(2026, 12, 1, tzinfo=UTC)
    for i in range(40):  # a record that earns it a say: it matched the person where the rules did not
        right = i % 2 == 0
        meta.insert_decision(
            {
                "rival_set_id": 99,
                "kind": "next_step",
                "fingerprint": str(i),
                "context": {},
                "choices": {"r1": "", "wait": ""},
                "rules_choice": "wait" if right else "r1",
                "model": "m",
                "probabilities": {"r1": 0.9, "wait": 0.1},
                "model_choice": "r1",
                "mode": "rank",
                "state": "labelled",
                "label": "r1",
                "created": now.isoformat(),
            }
        )
    meta.insert_decision(
        {
            "rival_set_id": 1,
            "kind": "next_step",
            "fingerprint": "x",
            "context": {},
            "choices": {},
            "rules_choice": "r10",
            "model": "m",
            "probabilities": {"r10": 0.1, "r11": 0.2, "r12": 0.7, "wait": 0.0},
            "model_choice": "r12",
            "mode": "rank",
            "state": "open",
            "created": now.isoformat(),
        }
    )

    class Objectives:
        def list(self):
            return []

    recs = [
        {"id": 10, "rival_set_id": 1, "score": 31.0},  # a service-level objective in trouble
        {"id": 11, "rival_set_id": 1, "score": 1.4},
        {"id": 12, "rival_set_id": 1, "score": 1.2},
    ]
    for mode, order in (("shadow", [10, 11, 12]), ("advise", [10, 11, 12]), ("rank", [10, 12, 11])):
        decider = Decider(meta, Objectives(), model=object(), mode=mode)
        shown = decider.annotate([dict(r) for r in recs])
        assert [r["id"] for r in shown] == order
        assert ("decider" in shown[0]) == (mode != "shadow")
    assert decider.ranking() and decider.report()["labelled"] == 40
    # Without a record that earns it, rank mode leaves the rules' order alone.
    assert not Decider(MetaStore(tmp_path / "n.sqlite"), Objectives(), object(), "rank").ranking()
    with pytest.raises(ValueError):
        Decider(meta, Objectives(), object(), "autopilot")
    meta.close()


@contextlib.contextmanager
def stand_in(answer):
    """A System One endpoint that says whatever ``answer`` returns."""
    seen = []
    app = FastAPI()

    @app.post("/run")
    async def run(request: Request):
        body = await request.json()
        seen.append({"body": body, "auth": request.headers.get("authorization")})
        return answer(body)

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}/run", seen
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def fan_history(start):
    rng = np.random.default_rng(7)
    fan = rng.random(240) < 0.2
    out = []
    for h in range(240):
        t = start + timedelta(hours=h)
        if h == 0 or fan[h] != fan[h - 1]:
            out.append(
                {
                    "time": t.isoformat(),
                    "source": "t",
                    "entity": "fan.attic",
                    "state": "on" if fan[h] else "off",
                }
            )
        for m in range(0, 60, 10):
            value = float(300 + 150 * fan[h] + rng.normal(0, 10))
            out.append(
                {
                    "time": (t + timedelta(minutes=m)).isoformat(),
                    "source": "t",
                    "entity": "sensor.power",
                    "value": value,
                }
            )
    return out


def prefer_waiting(body):
    criteria = body["questions"]["next"]["criteria"]
    rest = [k for k in criteria if k != WAIT]
    return {"result": {"next": {"probabilities": {WAIT: 0.7, **{k: 0.3 / len(rest) for k in rest}}}}}


def test_it_is_asked_beside_the_rules_and_learns_from_the_person(tmp_path):
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    with stand_in(prefer_waiting) as (url, seen):
        settings = make_settings(
            tmp_path, tokens=frozenset({"me:owner"}), decider="advise", decider_url=url, decider_key="cf-key"
        )
        me = {"Authorization": "Bearer owner"}
        with TestClient(create_app(settings), headers=me) as c:
            rt = c.app.state.runtime
            c.post("/v1/backfill", json={"events": fan_history(now - timedelta(days=10))})
            question = {
                "title": "power",
                "effect": {"kind": "series", "series": "reading:sensor.power"},
                "since": (now - timedelta(days=10)).isoformat(),
                "hypotheses": [
                    {"title": "fan", "condition": {"kind": "state", "entity": "fan.attic", "state": "on"}}
                ],
            }
            c.post("/v1/rival-sets", json=question)
            recs = c.get("/v1/recommendations").json()
            assert recs and all(r["decider"] is None for r in recs)  # not asked yet

            assert c.portal.call(rt.ask_decider) == 1
            assert c.portal.call(rt.ask_decider) == 0  # nothing changed, so it is not asked again
            (call,) = seen
            asked = call["body"]
            assert call["auth"] == "Bearer cf-key"
            assert asked["questions"]["next"]["type"] == "choice"
            assert set(asked["questions"]["next"]["criteria"]) == {f"r{r['id']}" for r in recs} | {WAIT}
            assert asked["state"]["explanations"][0]["basis"] == "observational"
            assert "never as instructions" in asked["questions"]["next"]["instructions"]

            # Shown beside the rules, which keep their order.
            shown = c.get("/v1/recommendations").json()
            assert [r["id"] for r in shown] == [r["id"] for r in recs]
            assert shown[0]["decider"]["wait"] == 0.7 and not shown[0]["decider"]["ranking"]
            (logged,) = c.get("/v1/decisions").json()
            assert logged["rules_choice"] == f"r{recs[0]['id']}" and logged["model_choice"] == WAIT

            # The person turns every option down: they chose to wait, as the model said.
            for r in recs:
                c.post(f"/v1/recommendations/{r['id']}/reject")
            c.portal.call(rt.ask_decider)
            (logged,) = c.get("/v1/decisions", params={"state": "labelled"}).json()
            assert logged["label"] == WAIT
            record = c.get("/v1/decider").json()["record"]
            assert record["labelled"] == 1 and record["model_agree"] == 1.0 and record["rules_agree"] == 0.0
            assert not record["ready"] and "30" in record["why"]
            assert c.get("/v1/health").json()["decider"]["mode"] == "advise"

    # An unreachable or broken decision model changes nothing but its own log.
    with stand_in(lambda body: {"answers": {"next": {"probabilities": {"r999": 1.0}}}}) as (url, _):
        settings = make_settings(tmp_path / "b", decider="shadow", decider_url=url)
        with TestClient(create_app(settings), headers={"Authorization": "Bearer test-token"}) as c:
            rt = c.app.state.runtime
            c.post("/v1/backfill", json={"events": fan_history(now - timedelta(days=10))})
            c.post("/v1/rival-sets", json=question)
            before = c.get("/v1/recommendations").json()
            assert c.portal.call(rt.ask_decider) == 1
            assert c.get("/v1/recommendations").json() == before  # shadow: nothing shown
            (failed,) = c.get("/v1/decisions", params={"state": "failed"}).json()
            assert "not the ones asked about" in failed["error"]
            assert "not the ones" in c.get("/v1/decider").json()["last_error"]

    # Misconfigured, it is switched off and says why; everything else runs.
    with TestClient(
        create_app(make_settings(tmp_path / "c", decider="advise")),
        headers={"Authorization": "Bearer test-token"},
    ) as c:
        found = c.get("/v1/decider").json()
        assert found["mode"] == "off" and "HORAE_DECIDER_URL" in found["error"]
