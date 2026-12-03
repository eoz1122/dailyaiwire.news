"""Exercise the challenge lifecycle without contacting Cloudflare or sending mail."""

from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.parametrize('mode', ['success', 'retry', 'error', 'expired', 'invalid', 'load_failure', 'timeout'])
def test_turnstile_browser_lifecycle(mode):
    script = Path(__file__).resolve().parents[1] / 'static/subscribe-turnstile.js'
    assert script.exists()
    runner = r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const mode = process.argv[1], timers = new Map();
let timerId = 0, renders = 0, removes = 0;
const slot = {dataset: {sitekey: 'public-key'}};
const status = {textContent: ''};
const form = {querySelector: () => slot};
const api = {
  remove() {removes++;},
  render(element, options) {
    assert.equal(element, slot);
    assert.equal(options.action, 'newsletter_signup');
    assert.equal(options.sitekey, 'public-key');
    renders++;
    queueMicrotask(() => {
      if (mode === 'error') options['error-callback']('private-error');
      else if (mode === 'expired') options['expired-callback']();
      else if (mode === 'timeout') {
        for (const [id, cb] of timers) {timers.delete(id); cb();}
      } else options.callback(mode === 'invalid' ? '' : 'verified-response');
    });
    return 'widget-' + renders;
  },
};
const window = {turnstile: mode === 'load_failure' ? undefined : api};
const document = {
  createElement() {return {remove() {}, addEventListener() {}};},
  head: {appendChild(script) {queueMicrotask(() => script.onerror());}},
};
vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), {
  window, document, WeakMap, Promise, Error,
  setTimeout: cb => {timers.set(++timerId, cb); return timerId;},
  clearTimeout: id => timers.delete(id),
});
(async () => {
  const fn = () => window.DailyAIWireTurnstile.verify(form, status);
  if (['success','retry'].includes(mode)) {
    await fn();
    assert.equal(renders, 1);
    if (mode === 'retry') {await fn(); assert.equal(renders,2); assert.equal(removes,1);}
  } else {
    await assert.rejects(fn());
  }
  assert.equal(timers.size, 0);
})().catch(e => {console.error(e); process.exitCode=1;});
"""
    result = subprocess.run([shutil.which('node'), '-e', runner, mode, str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
