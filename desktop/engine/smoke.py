"""Drive the PACKAGED runner the way the desktop app does: pair, run a page job and a plan job in the installed Google
Chrome, watch, pause, resume, quit; then check no Chrome was left behind. The server is tests/runner_fake.py behind a
real local port; the page is scraper0's own public front page. From the repo root:
    uv run python desktop/engine/smoke.py desktop/engine/dist/scraper0-engine/scraper0-engine"""
import json
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

sys.path[:0] = [str(Path(__file__).parents[2] / "tests"), str(Path(__file__).parents[2] / "src")]
from runner_fake import CODE, FakeRunnerServer, plan_job, render_job  # noqa: E402

from scraper0.agent.browser import _mac_chromes, profile_pids  # noqa: E402

PLAN = {"plan_version": 1, "kind": "action", "mode": "lookup", "name": "read a heading", "inputs": {},
        "steps": [{"id": "open", "type": "browser", "do": "goto", "url": "{site.base_url}/"},
                  {"id": "top", "type": "extract", "target": {"css": "body"},
                   "fields": {"title": {"css": "h1", "required": True}}}],
        "output": {"title": {"from": "vars.top.title", "required": True}}}
SITE = "https://scraper0.smalltech.in"
fake = FakeRunnerServer()


class Handler(BaseHTTPRequestHandler):
    def _any(self):
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        answer = fake.handler(httpx.Request(self.command, f"http://fake{self.path}", headers=dict(self.headers),
                                            content=body))
        self.send_response(answer.status_code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(answer.content)))
        self.end_headers()
        self.wfile.write(answer.content)
    do_GET = do_POST = do_DELETE = _any

    def log_message(self, *args):
        pass


def main(engine: str) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home = Path(tempfile.mkdtemp()) / "home with a space"
    proc = subprocess.Popen([engine, "--home", str(home), "app", "--server", f"http://127.0.0.1:{server.server_port}"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
    lines: list[dict] = []
    threading.Thread(target=lambda: [lines.append(json.loads(x)) for x in proc.stdout], daemon=True).start()

    def send(**msg):
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def until(what, check, timeout=90):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            state = next((x for x in reversed(lines) if x["type"] == "state"), {})
            if check(state):
                print("ok:", what, flush=True)
                return state
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        raise SystemExit(f"FAILED: {what}; exit={proc.poll()}; last lines: {json.dumps(lines[-3:], indent=1)}")
    try:
        until("starts unpaired", lambda s: s.get("phase") == "unpaired")
        send(id=1, cmd="pair", code=CODE)
        until("pairs and opens Chrome", lambda s: s.get("phase") == "ready")
        # on a Mac where the person has no Chrome open, it opens for the first job only
        mac = sys.platform == "darwin"
        assert bool(profile_pids(home / "chrome-profile")) != mac, \
            f"Chrome is not as expected on the runner's profile; open on this Mac: {_mac_chromes() if mac else ''}"
        fake.add_job(render_job("page1", url=f"{SITE}/"))
        until("runs a page job", lambda s: s.get("recent") and s["recent"][0]["id"] == "page1")
        assert fake.jobs["page1"]["status"] == "succeeded", fake.jobs["page1"]
        send(id=2, cmd="watch")
        until("shows Chrome when asked", lambda s: s["window"] == "shown")
        send(id=6, cmd="hide")
        until("hides Chrome again", lambda s: s["window"] == "hidden")
        fake.add_job(plan_job("plan1", plan=PLAN, base_url=SITE, input={}, site_id="scraper0"))
        until("runs a plan job", lambda s: s["recent"][0]["id"] == "plan1")
        assert fake.jobs["plan1"]["status"] == "succeeded", fake.jobs["plan1"]
        assert fake.jobs["plan1"]["result"]["output"]["title"]
        send(id=3, cmd="pause")
        until("pauses", lambda s: s["phase"] == "paused")
        assert not profile_pids(home / "chrome-profile"), "Chrome is still open while paused"
        send(id=4, cmd="resume")
        until("resumes on the same profile", lambda s: s["phase"] == "ready")
        send(id=5, cmd="quit")
        assert proc.wait(timeout=40) == 0
        assert not profile_pids(home / "chrome-profile"), "Chrome was left behind"
        print("ok: quits and leaves no Chrome behind")
    finally:
        if proc.poll() is None:
            proc.kill()


main(sys.argv[1])
