"""Fail-closed owner switches for stateless vendor lanes. No process or login probes."""
from __future__ import annotations

import json
import os
from pathlib import Path

PROVIDERS = {"cursor": "cursor-cli", "antigravity": "agy-cli"}
PIN_PREFIXES = {"cursor": "cursor", "agy": "antigravity"}


def _off(why):
    return {"auto": False, "pins": False, "why": why, "timeout_s": 600}


def load() -> dict:
    """Read afresh: disabling a lane takes effect on the very next turn."""
    path = Path(os.environ.get("CORTADOS_VENDOR_LANES_CONFIG",
                               "~/.config/cortados/vendor-lanes.json")).expanduser()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {lane: _off("config-missing") for lane in PROVIDERS}
    except (OSError, ValueError, UnicodeError):
        return {lane: _off("config-invalid") for lane in PROVIDERS}
    if not isinstance(raw, dict) or set(raw) - set(PROVIDERS):
        return {lane: _off("config-invalid") for lane in PROVIDERS}
    result = {}
    for lane in PROVIDERS:
        cfg = raw.get(lane)
        if cfg is None:
            result[lane] = _off("lane-missing")
            continue
        if (not isinstance(cfg, dict) or set(cfg) - {"auto", "pins", "binary", "timeout_s", "models"}
                or any(type(cfg.get(k, False)) is not bool for k in ("auto", "pins"))
                or type(cfg.get("timeout_s", 600)) is not int
                or not 30 <= cfg.get("timeout_s", 600) <= 1800
                or ("models" in cfg and (not isinstance(cfg["models"], list)
                    or any(not isinstance(m, str) or not m or not m.isprintable() for m in cfg["models"])))):
            result[lane] = _off("lane-invalid")
            continue
        binary = cfg.get("binary")
        if ((cfg.get("auto") or cfg.get("pins") or binary is not None)
                and (not isinstance(binary, str) or not os.path.isabs(binary)
                     or any(c in binary for c in ('\x00', '\n', '\r')))):
            result[lane] = _off("binary-invalid")
            continue
        result[lane] = dict(cfg, auto=cfg.get("auto", False), pins=cfg.get("pins", False),
                            timeout_s=cfg.get("timeout_s", 600),
                            why="enabled" if cfg.get("auto") or cfg.get("pins") else "switches-off")
    return result


def state() -> dict:
    """Safe metadata only: never expose binary paths."""
    return {lane: {k: cfg[k] for k in ("auto", "pins", "why")} for lane, cfg in load().items()}
