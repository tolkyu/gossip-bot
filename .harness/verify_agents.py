"""Print agent type, effective model and effort for the subagents of the latest (or given) session.

Usage: python .harness/verify_agents.py [session-id]. Reads metadata only, never message text.
"""

import json
import re
import sys
from pathlib import Path

root = Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(Path.cwd()))
if len(sys.argv) > 1:
    session = root / sys.argv[1]
else:
    session = max((p.parent for p in root.glob("*/subagents")), key=lambda p: p.stat().st_mtime)
for log in sorted((session / "subagents").glob("*.jsonl")):
    seen = set()
    for line in log.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row.get("type") == "assistant":
            seen.add((row["message"].get("model"), row.get("effort")))
    meta = json.loads(log.with_suffix(".meta.json").read_text(encoding="utf-8"))
    print(meta.get("agentType"), "|", meta.get("description"), "|", sorted(map(str, seen)))
