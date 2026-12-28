"""Scrolls, mouse moves and key presses with a time limit.

Chrome confirms one of these only when the page has taken it. When the page is replaced at that very moment (a
security check, a sign-in page), the confirmation never comes, and Playwright waits for it for ever: `page.mouse`
and `page.keyboard` have no timeout of their own. The whole run then stood still until the runner killed the browser,
and it was reported as a time limit instead of the safety page that was on the screen (seen on Macs, in a scroll).

Here such a call ends after `limit_s`. It is not an error: the input was sent, and the caller's next check of the
page (the safety latch, the classifier) says what became of it. Standard library only: the page is the caller's."""
from __future__ import annotations

import asyncio
from typing import Callable

import structlog

log = structlog.get_logger("page_input")

ANSWER_S = 3.0        # a page that is merely busy answers well within this


def _within(device, limit_s: float, call: Callable[[], object], what: str) -> bool:
    """Run `call()`, one call of the Playwright object `device`, for at most `limit_s` → False when it was given up.

    Every method of a Playwright object waits through the object's `_sync(awaitable)`, so the limit goes around that
    awaitable; giving up also aborts the call in Playwright, and a late answer to it is dropped. An object without
    `_sync` (a test's stand-in) is called as it is."""
    wait = getattr(type(device), "_sync", None)
    if wait is None:
        call()
        return True
    device._sync = lambda awaitable: wait(device, asyncio.wait_for(awaitable, limit_s))
    try:
        call()
        return True
    except TimeoutError:                 # asyncio's; Playwright's own errors are other classes and pass through
        log.info("page_input_unanswered", input=what, limit_s=limit_s)
        return False
    finally:
        vars(device).pop("_sync", None)


def wheel(page, dy: int, limit_s: float = ANSWER_S) -> bool:
    """Scroll by `dy` pixels where the mouse is."""
    mouse = page.mouse
    return _within(mouse, limit_s, lambda: mouse.wheel(0, dy), "wheel")


def move(page, x: float, y: float, steps: int, limit_s: float = ANSWER_S) -> bool:
    mouse = page.mouse
    return _within(mouse, limit_s, lambda: mouse.move(x, y, steps=steps), "move")


def press(page, key: str, limit_s: float = ANSWER_S) -> bool:
    keyboard = page.keyboard
    return _within(keyboard, limit_s, lambda: keyboard.press(key), "press")
