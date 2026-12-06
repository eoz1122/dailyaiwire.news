"""Exercise real local vector operations without downloading an embedding model."""
import hashlib
import os
from pathlib import Path

import numpy as np
import pytest

import embedding_service as service


@pytest.fixture
def fake_embeddings(monkeypatch):
    class OfflineEncoder:
        def encode(self, texts, **_):
            def vector(text):
                data = hashlib.shake_256(text.encode()).digest(service.EMBEDDING_DIM)
                values = np.frombuffer(data, dtype=np.uint8).astype(np.float32) - 127.5
                return values / np.linalg.norm(values)

            return np.stack([vector(text) for text in texts])

    monkeypatch.setattr(service, "_model", OfflineEncoder())


def test_seeding_is_idempotent_and_stats_are_local(fake_embeddings):
    assert service.get_collection_stats()["ad_reference_vectors"] == 0
    count = len(service._AD_REFERENCE_TEXTS)
    assert count >= 30
    assert service.seed_ad_references() == service.seed_ad_references() == count
    stats = service.get_collection_stats()
    assert stats["ad_reference_vectors"] == count
    assert stats["total_vectors"] == 0


def test_scoring_uses_nearest_reference_and_threshold(fake_embeddings):
    service.seed_ad_references()
    assert service.score_ad_likelihood(service._AD_REFERENCE_TEXTS[0], "") == pytest.approx(1)
    assert service.score_ad_likelihood("Unrelated synthetic input", "") == 0


def test_scoring_failure_returns_zero(fake_embeddings, monkeypatch):
    service.seed_ad_references()

    def unavailable(*args, **kwargs):
        raise RuntimeError("synthetic encoder failure")

    monkeypatch.setattr(service, "embed_texts", unavailable)
    assert service.score_ad_likelihood("Offline example", "") == 0


def local_snapshot_path():
    location = os.environ.get("DAILYAIWIRE_TEST_BGE_PATH")
    if not location:
        if os.environ.get("CI", "").lower() == "true":
            pytest.fail("CI requires DAILYAIWIRE_TEST_BGE_PATH for the semantic ad tests")
        pytest.skip("Set DAILYAIWIRE_TEST_BGE_PATH to a local bge-large-en-v1.5 snapshot")
    path = Path(location)
    if not path.is_absolute() or not path.is_dir():
        pytest.fail("DAILYAIWIRE_TEST_BGE_PATH must be an existing absolute directory")
    return path


@pytest.fixture(scope="module")
def local_semantic_model():
    path = local_snapshot_path()
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(str(path), device="cpu", local_files_only=True, trust_remote_code=False)


@pytest.mark.parametrize("ci,outcome", [("true", pytest.fail.Exception), ("", pytest.skip.Exception)])
def test_missing_snapshot_policy(monkeypatch, ci, outcome):
    monkeypatch.setenv("CI", ci)
    monkeypatch.delenv("DAILYAIWIRE_TEST_BGE_PATH", raising=False)
    with pytest.raises(outcome, match="DAILYAIWIRE_TEST_BGE_PATH"):
        local_snapshot_path()


class TestAdLikelihoodScoring:
    """Validate score_ad_likelihood() catches promo content and passes legit news."""

    @pytest.fixture(autouse=True)
    def _seed(self, local_semantic_model, monkeypatch):
        monkeypatch.setattr(service, "_model", local_semantic_model)
        service.seed_ad_references()

    def test_obvious_ad_scores_high(self):
        """A single-product feature announcement should score >= 0.65."""
        from embedding_service import score_ad_likelihood
        score = score_ad_likelihood(
            "Truecaller's New Feature Lets You Protect Family From Scams",
            "Truecaller's new feature allows users to remotely protect family members from scam calls by acting as an admin.",
            "This feature addresses the growing problem of scam calls targeting vulnerable individuals."
        )
        assert score >= 0.65, f"Expected ad score >= 0.65 for obvious promo, got {score}"

    def test_download_cta_scores_high(self):
        """A download/signup push should score >= 0.65."""
        from embedding_service import score_ad_likelihood
        score = score_ad_likelihood(
            "New App Lets You Block Spam Calls for Free",
            "Download the app now and protect your family from unwanted calls with premium features.",
            "Available for free on iOS and Android with optional premium upgrade."
        )
        assert score >= 0.65, f"Expected ad score >= 0.65 for download CTA, got {score}"

    def test_legitimate_ai_news_scores_low(self):
        """Real AI industry news should score < 0.55."""
        from embedding_service import score_ad_likelihood
        score = score_ad_likelihood(
            "Western AI Models Struggle in Global South Agriculture",
            "Agricultural AI systems trained on Western data fail to account for crop varieties and farming practices in developing nations.",
            "The AI divide in agriculture threatens food security in regions that need it most."
        )
        assert score < 0.55, f"Expected ad score < 0.55 for legit news, got {score}"

    def test_policy_news_scores_low(self):
        """AI regulation news should not be flagged as ad."""
        from embedding_service import score_ad_likelihood
        score = score_ad_likelihood(
            "EU Passes Landmark AI Regulation Framework",
            "The European Parliament approved comprehensive AI regulation requiring transparency and risk assessment for high-stakes AI systems.",
            "This sets global precedent for how artificial intelligence will be governed."
        )
        assert score < 0.55, f"Expected ad score < 0.55 for policy news, got {score}"

    def test_acquisition_news_not_flagged(self):
        """Major acquisition news with company mentions should pass through."""
        from embedding_service import score_ad_likelihood
        score = score_ad_likelihood(
            "Microsoft Acquires AI Startup for $2.5 Billion",
            "Microsoft has acquired a leading AI infrastructure startup in its largest deal since the Activision merger.",
            "The acquisition signals growing competition for AI talent and computing resources."
        )
        assert score < 0.60, f"Expected ad score < 0.60 for acquisition news, got {score}"
