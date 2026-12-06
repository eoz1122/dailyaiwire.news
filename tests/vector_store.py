"""Pytest-only Qdrant boundary. Never initialize a remote or project store."""
from importlib.util import find_spec
from pathlib import Path

import pytest


@pytest.fixture
def vector_patch():
    # Don't change the lifetime of the monkeypatch fixture used by other tests.
    with pytest.MonkeyPatch.context() as patch:
        yield patch


@pytest.fixture(autouse=True)
def isolate_vector_store(vector_patch, tmp_path):
    import embedding_service as service

    path = str(tmp_path.resolve() / "qdrant")
    # Empty values also prevent load_dotenv() from reintroducing operator settings.
    vector_patch.setenv("QDRANT_URL", "")
    vector_patch.setenv("QDRANT_API_KEY", "")
    vector_patch.setattr(service, "QDRANT_PATH", path)
    vector_patch.setattr(service, "_qdrant_client", None)
    initialize = service.get_qdrant

    def isolated_store():
        # The initializer creates the directory before constructing the client.
        if service.QDRANT_PATH != path or Path(path).resolve() != Path(path):
            pytest.fail("Qdrant path outside the isolated test store")
        return initialize()

    vector_patch.setattr(service, "get_qdrant", isolated_store)
    if find_spec("qdrant_client") is None:
        yield
        return

    import qdrant_client

    construct = qdrant_client.QdrantClient
    opened = []

    def local_client(*args, **kwargs):
        if args or kwargs != {"path": path}:
            # pytest.fail is not swallowed by the service's local-store recovery.
            pytest.fail("Qdrant client outside the isolated test store")
        client = construct(path=path)
        opened.append(client)
        return client

    vector_patch.setattr(qdrant_client, "QdrantClient", local_client)
    try:
        yield
    finally:
        for client in opened:
            client.close()
