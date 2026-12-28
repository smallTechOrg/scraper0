"""CI only (app.yml): `PYTHONPATH=tests pytest -p hidden_chrome …` runs the browser tests in installed Google Chrome with
the window hidden, as the runner app has it. Never on a person's machine: windows open and take the keyboard."""
import os
import sys
import time

import pytest

from scraper0.agent import browser as agent_browser

if not os.environ.get("CI"):
    raise SystemExit("hidden_chrome opens real Chrome windows: CI only")
_init = agent_browser.LocalBrowser.__init__


def _hidden(self, profile_dir, *args, **kwargs):
    if kwargs.get("headless"):
        kwargs.update(headless=False, hidden=True, browser="chrome")
    _init(self, profile_dir, *args, **kwargs)


agent_browser.LocalBrowser.__init__ = _hidden


@pytest.fixture(autouse=True)
def _no_chrome_left_behind():
    """macOS: a second Chrome after a test means the runner took something it did itself for a click on Chrome's icon."""
    yield
    if sys.platform != "darwin":
        return
    end = time.monotonic() + 15
    while agent_browser._mac_chromes():
        assert time.monotonic() < end, f"Chrome was left open: {agent_browser._mac_chromes()}"
        time.sleep(0.5)
