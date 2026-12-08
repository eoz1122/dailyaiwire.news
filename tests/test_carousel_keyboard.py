"""Offline keyboard regression for the homepage carousel (managed Chromium, no server)."""
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def homepage():
    # Render the real index, including its CSS and script, without external assets.
    shell = '<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1">{% block head_extra %}{% endblock %}{% block content %}{% endblock %}'
    env = Environment(autoescape=True, loader=ChoiceLoader([
        DictLoader({"base.html": shell}), FileSystemLoader(ROOT / "templates"),
    ]))
    env.filters["time_ago"] = lambda _: "1h ago"
    stories = [
        dict(slug=f"story-{i}", title=f"Synthetic story {i}", gist="Summary",
             category="Research", published_at="2026-01-01",
             image="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg'/%3E")
        for i in range(1, 4)
    ]
    return env.get_template("index.html").render(
        request={"args": {}}, page=2, total_pages=1, category_color=lambda _: "",
        csp_nonce=lambda: "offline", carousel_articles=stories,
    )


def test_inactive_stories_inert_before_javascript(homepage):
    slides = BeautifulSoup(homepage, "html.parser").select(".carousel-slide")
    assert [s.has_attr("inert") for s in slides] == [False, True, True]


def test_tab_order_at_double_text_and_reduced_motion(homepage):
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 390, "height": 844},
                                reduced_motion="reduce", offline=True)
        page.set_content(homepage)
        page.add_style_tag(path=ROOT / "static/css/tailwind.min.css")
        rail = page.locator("#carousel-container")
        rail.evaluate("""rail => {
            rail.insertAdjacentHTML('beforebegin', '<button id="before">Before</button>');
            rail.insertAdjacentHTML('afterend', '<button id="after">After</button>');
            const nodes = [...rail.querySelectorAll('*')];
            const sizes = nodes.map(e => parseFloat(getComputedStyle(e).fontSize));
            nodes.forEach((e, i) => e.style.setProperty('font-size', sizes[i]*2+'px', 'important'));
        }""")
        assert page.evaluate("innerWidth === 390 && matchMedia('(prefers-reduced-motion: reduce)').matches")
        previous, next_slide = rail.locator(".carousel-nav-btn").all()
        dots = rail.locator(".carousel-indicator").all()
        links = rail.locator(".carousel-slide > a").all()
        before, after = page.locator("#before"), page.locator("#after")

        def verify(active):
            expect(links[active].locator("..")).to_have_css("opacity", "1")
            stops = [before, links[active], previous, next_slide, *dots, after]
            for key, order in [("Tab", stops), ("Shift+Tab", stops[::-1])]:
                order[0].focus()
                for target in order[1:]:
                    page.keyboard.press(key)
                    expect(target).to_be_focused(timeout=1000)

        verify(0)
        for control, active in [(next_slide, 1), (dots[2], 2), (previous, 1)]:
            control.press("Enter")
            expect(control).to_be_focused()
            verify(active)

        # A swipe can switch slides without moving keyboard focus to a control.
        links[1].focus()
        page.evaluate("changeSlide(1)")
        expect(links[2]).to_be_focused()
