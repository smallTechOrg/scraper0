"""The app, its shell and the runner carry one version (the server and the updater both read it). With a tag, that too."""
import json
import re
import sys
from pathlib import Path

here = Path(__file__).parent
sys.path.insert(0, str(here.parent / "src"))
from scraper0 import __version__  # noqa: E402

found = {"src/scraper0/__init__.py": __version__,
         "tauri.conf.json": json.loads((here / "src-tauri/tauri.conf.json").read_text())["version"],
         "Cargo.toml": re.search(r'^version = "(.+)"', (here / "src-tauri/Cargo.toml").read_text(), re.M).group(1)}
if sys.argv[1:] and sys.argv[1]:
    found["the tag"] = sys.argv[1].removeprefix("app-v")
if len(set(found.values())) != 1:
    sys.exit(f"the versions differ: {found}")
print(f"version {__version__}")
