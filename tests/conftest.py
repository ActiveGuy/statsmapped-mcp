"""
#5609: pytest runs of every mcp-server test go through the shared net guard (#5861): any unpatched network call an
MCP tool makes raises, and STATSMAPPED_NO_LOG=1 keeps the demand log off. Script runs activate it at the top of
each test module; test_net_guard_wired.py fails if one does not.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()
