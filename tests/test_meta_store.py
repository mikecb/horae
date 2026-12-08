import threading

from horae.store.meta import MetaStore


def _read_once_in_a_new_thread(meta: MetaStore) -> None:
    t = threading.Thread(target=meta.list_entities)
    t.start()
    t.join()


def test_threads_that_come_and_go_do_not_each_keep_a_connection(tmp_path):
    # The API's worker threads retire when idle and new ones take their place.
    # A connection kept per thread held its files open until the process ran out.
    meta = MetaStore(tmp_path / "m.sqlite")
    for _ in range(50):
        _read_once_in_a_new_thread(meta)
    assert len(meta._readers) == 1
    meta.close()


def test_reads_at_once_get_a_connection_each_and_give_it_back(tmp_path):
    meta = MetaStore(tmp_path / "m.sqlite")
    meta.upsert_entities([{"id": "e1", "kind": "host"}])
    with meta._reading() as a, meta._reading() as b:
        assert a is not b
    assert len(meta._readers) == 2 and len(meta._idle) == 2
    assert [e["id"] for e in meta.list_entities()] == ["e1"]
    assert len(meta._readers) == 2
    meta.close()
