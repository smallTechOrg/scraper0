"""Collect what the builds made into one folder, under names that never change (the dashboard links to them), and write
latest.json: what installed apps read to find an update. release_files.py BUILT OUT TAG OWNER/REPO"""
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

built, out, tag, repo = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4]
# build → (what a person downloads, its name), (what an update downloads, its name), the updater's platform
BUILDS = {
    "windows": (("*-setup.exe", "scraper0-runner-windows.exe"), ("*-setup.exe", "scraper0-runner-windows.exe"),
                "windows-x86_64"),
    "mac-apple-silicon": (("*.dmg", "scraper0-runner-mac-apple-silicon.dmg"),
                          ("*.app.tar.gz", "scraper0-runner-mac-apple-silicon.app.tar.gz"), "darwin-aarch64"),
    "mac-intel": (("*.dmg", "scraper0-runner-mac-intel.dmg"),
                  ("*.app.tar.gz", "scraper0-runner-mac-intel.app.tar.gz"), "darwin-x86_64"),
}


def only(folder: Path, pattern: str) -> Path:
    found = list(folder.rglob(pattern))
    if len(found) != 1:
        sys.exit(f"{folder}: expected one {pattern}, found {[str(f) for f in found]}")
    return found[0]


out.mkdir(parents=True)
platforms = {}
for name, (installer, update, platform) in BUILDS.items():
    for pattern, target in {installer, update}:
        shutil.copy(only(built / name, pattern), out / target)
    signature = only(built / name, update[0] + ".sig").read_text().strip()
    platforms[platform] = {"signature": signature,
                           "url": f"https://github.com/{repo}/releases/download/{tag}/{update[1]}"}
(out / "latest.json").write_text(json.dumps({
    "version": tag.removeprefix("app-v"), "pub_date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    "platforms": platforms}, indent=2) + "\n")
print(*sorted(p.name for p in out.iterdir()), sep="\n")
