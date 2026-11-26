"""Load ../herdr.local.json (gitignored) and build the adapter. Group features stay off until it is valid.

{
  "executable": "<home>/.local/bin/herdr",
  "session": "lark",                       explicit herdr server session (never the inherited HERDR_SESSION)
  "allowed_workspace_ids": ["w1"],         only these workspaces are read or typed into
  "spawn_workspace_id": "w1",              where spawn_session opens new tabs (must be allowlisted)
  "spawn_cwd": "<home>/work"               default cwd for new sessions
}
"""
import json
from pathlib import Path

from herdr_adapter import AdapterError, HerdrAdapter

PATH = Path(__file__).resolve().parents[1] / "herdr.local.json"


class ConfigError(RuntimeError):
    pass


def load(path: Path = PATH) -> dict:
    try:
        cfg = json.loads(Path(path).read_text())
    except OSError:
        raise ConfigError("herdr_local_config_missing")
    except ValueError:
        raise ConfigError("herdr_local_config_invalid_json")
    if not isinstance(cfg, dict) or not cfg.get("session") or not cfg.get("allowed_workspace_ids"):
        raise ConfigError("herdr_local_config_incomplete")
    spawn = cfg.get("spawn_workspace_id")
    if spawn and spawn not in cfg["allowed_workspace_ids"]:
        raise ConfigError("spawn_workspace_not_allowlisted")
    return cfg


def adapter(cfg: dict, resolver=None, run=None) -> HerdrAdapter:
    kwargs = {"native_resolver": resolver}
    if run is not None:
        kwargs["run"] = run
    try:
        return HerdrAdapter(cfg.get("executable") or "herdr", cfg["session"], cfg["allowed_workspace_ids"], **kwargs)
    except AdapterError as exc:
        raise ConfigError(exc.code)
