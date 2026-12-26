"""The version and the name in the MCP Registry are written in several places. They have to agree."""

import json
from pathlib import Path

import pytest

from yonderton import __version__

ROOT = Path(__file__).parents[1]
pytestmark = pytest.mark.skipif(not (ROOT / "server.json").exists(), reason="not a checkout of the repository")


def test_registry_entry_matches_this_version():
    entry = json.loads((ROOT / "server.json").read_text("utf-8"))
    package = entry["packages"][0]
    assert entry["version"] == package["version"] == __version__
    assert package["identifier"] == "yonderton" and len(entry["description"]) <= 100
    # PyPI shows the README. The registry looks for this line there to know that the package is ours.
    assert f"<!-- mcp-name: {entry['name']} -->" in (ROOT / "README.md").read_text("utf-8").splitlines()


def test_changelog_has_this_version():
    assert f"\n## {__version__} (" in (ROOT / "CHANGELOG.md").read_text("utf-8")
