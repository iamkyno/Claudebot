"""Config loader: config/config.yaml for behaviour, .env / environment for credentials."""

from __future__ import annotations

import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "config.yaml"

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:
    pass


def load_config(path: Path | str | None = None) -> dict:
    with open(path or CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def exness_credentials() -> dict:
    """From .env. EXN_PRIVATE_KEY may instead be a file path in EXN_PRIVATE_KEY_FILE (PEM)."""
    key = _env("EXN_PRIVATE_KEY")
    key_file = _env("EXN_PRIVATE_KEY_FILE")
    if not key and key_file:
        key = Path(key_file).expanduser().read_text(encoding="utf-8")
    return {
        "api_key": _env("EXN_API_KEY"),
        "private_key": key,
        "account_id": _env("EXN_ACCOUNT_ID"),
        "gateway": _env("EXN_DISCOVERY_BASE_URL"),
    }


def imessage_recipient() -> str:
    return _env("IMESSAGE_TO")


def strategy_models(cfg: dict) -> list[tuple[str, str, dict]]:
    """(name, kind, settings) for each entry model, in the order the bot checks them.
    SMC merges `strategy:` with `strategies.smc`. Any other `strategies.<name>` with
    `type: scalp` (e.g. btc_scalp) starts from the scalp settings and overrides them;
    it does not inherit scalp's enabled/symbol switches."""
    strategies = cfg.get("strategies") or {}
    scalp = strategies.get("scalp") or {}
    out = [("smc", "smc", {**(cfg.get("strategy") or {}), **(strategies.get("smc") or {})}),
           ("scalp", "scalp", scalp)]
    for name, m in strategies.items():
        if name in ("smc", "scalp"):
            continue
        if not isinstance(m, dict) or m.get("type") != "scalp":
            raise ValueError(f"strategies.{name}: set type: scalp (the only model type it can copy)")
        base = {k: v for k, v in scalp.items() if k not in ("enabled", "enabled_symbols", "symbols")}
        out.append((name, "scalp", {**base, **m}))
    return out
