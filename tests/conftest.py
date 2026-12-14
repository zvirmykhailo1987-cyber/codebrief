# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
from __future__ import annotations

import shutil
import socket
from collections.abc import Iterator
from pathlib import Path

import pytest

from codebrief.indexer import index_repo
from codebrief.model import Graph
from codebrief.query import Engine
from codebrief.store import SQLiteStore

FIXTURES = Path(__file__).parent / "fixtures"
SHOP = FIXTURES / "shop"


@pytest.fixture(autouse=True)
def _testclient_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Starlette's TestClient sends ``Host: testserver``; the console only answers to names it knows."""
    monkeypatch.setenv("CODEBRIEF_ALLOWED_HOSTS", "testserver")


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    """A writable copy of the sample repository."""
    dst = tmp_path / "shop"
    shutil.copytree(SHOP, dst)
    return dst


@pytest.fixture
def store(tmp_path: Path) -> Iterator[SQLiteStore]:
    st = SQLiteStore(tmp_path / "cb.db")
    yield st
    st.close()


@pytest.fixture
def graph(shop: Path, store: SQLiteStore) -> Graph:
    index_repo(shop, store, "shop")
    return store.graph("shop")


@pytest.fixture
def engine(graph: Graph) -> Engine:
    return Engine(graph)


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, ...]]:
    """Any attempt to open a socket is recorded and refused."""
    attempts: list[tuple[object, ...]] = []

    class Guard(socket.socket):
        def __init__(self, *a: object, **k: object) -> None:
            attempts.append(("socket", a))
            raise OSError("network disabled in this test")

    def refuse(*a: object, **k: object) -> None:
        attempts.append(("connect", a))
        raise OSError("network disabled in this test")

    monkeypatch.setattr(socket, "socket", Guard)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    return attempts
