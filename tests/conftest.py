"""Synthetic Hermes home for pytest and the stdlib unittest suite."""
import sys
import tempfile
from pathlib import Path
from types import ModuleType

_home = tempfile.TemporaryDirectory(prefix="expect-test-home-")
hermes_constants = ModuleType("hermes_constants")
hermes_constants.get_hermes_home = lambda: Path(_home.name)
sys.modules["hermes_constants"] = hermes_constants