"""Audit log: one JSON object per line, for every approved change."""

import json
from datetime import datetime

from warehouse_assistant import config


def write(action: str, **details: object) -> None:
    entry = {"at": datetime.now().isoformat(" ", "seconds"), "action": action, **details}
    config.AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with config.AUDIT_LOG_PATH.open("a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\n")
