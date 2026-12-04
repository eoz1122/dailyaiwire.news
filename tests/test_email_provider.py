import json

import pytest


def test_default_brevo_does_not_use_a_resend_key(monkeypatch):
    from services import email_provider

    monkeypatch.delenv("DAILYAIWIRE_EMAIL_PROVIDER", raising=False)
    provider = email_provider.dailyaiwire_provider()
    assert provider == "brevo"
    assert not email_provider.provider_is_configured(provider, resend_api_key="unused")
    monkeypatch.setattr(email_provider.requests, "post", lambda *a, **kw: pytest.fail("unexpected HTTP call"))
    with pytest.raises(RuntimeError, match="BREVO_API_KEY"):
        email_provider.send_email({}, provider=provider, resend_api_key="unused")


def test_brevo_payload_maps_existing_email_fields_without_copying_standard_headers():
    from services.email_provider import build_brevo_payload

    payload = build_brevo_payload(
        {
            "from": "DailyAIWire <briefing@dailyaiwire.news>",
            "to": ["reader@example.com"],
            "bcc": ["admin@dailyaiwire.news"],
            "reply_to": "support@dailyaiwire.news",
            "subject": "Weekly briefing",
            "html": "<p>Hello</p>",
            "headers": {
                "List-Unsubscribe": "<https://dailyaiwire.news/unsubscribe>",
                "X-Campaign": "weekly",
            },
        },
        idempotency_key="newsletter-1-reader",
    )

    assert payload["sender"] == {
        "name": "DailyAIWire",
        "email": "briefing@dailyaiwire.news",
    }
    assert payload["to"] == [{"email": "reader@example.com"}]
    assert payload["bcc"] == [{"email": "admin@dailyaiwire.news"}]
    assert payload["replyTo"] == {"email": "support@dailyaiwire.news"}
    assert payload["subject"] == "Weekly briefing"
    assert payload["htmlContent"] == "<p>Hello</p>"
    assert payload["headers"] == {
        "X-Campaign": "weekly",
        "idempotencyKey": "newsletter-1-reader",
    }
    assert "List-Unsubscribe" not in payload["headers"]


def test_brevo_send_uses_api_key_and_returns_brevo_response(monkeypatch):
    from services import email_provider

    captured = {}

    class FakeResponse:
        status_code = 201
        text = '{"messageId":"brevo-message-1"}'

        @staticmethod
        def json():
            return {"messageId": "brevo-message-1"}

    def fake_post(url, *, headers, json, timeout):
        captured.update(url=url, headers=headers, payload=json, timeout=timeout)
        return FakeResponse()

    monkeypatch.setattr(email_provider.requests, "post", fake_post)

    response = email_provider.send_email(
        {
            "from": "DailyAIWire <briefing@dailyaiwire.news>",
            "to": ["reader@example.com"],
            "subject": "Hello",
            "html": "<p>Hello</p>",
        },
        provider="brevo",
        brevo_api_key="test-brevo-key",
    )

    assert response.status_code == 201
    assert captured["url"] == "https://api.brevo.com/v3/smtp/email"
    assert captured["headers"] == {
        "accept": "application/json",
        "api-key": "test-brevo-key",
        "content-type": "application/json",
    }
    assert captured["payload"]["sender"]["email"] == "briefing@dailyaiwire.news"
    assert json.loads(response.text)["messageId"] == "brevo-message-1"


def test_brevo_requires_api_key():
    from services import email_provider

    with pytest.raises(RuntimeError, match="BREVO_API_KEY"):
        email_provider.send_email(
            {
                "from": "DailyAIWire <briefing@dailyaiwire.news>",
                "to": ["reader@example.com"],
                "subject": "Hello",
                "html": "<p>Hello</p>",
            },
            provider="brevo",
        )


def test_newsletter_sender_uses_brevo_without_changing_templates(monkeypatch):
    import newsletter_sender

    monkeypatch.setattr(newsletter_sender, "EMAIL_PROVIDER", "brevo")
    monkeypatch.setattr(newsletter_sender, "BREVO_API_KEY", "test-brevo-key")
    monkeypatch.setattr(newsletter_sender, "RESEND_API_KEY", None)
    captured = {}

    class FakeResponse:
        status_code = 201
        text = '{"messageId":"brevo-message-2"}'

        @staticmethod
        def json():
            return {"messageId": "brevo-message-2"}

    def fake_post(url, *, headers, json, timeout):
        captured.update(url=url, headers=headers, payload=json)
        return FakeResponse()

    monkeypatch.setattr(newsletter_sender.requests, "post", fake_post)
    response = newsletter_sender._post_private_email(
        {
            "from": "DailyAIWire <briefing@dailyaiwire.news>",
            "to": ["reader@example.com"],
            "subject": "Hello",
            "html": "<p>Hello</p>",
        },
        "reader@example.com",
    )

    assert response.status_code == 201
    assert captured["url"] == "https://api.brevo.com/v3/smtp/email"
    assert captured["payload"]["to"] == [{"email": "reader@example.com"}]
