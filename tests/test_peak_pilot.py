import sqlite3

import pytest

from services import peak_pilot as pilot


@pytest.fixture
def sidecar(tmp_path, monkeypatch):
    file = tmp_path / "pilot.sqlite3"
    monkeypatch.setattr(pilot, "FILE", file)
    return file


def test_only_same_value_unit_and_missing_bound():
    assert pilot.compare("Training is 7.5x faster", "Intro. Throughput rose by up to 7.5×. Other text.") == "Throughput rose by up to 7.5×."
    assert pilot.compare("54% faster", "We observed a maximum of 54 percent.") is not None
    for headline, source in [
        ("Up to 7.50x faster", "Up to 7.5x faster."),
        ("7.5% faster", "Up to 7.5x faster."),
        ("54% faster", "It was 54% faster."),
        ("5% faster", "It was up to 15% faster."),
        ("54 percentage points", "Up to 54 percent."),
        ("7x faster at peak", "Up to 7x faster."),
    ]:
        assert pilot.compare(headline, source) is None


def test_cap_counts_clean_missing_and_retries(sidecar):
    pilot.observe("old", "1% faster", "Up to 1%.")
    assert not sidecar.exists()
    pilot.start()
    with pytest.raises(FileExistsError):
        pilot.start()
    for i in range(110):
        pilot.observe(str(i), "54% faster" if i == 2 else "headline", "" if i == 1 else "Once. Up to 54%.")
        pilot.observe(str(i), "replacement", "irrelevant")
    state = pilot.report()
    assert state["count"] == 100
    assert state["missing"] == 1
    assert [(r["headline"], r["evidence"]) for r in state["flags"]] == [("54% faster", "Up to 54%.")]
    assert state["status"] == "complete"


def test_failed_capture_does_not_replace_missed_draft(sidecar):
    pilot.start()
    with sqlite3.connect(sidecar) as lock:
        lock.execute("begin immediate")
        pilot.observe("1", "headline", "Up to 25%.")
    pilot.observe("2", "headline", "source")
    assert pilot.report()["status"] == "incomplete"
    assert pilot.report()["count"] == 0


def test_complete_pilot_never_takes_write_lock_again(sidecar):
    pilot.start()
    for i in range(100):
        pilot.observe(str(i), "Headline", "Source.")
    with sqlite3.connect(sidecar) as lock:
        lock.execute("begin immediate")
        pilot.observe("extra", "54% faster", "Up to 54%.")
    assert pilot.report()["status"] == "complete"


def test_truncated_source_is_not_displayed_as_a_whole_sentence(sidecar, monkeypatch):
    monkeypatch.setattr(pilot, "SOURCE_LIMIT", 15)
    pilot.start()
    pilot.observe("a", "54% faster", "Up to 54% faster only on the small test.")
    assert pilot.report()["missing"] == 1
    assert not pilot.report()["flags"]


def test_admin_is_private(client):
    response = client.get("/admin/peak-claims")
    assert response.status_code in (302, 401, 403)
    assert_private(response)


def assert_private(response):
    policy = response.cache_control
    assert policy.private and policy.no_store and policy.max_age == 0
    assert not policy.public and policy.s_maxage is None
    assert "Cookie" in response.vary


def test_admin_evidence_is_escaped(sidecar, auth_client):
    pilot.start()
    pilot.observe("1", "<script>54% faster</script>", "Unrelated lead. <img> Up to 54%. unrelated tail.")
    page = auth_client.get("/admin/peak-claims")
    assert page.status_code == 200
    assert_private(page)
    assert b"Unrelated lead" not in page.data and b"unrelated tail" not in page.data
    assert b"&lt;script&gt;54% faster" in page.data and b"&lt;img&gt; Up to 54%." in page.data
    assert b"/admin/peak-claims" in auth_client.get("/admin/").data


@pytest.mark.parametrize(("source", "expected"), [
    ("Intro. throughput improved by up to 54%. later context.", "throughput improved by up to 54%."),
    ('“Intro.” “up to 54% faster.” afterword.', '“up to 54% faster.”'),
    ("Intro! über die Reihe: up to 54%. ça reste provisoire.", "über die Reihe: up to 54%."),
    ("序文。Up to 54% faster。後記。", "Up to 54% faster。"),
    ("Intro. U.S. chips ran up to 54% faster in v2.1. next.", "U.S. chips ran up to 54% faster in v2.1."),
    ("Intro. Acme Inc. said it achieved up to 54% faster. Later.", "Acme Inc. said it achieved up to 54% faster."),
    ("Intro. Dr. Kim reported up to 54% faster. Next.", "Dr. Kim reported up to 54% faster."),
    ("They spoke to Acme Inc. Throughput rose by up to 54%. Next.", "Throughput rose by up to 54%."),
    ("They spoke to Acme Inc. however, later tests reached up to 54%.", "however, later tests reached up to 54%."),
])
def test_evidence_is_one_source_sentence(source, expected):
    assert pilot.compare("54% faster", source) == expected


def test_ambiguous_company_boundary_does_not_emit_a_fragment():
    source = "Acme Inc. delivered up to 54% faster throughput. Next trial: up to 7x faster."
    assert pilot.compare("54% faster", source) is None
    assert pilot.compare("7x faster", source) == "Next trial: up to 7x faster."


@pytest.mark.parametrize("name", [
    "Acme Co. Ltd.", "Acme Co., Ltd.", "Acme Pvt. Ltd.", "Acme Pty. Limited",
    "Acme Co. Ltd. Corp.", "Acme Co.\u00a0Ltd.", "Acme Co. L.L.C.",
])
def test_complete_company_attribution(name):
    evidence = f"{name} reported up to 54% faster throughput."
    assert pilot.compare("54% faster", f"Intro. {evidence} Unrelated item.") == evidence


@pytest.mark.parametrize("lead", [
    "Acme Co. Holdings Ltd. delivered up to 54% faster.",
    "Acme Co. Regional Division reported up to 54% faster.",
    "Ltd. reported up to 54% faster.",
    "Acme Co.\nLtd. reported up to 54% faster.",
    "Acme Co. Ltd. delivered up to 54% faster.",
])
def test_uncertain_company_speaker_is_not_published_as_evidence(lead):
    source = f"{lead} Separate benchmark: up to 7x faster."
    assert pilot.compare("54% faster", source) is None
    assert pilot.compare("7x faster", source) == "Separate benchmark: up to 7x faster."


def test_undotted_legal_form_could_start_an_unrelated_sentence():
    assert pilot.compare("54% faster", "They contacted Acme Co. Limited tests found up to 54% faster throughput.") is None


def test_initials_in_company_name_do_not_lose_the_speaker():
    evidence = "J. P. Morgan & Co. Ltd. reported up to 54% faster throughput."
    assert pilot.compare("54% faster", "Intro. " + evidence) == evidence
