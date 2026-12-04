"""Exercise the popup triggers from the page Flask actually renders."""

import json
import shutil
import subprocess

import pytest
from bs4 import BeautifulSoup


@pytest.mark.parametrize(
    ("path", "touch", "automatic_opens"),
    [
        ("/article/test-article-slug", True, 0),
        ("/", True, 1),
        ("/article/test-article-slug", False, 1),
    ],
)
def test_newsletter_popup_triggers(client, path, touch, automatic_opens):
    response = client.get(path)
    assert response.status_code == 200
    page = BeautifulSoup(response.data, "html.parser")
    assert page.select_one('#newsletter-modal form[action="/subscribe"]')
    assert page.select_one('a[data-newsletter-trigger][href="/subscribe"]')
    if path.startswith("/article/"):
        assert page.select_one('[data-article-sidebar-newsletter] form[action="/subscribe"]')
    script, = [s.get_text() for s in page.select("script:not([src])")
               if "window.openNewsletterModal =" in s.get_text()]

    runner = """
        const {script, touch} = JSON.parse(require('fs').readFileSync(0, 'utf8'));
        const handlers = {}, link = {}, timers = [];
        const document = {
            addEventListener: (name, fn) => { handlers[name] = fn; },
            getElementById: () => null,
            querySelectorAll: () => [{addEventListener: (name, fn) => { link[name] = fn; }}],
            documentElement: {scrollHeight: 1000},
        };
        const window = {innerHeight: 390, scrollY: 350,
            addEventListener: (name, fn) => { handlers[name] = fn; }};
        let now = 0, opens = 0, prevented = false;
        require('vm').runInNewContext(script, {
            document, window, navigator: {maxTouchPoints: touch ? 1 : 0},
            Date: class extends Date { static now() { return now; } },
            localStorage: {getItem: () => null}, setTimeout: fn => timers.push(fn),
        });
        handlers.DOMContentLoaded();
        window.openNewsletterModal = () => { opens++; return true; };
        now = 6000;
        if (touch) handlers.scroll?.(); else handlers.mouseleave?.({clientY: 0});
        for (const fn of timers) fn();
        const automatic = opens;
        link.click({preventDefault: () => { prevented = true; }});
        console.log(JSON.stringify([automatic, opens - automatic, prevented]));
    """
    node = shutil.which("node")
    assert node, "Node.js is required for the newsletter popup regression"
    result = subprocess.run(
        [node, "-e", runner], input=json.dumps({"script": script, "touch": touch}),
        capture_output=True, text=True, check=True, timeout=10,
    )
    assert json.loads(result.stdout) == [automatic_opens, 1, True]
