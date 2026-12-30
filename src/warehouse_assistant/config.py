"""Settings, overridable through environment variables."""

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
VAR_DIR = PROJECT_ROOT / "var"

# Absolute defaults: MCP clients start the server from an arbitrary working directory.
DB_PATH = Path(os.environ.get("WAREHOUSE_DB_PATH", VAR_DIR / "warehouse.db"))
AUDIT_LOG_PATH = Path(os.environ.get("WAREHOUSE_AUDIT_LOG", VAR_DIR / "audit.log"))

# Hard cap on rows in any tool output, whatever limit the caller asks for.
MAX_ROWS = int(os.environ.get("WAREHOUSE_MAX_ROWS", "50"))
