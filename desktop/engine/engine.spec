# PyInstaller: the runner as a folder with one program, scraper0-engine. From the repo root:
#   uv run --with pyinstaller==6.16.0 pyinstaller --noconfirm --distpath desktop/engine/dist --workpath desktop/engine/build desktop/engine/engine.spec
# The browser is the person's own Google Chrome, so none is packaged. Playwright's hook brings its driver.
import os

root = os.path.abspath(os.path.join(SPECPATH, "..", ".."))
SERVER_ONLY = ["scraper0.api", "scraper0.db", "scraper0.services", "scraper0.bootstrap", "scraper0.jobs",
               "scraper0.connectors", "scraper0.core.llm", "scraper0.core.fetch", "sqlalchemy", "alembic", "fastapi",
               "starlette", "uvicorn", "psycopg", "psycopg_binary", "curl_cffi", "tkinter", "pytest"]
a = Analysis([os.path.join(root, "desktop", "engine", "main.py")], pathex=[os.path.join(root, "src")],
             hiddenimports=["tzdata", "scraper0.core.collectors.feed_posts"], excludes=SERVER_ONLY)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="scraper0-engine", console=True, upx=False)
COLLECT(exe, a.binaries, a.datas, name="scraper0-engine", upx=False)
