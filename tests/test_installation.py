"""Check registry selection in a fresh interpreter, as during API startup."""

import json
import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "selection, expected",
    [
        ("none", []),
        ("tx-bootstrap", ["tx-bootstrap"]),
        ("openapi,dcat,sensorthings", ["openapi", "dcat", "sensorthings"]),
    ],
)
def test_selection(selection, expected):
    script = """
import json
from wotbot.discovery.registry import PROVIDERS
from wotbot.agent.tools import LOCAL_TOOLS

names = {tool.name for tool in LOCAL_TOOLS}
assert ("discover_external" in names) == bool(PROVIDERS)
print(json.dumps(list(PROVIDERS)))
"""
    output = subprocess.check_output(
        [sys.executable, "-c", script],
        env={**os.environ, "WOTBOT_DISCOVERY_PROVIDERS": selection},
        text=True,
    )
    assert json.loads(output) == expected
