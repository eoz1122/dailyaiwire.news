"""Safety contract: fail before constructing a client if isolation is missing."""
import os
from pathlib import Path

import pytest


def test_default_vector_store_is_disposable(tmp_path):
    import embedding_service as service

    assert Path(service.QDRANT_PATH) == tmp_path / "qdrant"
    assert not os.environ.get("QDRANT_URL")
    assert not os.environ.get("QDRANT_API_KEY")
    assert service._qdrant_client is None
    client = service.get_qdrant()
    assert Path(service.QDRANT_PATH).is_dir()
    assert client.count(service.AD_COLLECTION_NAME).count == 0


def test_reintroduced_remote_url_is_rejected_before_connection(monkeypatch):
    import embedding_service as service

    monkeypatch.setenv("QDRANT_URL", "https://vector-store.example.invalid")
    with pytest.raises(pytest.fail.Exception, match="outside the isolated"):
        service.get_qdrant()


def test_unexpected_local_path_is_not_even_created(tmp_path, monkeypatch):
    import embedding_service as service

    unexpected = tmp_path / "stand-in-for-project-store"
    monkeypatch.setattr(service, "QDRANT_PATH", str(unexpected))
    with pytest.raises(pytest.fail.Exception, match="outside the isolated"):
        service.get_qdrant()
    assert not unexpected.exists()
