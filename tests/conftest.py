import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import pgserver  # noqa: E402

from engine.db import apply_schema, connect, truncate_all  # noqa: E402


@pytest.fixture(scope="session")
def server(tmp_path_factory):
    return pgserver.get_server(tmp_path_factory.mktemp("pgdata"))


@pytest.fixture(scope="session")
def dsn(server):
    return server.get_uri()


@pytest.fixture()
def conn(dsn):
    c = connect(dsn)
    apply_schema(c)
    truncate_all(c)
    yield c
    c.close()
