"""core/page_input.py in a real browser: a scroll, a mouse move or a key press that the page never confirms ends after
its limit instead of holding the run for ever, and the page can be used again afterwards. Headless, `data:` pages."""
import os
import time

import pytest

from scraper0.core import page_input

pytestmark = pytest.mark.browser

# the first `wheel` / `mousemove` / `keydown` holds the page's only thread for 4 s: Chrome cannot confirm the input
BUSY = """<!doctype html><body style="height:9000px"><input id=i autofocus><script>
let held = false;
for (const kind of ['wheel', 'mousemove', 'keydown'])
  addEventListener(kind, () => {
    if (held) return;
    held = true;
    const end = Date.now() + 4000;
    while (Date.now() < end) ;
  }, {passive: false});
</script>"""


@pytest.fixture(scope="module")
def chrome():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        # GitHub's machines have Google Chrome only (.github/workflows/app.yml)
        browser = p.chromium.launch(headless=True, channel="chrome" if os.environ.get("WINDOW_TESTS") == "1" else None)
        yield browser
        browser.close()


@pytest.fixture
def page(chrome):
    pg = chrome.new_page()
    pg.set_content(BUSY)
    pg.wait_for_timeout(100)
    yield pg
    pg.close()


@pytest.mark.parametrize("send", [
    lambda pg, **kw: page_input.wheel(pg, 300, **kw),
    lambda pg, **kw: page_input.move(pg, 40.0, 60.0, 3, **kw),
    lambda pg, **kw: page_input.press(pg, "a", **kw),
], ids=["wheel", "move", "press"])
def test_an_input_the_page_never_confirms_ends_after_its_limit(page, send):
    t0 = time.monotonic()
    assert send(page, limit_s=0.5) is False
    assert 0.4 < time.monotonic() - t0 < 2.5            # not the 4 s the page is held, let alone for ever
    page.wait_for_function("held")                      # the page is free again: calls are answered
    assert send(page) is True


def test_a_confirmed_scroll_moves_the_page_and_leaves_the_mouse_as_it_was(page):
    page.evaluate("held = true")
    page.mouse.move(50, 200)
    assert page_input.wheel(page, 400) is True
    page.wait_for_function("scrollY > 0")
    assert "_sync" not in vars(page.mouse)              # the limit was on that one call only
    page.mouse.wheel(0, 200)


def test_an_error_of_the_call_itself_passes_through(chrome):
    from playwright.sync_api import Error
    pg = chrome.new_page()
    pg.close()
    with pytest.raises(Error):
        page_input.wheel(pg, 100)


def test_a_stand_in_without_playwrights_wait_is_called_as_it_is():
    class Mouse:
        got = None

        def wheel(self, dx, dy):
            self.got = (dx, dy)

    class Page:
        mouse = Mouse()
    assert page_input.wheel(Page, 120) is True and Page.mouse.got == (0, 120)
