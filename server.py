#!/usr/bin/env python3
"""For MCP settings that start this file. The infinitebacklog-mcp command does the same."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from infinitebacklog_mcp.mcp_server import main  # noqa: E402

if __name__ == "__main__":
    main()
