"""Action plans shipped with scraper0, as data: site_plans/<site_id>/<action>.json (seeded as draft versions by
services/sites.seed_plan_actions; an admin locks them). SmartOne BLR's track_issue and report_issue are plans
only: no code connector stands behind them. Mahiti Kanaja's fetch_issues (BBMP Sahaaya 2.0 complaints) is one too.

The event sites (teameverest-ngo, mybharat-gov-in, ivolunteer-in) ship their `fetch_events` as recipe documents
(`scraper0.recipe/1`, see services/recipe_export.py): what scraper0 learned, locked at startup by
recipe_export.seed_shipped_recipes."""
from __future__ import annotations

import json
from pathlib import Path

_DIR = Path(__file__).parent


def load(site_id: str, action: str) -> dict:
    return json.loads((_DIR / site_id / f"{action}.json").read_text(encoding="utf-8"))
