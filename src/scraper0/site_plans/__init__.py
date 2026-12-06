"""Action plans shipped with scraper0, as data: site_plans/<site_id>/<action>.json (seeded as draft versions by
services/sites.seed_plan_actions; an admin locks them). SmartOne BLR's track_issue and report_issue are plans
only: no code connector stands behind them."""
from __future__ import annotations

import json
from pathlib import Path

_DIR = Path(__file__).parent


def load(site_id: str, action: str) -> dict:
    return json.loads((_DIR / site_id / f"{action}.json").read_text(encoding="utf-8"))
