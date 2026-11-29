import pytest
from fastapi.testclient import TestClient

from horae.api import create_app
from horae.config import Settings

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def make_settings(tmp_path, **overrides):
    defaults = dict(
        data_dir=tmp_path,
        tokens=frozenset({TOKEN}),
        syslog_udp_port=0,
        syslog_tcp_port=0,
        detect_enabled=False,
    )
    return Settings(**{**defaults, **overrides})


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(make_settings(tmp_path)), headers=AUTH) as c:
        yield c
