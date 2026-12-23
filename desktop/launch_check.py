"""Install the built app like a person would, start it, and check that its runner starts inside it, that a second start
does not make a second one, and that ending the app ends the runner. Leaves a picture of the screen. For CI machines:
it installs for real. `uv run python desktop/launch_check.py SCREENSHOT.png`"""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from scraper0.agent.browser import _processes  # noqa: E402

bundle = Path(__file__).parent / "src-tauri" / "target" / "release" / "bundle"


def running(name: str) -> list[int]:
    return [pid for pid, _, cmd in _processes() if name in cmd and "launch_check" not in cmd]


def wait(what: str, check, timeout: float = 90) -> None:
    end = time.monotonic() + timeout
    while not check():
        if time.monotonic() > end:
            sys.exit(f"FAILED: {what}")
        time.sleep(0.5)
    print("ok:", what, flush=True)


if os.name == "nt":
    [setup] = (bundle / "nsis").glob("*-setup.exe")
    subprocess.run([setup, "/S"], check=True, timeout=300)
    app = Path(os.environ["LOCALAPPDATA"]) / "scraper0 runner" / "scraper0-runner.exe"
    log = Path(os.environ["LOCALAPPDATA"]) / "in.smalltech.scraper0.runner" / "logs" / "runner.log"
    engine = "scraper0-engine.exe"
else:
    [dmg] = (bundle / "dmg").glob("*.dmg")
    subprocess.run(["hdiutil", "attach", dmg, "-nobrowse", "-mountpoint", "/tmp/runner-dmg"], check=True)
    shutil.copytree("/tmp/runner-dmg/scraper0 runner.app", "/Applications/scraper0 runner.app", symlinks=True)
    subprocess.run(["codesign", "--verify", "--strict", "/Applications/scraper0 runner.app"], check=True)
    app = Path("/Applications/scraper0 runner.app/Contents/MacOS/scraper0-runner")
    log = Path.home() / "Library/Logs/in.smalltech.scraper0.runner/runner.log"
    engine = "scraper0-engine"
assert app.exists(), f"not installed: {list(app.parent.parent.iterdir())}"
first = subprocess.Popen([app])
try:
    wait("the app starts its runner", lambda: running(engine))
    time.sleep(8)
    assert first.poll() is None, f"the app ended with {first.poll()}"
    before = running(engine)
    assert before, "the runner ended"
    second = subprocess.run([app], timeout=60)
    time.sleep(3)
    assert running(engine) == before, "a second start made a second runner"
    print("ok: a second start only shows the window, exit", second.returncode)
    if os.name == "nt":
        from PIL import ImageGrab
        ImageGrab.grab().save(sys.argv[1])
    else:
        subprocess.run(["screencapture", "-x", sys.argv[1]], check=False)
finally:
    first.kill()                                    # the worst case: the app is gone without a word
    print("runner log:", log.read_text(encoding="utf-8", errors="replace")[-2000:] if log.exists() else "none")
wait("the runner ends with the app", lambda: not running(engine))
