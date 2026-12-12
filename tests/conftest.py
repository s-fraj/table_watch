import os, sys, tempfile
d = tempfile.mkdtemp()
os.environ["TW_DATA_DIR"] = d
os.environ["TW_TICK_SECONDS"] = "3600"  # tests drive the engine manually
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

import pytest


@pytest.fixture(autouse=True)
def _fresh_rate_limits():
    from app import ratelimit
    ratelimit.reset()
    yield
