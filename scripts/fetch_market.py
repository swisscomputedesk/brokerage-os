#!/usr/bin/env python3
"""Download public GPU reference prices for the Pricing tab into $BOS_DATA/market/market-full.json.
Source: the reference file published with the Brokerage OS docs (public figures, sources named per group).
Point MARKET_URL elsewhere to use your own feed in the same shape: {as_of, note, groups:[{title, source, url, items:[{label, value}]}]}"""
import json, os, urllib.request
from pathlib import Path
URL = os.environ.get("MARKET_URL", "https://www.swisscomputedesk.ch/assets/market-full.json")
out = Path(os.environ.get("BOS_DATA", Path.home() / "brokerage-os-data")) / "market"
out.mkdir(parents=True, exist_ok=True)
data = json.load(urllib.request.urlopen(urllib.request.Request(URL, headers={"User-Agent": "brokerage-os"}), timeout=30))
(out / "market-full.json").write_text(json.dumps(data))
print(f"saved {out / 'market-full.json'} (as of {data.get('as_of', '?')}, {len(data.get('groups', []))} groups)")
