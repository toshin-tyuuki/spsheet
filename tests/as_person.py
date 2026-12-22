"""Import this in tests that run person-only commands with synthetic data.

An AI agent may start the test run, and require_person would then stop those commands.
"""

import os

from spsheet_core import AGENT_VARIABLES

for name in AGENT_VARIABLES:
    os.environ.pop(name, None)
