import json
from pathlib import Path

p = Path("data/industry_progress.json")
if not p.exists():
    raise SystemExit(f"{p} not found; nothing to reset (run the scraper first).")
data = json.loads(p.read_text())
data["pending"] = data["completed"] + data["pending"]
data["completed"] = []
p.write_text(json.dumps(data, indent=2))
print(f"Reset {len(data['pending'])} categories to pending")
