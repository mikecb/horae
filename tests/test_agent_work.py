"""What the built-in LLM did: the run each call leaves, the `agent-work` feed,
and the earlier decisions it is shown (AGENTS-CONVENTION in mikecb/pallas;
tests/agentcheck.py is a copy of its conformance kit)."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

import agentcheck
from conftest import AUTH, make_settings
from horae import agentwork, feeds, llm, place
from horae.api import create_app
from horae.store import MetaStore
from test_feeds import Standing
from test_place import Scripted, site
from test_propose import Scripted as Answering
from test_propose import fake_cli

NOW = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def meta(tmp_path):
    store = MetaStore(tmp_path / "m.sqlite")
    yield store
    store.close()


def hypothesis(meta, title, source="llm", status="testing", set_id=1):
    at = NOW.isoformat()
    return meta._insert(
        "hypotheses",
        {
            "rival_set_id": set_id,
            "kind": "cause",
            "title": title,
            "source": source,
            "status": status,
            "registered_at": at,
            "updated": at,
        },
    )


def records(meta, feed=agentwork.FEED):
    return {x["record"]["id"]: x["record"] for x in feeds.snapshot(meta, feed)[:-1]}


def test_a_provider_reports_what_a_call_used(tmp_path):
    script = (
        'cat > /dev/null; echo \'{"type":"result","is_error":false,"structured_output":{"ok":1},'
        '"num_turns":1,"total_cost_usd":0.0123,"modelUsage":{"claude-opus-5-6":{}},'
        '"usage":{"input_tokens":900,"output_tokens":120,"cache_read_input_tokens":40}}\''
    )
    answer, told = llm.ClaudeCode(binary=fake_cli(tmp_path, script)).ask("s", "p", {})
    assert answer == {"ok": 1}
    assert told == {
        "usage": {
            "requests": 1,
            "input_tokens": 900,
            "output_tokens": 120,
            "cache_read_input_tokens": 40,
            "cache_creation_input_tokens": None,  # not reported is not zero
        },
        "model": "claude-opus-5-6",
        "cost_usd": 0.0123,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = {"message": {"content": "{}"}, "prompt_eval_count": 50, "eval_count": 7}
        return httpx.Response(200, json=body)

    local = llm.Ollama("llama3.1")
    local._client = httpx.Client(transport=httpx.MockTransport(handler))
    assert local.ask("s", "p", {})[1]["usage"] == {
        "requests": 1,
        "input_tokens": 50,
        "output_tokens": 7,
        "cache_read_input_tokens": None,
        "cache_creation_input_tokens": None,
    }

    # A provider that only has `complete` reports nothing, and the hour's
    # limit is an error of its own: no call was made.
    limited = llm.Limited(Answering({"signals": []}), 1)
    assert limited.ask("s", "{}", {}) == ({"signals": []}, {})
    with pytest.raises(llm.LLMLimit):
        limited.ask("s", "{}", {})


def test_the_digest_is_of_the_instructions_and_no_tools():
    import hashlib

    told = place.PLACE_PROMPT + "\n\x00"  # AGENTS-CONVENTION 2, with no tool names
    assert (
        agentwork.prompt_digest(place.PLACE_PROMPT) == "sha256:" + hashlib.sha256(told.encode()).hexdigest()
    )
    assert agentwork.prompt_digest("a") != agentwork.prompt_digest("b")


def test_hypotheses_are_proposals_the_tests_decide(meta):
    pub = feeds.Publisher(meta, Standing(), "main", detecting=False)
    run_id = meta.add_llm_run(
        agentwork.run("causes", "completed", "anthropic", "claude-opus-5-6", "SYS", NOW, NOW, subject="set_1")
    )
    meta.add_llm_run(agentwork.run("causes", "failed", "anthropic", None, "SYS", NOW, NOW))
    first = hypothesis(meta, "The fan was idle")
    second = hypothesis(meta, "A door was open")
    stray = hypothesis(meta, "From before runs were kept")
    hypothesis(meta, "A person's own", source="user")
    hypothesis(meta, "A statistical one", source="statistical")
    meta.set_llm_run_made(run_id, [first, second])

    pub.publish(NOW)
    seen = records(meta)
    assert set(seen) == {"run_1", "run_2", f"hyp_{first}", f"hyp_{second}", f"hyp_{stray}"}
    assert seen["run_1"] | {"usage": None} == seen["run_1"] and seen["run_2"]["state"] == "failed"
    assert seen["run_1"]["prompt"] == agentwork.prompt_digest("SYS")
    change = seen[f"hyp_{first}"]
    assert (change["role"], change["job"], change["tier"], change["state"]) == (
        "causes",
        "run_1",
        "proposal",
        "open",
    )
    assert seen[f"hyp_{stray}"]["job"] is None
    assert agentwork.earlier_decisions(meta, "causes") == []
    assert pub.publish(NOW + timedelta(minutes=1)) == 0  # nothing moved, nothing said

    # The tests decide: supported is accepted, refuted rejected, by the service.
    meta._update("hypotheses", first, {"status": "supported"})
    pub.publish(NOW + timedelta(hours=1))
    meta._update("hypotheses", second, {"status": "refuted"})
    meta._update("hypotheses", stray, {"status": "stale"})
    pub.publish(NOW + timedelta(hours=2))
    assert pub.publish(NOW + timedelta(hours=3)) == 0  # a decision keeps its time
    seen = records(meta)
    assert (seen[f"hyp_{first}"]["state"], seen[f"hyp_{first}"]["decided_by"]) == ("accepted", "service")
    assert seen[f"hyp_{first}"]["decided_at"] == feeds.stamp(NOW + timedelta(hours=1))
    assert seen[f"hyp_{stray}"]["state"] == "expired"

    earlier = agentwork.earlier_decisions(meta, "causes")
    assert agentcheck.check_earlier_decisions({"earlier_decisions": earlier}) == []
    assert [(d["id"], d["state"], d["untrusted_title"]) for d in earlier] == [
        (f"hyp_{second}", "rejected", "A door was open"),
        (f"hyp_{first}", "accepted", "The fan was idle"),
    ]
    assert earlier[0]["what"] == {"rival_set": 1, "standing": "refuted"}
    assert agentwork.earlier_decisions(meta, "placing") == []

    # A fresh publisher picks up from the store, and repeats nothing.
    assert feeds.Publisher(meta, Standing(), "main", detecting=False).publish(NOW + timedelta(hours=4)) == 0
    # No more than a handful, newest first.
    for n in range(8):
        hypothesis(meta, f"more {n}", status="refuted")
    pub.publish(NOW + timedelta(hours=5))
    assert len(agentwork.earlier_decisions(meta, "causes")) == agentwork.EARLIER


def test_placing_leaves_a_run_changes_and_earlier_decisions(tmp_path):
    def answer(asked):
        said = {"reading:sensor.share_index": "none", "reading:sensor.library_size": "fill"}
        return {
            "signals": [
                {"series": s["series"], "behaviour": said[s["series"]], "reason": "Because."}
                for s in asked["signals"]
            ]
        }

    with TestClient(create_app(make_settings(tmp_path)), headers=AUTH) as c:
        rt = c.app.state.runtime
        site(rt.events)
        c.portal.call(rt.place, NOW)
        rt.llm = Scripted(answer)
        assert c.portal.call(rt.propose_roles, NOW) == {"asked": 2, "proposed": 2, "placed": 1}
        # Shown before it proposes: nothing decided is an empty list, not left out.
        _, told, _ = rt.llm.asked[0]
        assert agentcheck.check_earlier_decisions(told) == [] and told["earlier_decisions"] == []
        assert "earlier_decisions" in place.PLACE_PROMPT

        c.portal.call(rt.write, rt.feeds.publish, NOW)
        seen = records(rt.meta)
        job = seen["run_1"]
        assert (job["role"], job["state"], job["prompt"]) == (
            "placing",
            "completed",
            agentwork.prompt_digest(place.PLACE_PROMPT),
        )
        assert job["usage"] is None  # this provider reported none: absent, never zero
        index = seen[agentwork.series_id("reading:sensor.share_index")]
        library = seen[agentwork.series_id("reading:sensor.library_size")]
        # "none" is taken on the LLM's word; a fill waits for the history.
        assert (index["tier"], index["state"], index["undone"], index["job"]) == (
            "auto",
            "applied",
            False,
            "run_1",
        )
        assert (library["tier"], library["state"], library["decided_at"]) == ("proposal", "open", None)
        # Nothing names a series: an id can hold a device's or a person's name.
        assert "sensor." not in json.dumps(feeds.snapshot(rt.meta, agentwork.FEED))

        # A person says otherwise: the applied change is undone, by a person,
        # and the next batch is shown it.
        say = {"behaviour": "envelope", "note": "we do care"}
        assert c.put("/v1/roles/reading:sensor.share_index", json=say).status_code == 200
        c.portal.call(rt.write, rt.feeds.publish, NOW + timedelta(hours=1))
        index = records(rt.meta)[agentwork.series_id("reading:sensor.share_index")]
        assert (index["state"], index["undone"], index["decided_by"]) == ("applied", True, "person")
        earlier = agentwork.earlier_decisions(rt.meta, "placing")
        assert agentcheck.check_earlier_decisions({"earlier_decisions": earlier}) == []
        assert earlier == [
            {
                "id": index["id"],
                "change": "role",
                "state": "rejected",
                "decided_at": feeds.stamp(NOW + timedelta(hours=1)),
                "decided_by": "person",
                "what": {"series": "reading:sensor.share_index", "proposed": "none", "placed": "envelope"},
                "untrusted_reason": "we do care",
            }
        ]

        # A call that fails is kept as a failed run; one the limit refused is not a run.
        rt.llm = llm.Limited(BrokenLLM(), 1)
        with pytest.raises(llm.LLMError):
            c.portal.call(rt._ask, "causes", "SYS", "p", {})
        with pytest.raises(llm.LLMLimit):
            c.portal.call(rt._ask, "causes", "SYS", "p", {})
        assert [(r["role"], r["state"]) for r in rt.meta.list_llm_runs()] == [
            ("placing", "completed"),
            ("causes", "failed"),
        ]

        # The feed keeps the family's conventions, for a reader of this site.
        c.portal.call(rt.write, rt.feeds.publish, NOW + timedelta(hours=2))

        def get(path, query, client=c):
            got = client.get(path, params=query)
            return got.status_code, got.text

        nobody = TestClient(c.app)  # the same running app, with no token
        assert agentcheck.check_feed(get, anonymous=lambda p, q: get(p, q, nobody)) == []


class BrokenLLM:
    name = "broken"
    model = "test"

    def complete(self, system, prompt, schema):
        raise llm.LLMError("no answer")
