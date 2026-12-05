from __future__ import annotations

import gzip
import json
import math
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "settings.json"
EXAMPLE_CONFIG_PATH = ROOT / "config" / "settings.example.json"
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "workbench.sqlite3"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def decimal(value: Any) -> float | None:
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def load_config() -> dict[str, Any]:
    path = CONFIG_PATH if CONFIG_PATH.exists() else EXAMPLE_CONFIG_PATH
    return json.loads(path.read_text(encoding="utf-8"))


def broker_enabled(config: dict[str, Any], broker: str) -> bool:
    return config.get("brokers", {}).get(broker, {}).get("enabled", True) is not False


def scoped_account(raw: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """Exclude a disabled broker's cache as well as its live fetch, without rewriting history."""
    result = dict(raw)
    if not broker_enabled(config, "futu"):
        result.pop("futu", None)
        result["fallbacks"] = [r for r in result.get("fallbacks", []) if r.get("module") not in ("futu", "futu_account")]
    return result


def write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        temp_name = handle.name
    os.chmod(temp_name, 0o600)
    os.replace(temp_name, path)


def write_json_gz_atomic(path: Path, payload: Any, compresslevel: int = 6) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    compressed = gzip.compress(encoded, compresslevel=compresslevel)
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as handle:
        handle.write(compressed)
        temp_name = handle.name
    os.chmod(temp_name, 0o600)
    os.replace(temp_name, path)


def read_json_maybe_gz(path: Path) -> Any:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return json.load(handle)
    return json.loads(path.read_text(encoding="utf-8"))


def write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        handle.write(content)
        temp_name = handle.name
    os.chmod(temp_name, 0o600)
    os.replace(temp_name, path)


def percentile(values: list[float], current: float) -> float | None:
    clean = [x for x in values if math.isfinite(x)]
    if not clean:
        return None
    return round(100 * sum(x <= current for x in clean) / len(clean), 1)


def parse_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    try:
        if isinstance(value, (float, int)) or str(value).isdigit():
            return datetime.fromtimestamp(int(value), tz=timezone.utc).isoformat()
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
    except (ValueError, OSError):
        return str(value)
