"""Ensure the project root is importable and tests use an isolated data dir."""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Isolate persistent app data during tests.
os.environ.setdefault("DUOMANAGER_DATA_DIR",
                      os.path.join(tempfile.gettempdir(), "duomanager_test_data"))
