"""Verify signup challenges without sending subscriber data to Cloudflare."""

import os

import requests


def turnstile_public_context():
    enabled = os.getenv('SUBSCRIBE_TURNSTILE_ENABLED', 'false').strip().lower() == 'true'
    return {
        'subscribe_turnstile_enabled': enabled,
        'subscribe_turnstile_site_key': os.getenv('TURNSTILE_SITE_KEY', '').strip() if enabled else '',
    }


def verify_signup_challenge(token):
    context = turnstile_public_context()
    if not context['subscribe_turnstile_enabled']:
        return True, '', 200
    secret = os.getenv('TURNSTILE_SECRET_KEY', '').strip()
    hostnames = {h.strip().lower() for h in os.getenv(
        'TURNSTILE_EXPECTED_HOSTNAMES', 'dailyaiwire.news,www.dailyaiwire.news',
    ).split(',') if h.strip()}
    if not secret or not context['subscribe_turnstile_site_key'] or not hostnames:
        return False, 'turnstile_unavailable', 503
    if not isinstance(token, str) or not token.strip() or len(token) > 2048:
        return False, 'turnstile_missing', 400
    try:
        response = requests.post(
            'https://challenges.cloudflare.com/turnstile/v0/siteverify',
            data={'secret': secret, 'response': token}, timeout=5, allow_redirects=False,
        )
        if response.status_code != 200:
            return False, 'turnstile_unavailable', 503
        result = response.json()
    except (requests.RequestException, ValueError):
        return False, 'turnstile_unavailable', 503
    if not isinstance(result, dict):
        return False, 'turnstile_invalid', 400
    errors = result.get('error-codes', [])
    if not isinstance(errors, list) or not all(isinstance(code, str) for code in errors):
        return False, 'turnstile_invalid', 400
    if any(code in ('internal-error', 'invalid-input-secret', 'missing-input-secret')
           for code in errors):
        return False, 'turnstile_unavailable', 503
    if (result.get('success') is not True
            or not isinstance(result.get('hostname'), str)
            or result.get('hostname') not in hostnames
            or result.get('action') != 'newsletter_signup'):
        return False, 'turnstile_invalid', 400
    return True, '', 200
