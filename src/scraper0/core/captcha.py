"""Captcha reading for action plans' `captcha` steps: the screenshot, cleaned up as the step says, goes to the vision
AI, and the reply is cut down to the characters the step keeps. The step's JSON can set:

- "prompt": what the AI is asked (default: read the characters exactly, reply with only them);
- "preprocess": {"scale": 1-4, "threshold": 0-255} (grayscale, enlarge, then black and white when a threshold is
  given), or false to send the screenshot as it is. Default {"scale": 2, "threshold": 150};
- "keep": "alnum" (default), "digits" or "letters".

An unreadable captcha gives "": the step refreshes it and tries again.
"""
from __future__ import annotations

import io

import structlog

log = structlog.get_logger(__name__)

DEFAULT_PROMPT = (
    "This image is a website login captcha. Read the characters shown in it exactly, preserving "
    "upper/lower case. Reply with only the characters, no spaces, no punctuation, no explanation."
)
DEFAULT_PREPROCESS = {"scale": 2, "threshold": 150}
MAX_SCALE = 4
MAX_PROMPT = 1000
KEEP = {"alnum": str.isalnum, "digits": str.isdigit, "letters": str.isalpha}


def validate(st: dict, where: str) -> str | None:
    """→ what is wrong with a captcha step's prompt / preprocess / keep, or None."""
    prompt = st.get("prompt")
    if prompt is not None and not (isinstance(prompt, str) and prompt.strip() and len(prompt) <= MAX_PROMPT):
        return f"{where}.prompt must be text of 1-{MAX_PROMPT} characters"
    pre = st.get("preprocess")
    if pre is not None and pre is not False:
        if not isinstance(pre, dict) or set(pre) - {"scale", "threshold"}:
            return f'{where}.preprocess must be false or {{"scale": 1-{MAX_SCALE}, "threshold": 0-255}}'
        scale, threshold = pre.get("scale", 1), pre.get("threshold")
        if isinstance(scale, bool) or not isinstance(scale, int) or not 1 <= scale <= MAX_SCALE:
            return f"{where}.preprocess.scale must be a whole number from 1 to {MAX_SCALE}"
        if threshold is not None and (isinstance(threshold, bool) or not isinstance(threshold, int)
                                      or not 0 <= threshold <= 255):
            return f"{where}.preprocess.threshold must be a whole number from 0 to 255"
    if st.get("keep", "alnum") not in KEEP:
        return f"{where}.keep must be one of {', '.join(KEEP)}"
    return None


def prepare(image_bytes: bytes, scale: int = 2, threshold: int | None = 150) -> bytes:
    """Grayscale → enlarge `scale`× → black and white at `threshold` (none: stays grayscale). Returns PNG bytes."""
    from PIL import Image

    with Image.open(io.BytesIO(image_bytes)) as im:
        img = im.convert("L")
        if scale != 1:
            img = img.resize((img.width * scale, img.height * scale), Image.Resampling.LANCZOS)
        if threshold is not None:
            img = img.point(lambda p: 255 if p > threshold else 0)
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()


def clean(text: str | None, keep: str = "alnum") -> str:
    ok = KEEP[keep]
    return "".join(c for c in (text or "") if c.isascii() and ok(c))


def solve(image_bytes: bytes, ai, prompt: str | None = None, preprocess: dict | bool | None = None,
          keep: str = "alnum") -> str:
    """Read the captcha (a PNG screenshot) with the vision AI. → its characters, or "" when it can't be read."""
    pre = DEFAULT_PREPROCESS if preprocess is None or preprocess is True else preprocess
    try:
        png = prepare(image_bytes, pre.get("scale", 1), pre.get("threshold")) if pre else image_bytes
    except Exception as e:  # noqa: BLE001
        log.warning("captcha_preprocess_failed", error=str(e))
        return ""
    try:
        text = clean(ai.vision(prompt or DEFAULT_PROMPT, png, "image/png"), keep)
    except Exception as e:  # noqa: BLE001 — an AI error is an unreadable captcha: refresh and try again
        log.warning("captcha_ai_failed", error=str(e), error_type=type(e).__name__)
        return ""
    log.info("captcha_read", length=len(text))
    return text
