# src/prodlink/importers/taxonomy_bootstrap.py
from __future__ import annotations
from pathlib import Path
from datetime import datetime, timedelta
import json
from typing import Optional, Tuple

import requests  # build-dep

# Optioneel: voor GraphQL fallback (zonder harde import-loop)
def _fetch_via_graphql(output_path: Path) -> Path:
    """
    Laat taxonomy.py het JSON-bestand genereren via Admin GraphQL.
    We importeren pas hier om circular imports te voorkomen.
    """
    from prodlink.importers.taxonomy import fetch_full_taxonomy
    tree = fetch_full_taxonomy(output_path=output_path)
    # fetch_full_taxonomy schrijft zelf naar output_path; we doen niets extra's
    return output_path

def _is_fresh(path: Path, max_age_days: int) -> bool:
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime)
        return (datetime.now() - mtime) < timedelta(days=max_age_days)
    except Exception:
        return False

