"""Run the actual signup handler against a minimal browser DOM."""

from pathlib import Path
import shutil
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "static/subscribe-form.js"


@pytest.mark.parametrize("mode", ["success", "network_failure", "invalid_token", "duplicate", "back_navigation", "fast_retry", "future_clock", "invalid_clock", "turnstile_success", "turnstile_failure"])
def test_signup_browser_handler(mode):
    assert SCRIPT.exists()
    runner = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
const mode = process.argv[1];
const events = {};
const button = {disabled: false};
const input = {value: 'expired-token'};
const loadedInput = {value: mode === 'future_clock' ? '5000' : mode === 'invalid_clock' ? 'NaN' : mode === 'fast_retry' ? '1000' : '990'};
const status = {textContent: ''};
let posts = 0, requests = 0, resolveRequest;
const waits = [];
const metrics = [];
const form = {
  listeners: {},
  querySelector: selector => selector.includes('data-subscribe-turnstile') ? (mode.startsWith('turnstile_') ? {} : null) : selector.includes('csrf_token') ? input :
    selector.includes('form_loaded_at') ? loadedInput : status,
  querySelectorAll: () => [button],
  addEventListener: (name, callback) => { form.listeners[name] = callback; },
  appendChild: () => {},
};
const context = {
  document: {
    querySelectorAll: () => [form],
    createElement: () => ({setAttribute() {}, textContent: ''}),
  },
  window: {addEventListener: (name, cb) => {events[name] = cb;}, DailyAIWireTurnstile: {
    verify: async () => { if(mode === 'turnstile_failure') throw Error('challenge failed'); },
  }},
  HTMLFormElement: {prototype: {submit() {posts++;}}},
  AbortController, setTimeout: (cb, ms) => {waits.push(ms); if(ms < 6000) cb(); return 1;}, clearTimeout() {},
  fetch: async (url, options) => {
    if (url === '/api/subscribe-stage') {
      metrics.push(options);
      throw Error('diagnostic request failed');
    }
    requests++;
    assert.equal(url, '/api/subscribe-token');
    assert.equal(options.credentials, 'same-origin');
    assert.equal(options.cache, 'no-store');
    assert.equal(options.body, undefined);
    if (mode === 'network_failure') throw Error('offline');
    if (mode === 'duplicate') await new Promise(resolve => {resolveRequest = resolve;});
    return {ok: true, json: async () => ({csrf_token: mode === 'invalid_token' ? '' : 'fresh-session-bound-token', server_time: 1000, minimum_seconds: 4})};
  },
};
vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), context);
(async () => {
  const event = {preventDefault() {}};
  const first = form.listeners.submit(event);
  if (mode === 'duplicate') {
    await form.listeners.submit(event);
    resolveRequest();
  }
  await first;
  const failed = ['network_failure', 'invalid_token', 'turnstile_failure'].includes(mode);
  assert.deepEqual(metrics.map(m => m.body), failed ? ['submit_attempted','verification_failed'] : ['submit_attempted']);
  for (const m of metrics) {
    assert.equal(m.credentials, 'omit');
    assert.equal(m.referrerPolicy, 'origin');
    assert.equal(m.keepalive, true);
  }
  assert.equal(requests, 1);
  if (['network_failure', 'invalid_token', 'turnstile_failure'].includes(mode)) {
    assert.equal(posts, 0);
    assert.equal(button.disabled, false);
    assert.match(status.textContent, /try again/i);
  } else {
    assert.equal(input.value, 'fresh-session-bound-token');
    assert.equal(posts, 1);
    assert.equal(button.disabled, true);
  }
  if (mode === 'back_navigation') {
    events.pageshow();
    assert.equal(button.disabled, false);
    await form.listeners.submit(event);
    assert.equal(posts, 2);
  }
  if (mode === 'fast_retry') assert(waits.some(ms => ms >= 4000 && ms <= 4500));
  if (['future_clock', 'invalid_clock'].includes(mode)) {
    assert.equal(loadedInput.value, '1000');
    assert(waits.some(ms => ms >= 4000 && ms <= 4500));
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    node = shutil.which("node")
    assert node, "Node.js is required for signup browser-handler tests"
    result = subprocess.run([node, "-e", runner, mode, str(SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
