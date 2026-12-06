"""core/captcha.py: a plan's captcha step hands the screenshot to the vision AI, cleaned up as the step says."""
import io

import pytest
from PIL import Image

from scraper0.core import captcha
from scraper0.core.plans import PlanError


class VisionAI:
    def __init__(self, reply="AB12"):
        self.reply, self.calls = reply, []

    def vision(self, prompt, image, mime):
        self.calls.append((prompt, image, mime))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _captcha_png(w=60, h=20) -> bytes:
    im = Image.new("RGB", (w, h), (200, 200, 200))
    for x in range(10, 50):
        im.putpixel((x, 10), (20, 20, 20))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_prepare_grayscale_upscale_threshold():
    im = Image.open(io.BytesIO(captcha.prepare(_captcha_png())))
    assert im.format == "PNG" and im.mode == "L" and im.size == (120, 40)
    lo, hi = im.getextrema()
    assert (lo, hi) == (0, 255) and sum(im.histogram()[1:255]) == 0          # black and white only
    gray = Image.open(io.BytesIO(captcha.prepare(_captcha_png(), scale=3, threshold=None)))
    assert gray.size == (180, 60) and sum(gray.histogram()[1:255]) > 0         # no threshold: stays grayscale


def test_default_reading_keeps_alphanumerics_of_the_cleaned_image():
    ai = VisionAI("  The captcha is: `aB3 x9`! ")
    assert captcha.solve(_captcha_png(), ai) == "ThecaptchaisaB3x9"
    prompt, image, mime = ai.calls[0]
    assert mime == "image/png" and prompt == captcha.DEFAULT_PROMPT
    assert Image.open(io.BytesIO(image)).size == (120, 40)                    # the cleaned-up image is sent


def test_the_step_sets_prompt_preprocess_and_keep():
    raw = _captcha_png()
    ai = VisionAI("code: 4 8-1 5")
    assert captcha.solve(raw, ai, prompt="Digits only, please", preprocess=False, keep="digits") == "4815"
    prompt, image, _ = ai.calls[0]
    assert prompt == "Digits only, please" and image == raw                    # sent as it is
    ai = VisionAI("x7Y")
    assert captcha.solve(raw, ai, preprocess={"scale": 1}, keep="letters") == "xY"
    assert Image.open(io.BytesIO(ai.calls[0][1])).size == (60, 20)


def test_ai_error_or_bad_image_reads_nothing():
    assert captcha.solve(_captcha_png(), VisionAI(RuntimeError("router0 down"))) == ""
    ai = VisionAI()
    assert captcha.solve(b"not an image", ai) == "" and ai.calls == []


@pytest.mark.parametrize("change, message", [
    ({"prompt": ""}, "prompt must be text"),
    ({"prompt": 5}, "prompt must be text"),
    ({"preprocess": "yes"}, "preprocess must be false or"),
    ({"preprocess": {"scale": 9}}, "scale must be a whole number"),
    ({"preprocess": {"scale": 2, "threshold": 300}}, "threshold must be a whole number"),
    ({"preprocess": {"blur": 1}}, "preprocess must be false or"),
    ({"keep": "emoji"}, "keep must be one of"),
])
def test_plan_validation_rejects_bad_captcha_settings(change, message):
    from scraper0.core import action_plans as ap
    from scraper0.site_plans import load
    plan = load("smartoneblr-com", "report_issue")
    login = plan["steps"][1]["login"]
    step = next(s for s in login if s["type"] == "captcha")
    step.update(change)
    with pytest.raises(PlanError, match=message):
        ap.validate(plan)
    assert captcha.validate({"preprocess": False, "keep": "digits", "prompt": "read it"}, "step x") is None
