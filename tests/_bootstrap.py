"""Imported first by every test module: the tests never read your own router/config.py or router/clusters.json.

`config` is router/config.example.py (with a test access gate), and clusters.FILE is tests/clusters.test.json, so the
suite runs the same on any machine and in the published repository (where neither personal file exists).
"""
import importlib.util
import sys
from pathlib import Path

ROUTER = Path(__file__).resolve().parents[1] / "router"
HERE = Path(__file__).resolve().parent
if str(ROUTER) not in sys.path:
    sys.path.insert(0, str(ROUTER))

# A neutral access gate the tests can refuse with ("gatectl: ..." lines); a test about plain ssh sets {} itself.
TEST_GATE = {
    "name": "gatectl",
    "prefix": "gatectl:",
    "refused_exit": 126,
    "refusals": [
        ["blocked", "account blocked"], ["no_access", "access denied"], ["renew_required", "renewal required"],
        ["client_outdated", "client outdated"], ["approval_required", "approval required"],
        ["confirmation_required", "confirmation required"], ["signed_out", "signed out"],
    ],
    "status_command": ["gatectl", "status", "--json"],
    "renew_command": ["gatectl", "renew"],
}

if not getattr(sys.modules.get("config"), "__test_config__", False):
    import clusters  # before config: config.example.py reads clusters.json through it
    clusters.FILE = HERE / "clusters.test.json"
    clusters._cache.clear()
    spec = importlib.util.spec_from_file_location("config", ROUTER / "config.example.py")
    config = importlib.util.module_from_spec(spec)
    config.__test_config__ = True
    sys.modules["config"] = config
    spec.loader.exec_module(config)
    config.ACCESS_GATE = TEST_GATE
