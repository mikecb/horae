import asyncio
import contextlib
import json
import socket
import threading
import time
from datetime import UTC, datetime, timedelta

import httpx
import uvicorn

from conftest import AUTH, make_settings
from horae import stream
from horae.api import create_app
from horae.store import MetaStore
from horae.stream import Broker


def parse(chunk: str) -> dict:
    fields = dict(line.split(": ", 1) for line in chunk.strip().split("\n"))
    return {"id": int(fields["id"]), "event": fields["event"], "data": json.loads(fields["data"])}


def test_broker_delivers_in_order_to_every_subscriber():
    async def run():
        broker = Broker()
        broker.attach(asyncio.get_running_loop())
        a, b = broker.subscribe({"version": "x"}), broker.subscribe({})
        assert parse(await anext(a)) == {"id": 0, "event": "hello", "data": {"version": "x"}}
        await anext(b)
        assert broker.subscribers == 2
        # Published from another thread, as the store does.
        thread = threading.Thread(
            target=lambda: [broker.publish("thing.changed", {"n": i}) for i in range(3)]
        )
        thread.start()
        thread.join()
        got_a = [parse(await anext(a)) for _ in range(3)]
        got_b = [parse(await anext(b)) for _ in range(3)]
        assert got_a == got_b == [{"id": i + 1, "event": "thing.changed", "data": {"n": i}} for i in range(3)]
        await a.aclose()
        assert broker.subscribers == 1
        broker.close()
        assert [x async for x in b] == []  # closing ends the stream
        assert broker.subscribers == 0 and broker.published == 3

    asyncio.run(run())


def test_slow_client_is_told_to_resync(monkeypatch):
    monkeypatch.setattr(stream, "QUEUE_SIZE", 4)

    async def run():
        broker = Broker()
        broker.attach(asyncio.get_running_loop())
        sub = broker.subscribe({})
        await anext(sub)
        for i in range(6):
            broker.publish("e", {"n": i})
        await asyncio.sleep(0.01)
        events = [parse(await anext(sub))["event"] for _ in range(2)]
        # Four fit, the fifth overflowed: everything queued was replaced by resync.
        assert events == ["resync", "e"]
        await sub.aclose()

    asyncio.run(run())


def test_keep_alive_and_no_loop(monkeypatch):
    monkeypatch.setattr(stream, "KEEP_ALIVE", 0.05)
    Broker().publish("ignored", {})  # before any loop is attached: nothing to do, no error

    async def run():
        broker = Broker()
        broker.attach(asyncio.get_running_loop())
        sub = broker.subscribe({})
        await anext(sub)
        assert await anext(sub) == ": keep-alive\n\n"
        await sub.aclose()

    asyncio.run(run())


def test_store_emits_only_what_is_news(tmp_path):
    meta = MetaStore(tmp_path / "m.sqlite")
    seen = []
    meta.listener = lambda event, data: seen.append((event, data))
    row = {"series": "reading:x", "start_time": "a", "end_time": "b", "status": "open", "direction": "high",
           "peak_score": 5.0, "peak_time": "a", "model": "baseline"}  # fmt: skip
    live = meta.insert_anomaly({**row, "origin": "live"})
    meta.insert_anomaly({**row, "origin": "replay"})  # history replayed is not news
    meta.update_anomaly(live, {"status": "open", "end_time": "c"})  # still running
    meta.update_anomaly(live, {"status": "closed"})
    rec = meta.insert_recommendation(
        {"rival_set_id": 1, "kind": "test", "title": "t", "reason": "r", "score": 1.0}
    )
    meta.update_recommendation(rec, {"score": 2.0})  # figures refreshed
    meta.update_recommendation(rec, {"status": "accepted"})
    meta.insert_evidence(1, {"x": 1})
    meta.set_value("scored_until", "5")
    meta.set_value("actions_halted", "1")
    meta.set_value("actions_halted", "0")
    assert [e for e, _ in seen] == [
        "anomaly.opened", "anomaly.closed", "recommendation.opened", "recommendation.accepted",
        "rival_set.tested", "actions.halted", "actions.resumed",
    ]  # fmt: skip
    assert seen[0][1] == {"anomaly_id": live, "series": "reading:x"}
    meta.close()


def test_stream_from_a_running_server(tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    settings = make_settings(tmp_path, actions="approve")
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(settings),
            host="127.0.0.1",
            port=port,
            log_level="warning",
            timeout_graceful_shutdown=2,
        )  # fmt: skip
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    try:
        assert httpx.get(f"{base}/v1/stream").status_code == 401
        events: list[dict] = []
        connected = threading.Event()

        def listen():
            # When the server stops it drops the connection, which is how a
            # stream client learns to reconnect.
            with (
                contextlib.suppress(httpx.RemoteProtocolError),
                httpx.stream("GET", f"{base}/v1/stream", headers=AUTH, timeout=None) as r,
            ):
                assert r.headers["content-type"].startswith("text/event-stream")
                assert r.headers["cache-control"] == "no-cache"
                chunk = ""
                for line in r.iter_lines():
                    if line:
                        chunk += line + "\n"
                    elif chunk:
                        events.append(parse(chunk))
                        chunk = ""
                        connected.set()

        listener = threading.Thread(target=listen, daemon=True)
        listener.start()
        assert connected.wait(5)
        assert events[0]["event"] == "hello"
        assert httpx.get(f"{base}/v1/health", headers=AUTH).json()["stream"]["clients"] == 1

        # Something a client would want to hear about: a rival set is created and tested.
        now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        readings = [
            {"time": (now - timedelta(minutes=10 * i)).isoformat(), "source": "t", "entity": "sensor.p",
             "value": 300.0 + i % 7}
            for i in range(1, 400)
        ]  # fmt: skip
        httpx.post(f"{base}/v1/backfill", headers=AUTH, json={"events": readings})
        made = httpx.post(f"{base}/v1/rival-sets", headers=AUTH, json={
            "title": "p", "effect": {"kind": "series", "series": "reading:sensor.p"},
            "since": (now - timedelta(days=2)).isoformat(),
        })  # fmt: skip
        assert made.status_code == 201
        httpx.post(f"{base}/v1/actions/halt", headers=AUTH)
        deadline = time.time() + 5
        while len(events) < 3 and time.time() < deadline:
            time.sleep(0.05)
        assert [e["event"] for e in events[1:]] == ["rival_set.tested", "actions.halted"]
        assert events[1]["data"] == {"rival_set_id": made.json()["id"]}
        assert [e["id"] for e in events] == [0, 1, 2]
    finally:
        # Shutting down must not hang on the open stream.
        server.should_exit = True
        thread.join(timeout=10)
    assert not thread.is_alive()
