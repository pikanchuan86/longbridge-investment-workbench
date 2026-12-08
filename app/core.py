from __future__ import annotations

from contextlib import contextmanager
import fcntl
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


def round_or_none(value: float | None, digits: int = 2) -> float | None:
    return round(value, digits) if value is not None else None


def load_config() -> dict[str, Any]:
    path = CONFIG_PATH if CONFIG_PATH.exists() else EXAMPLE_CONFIG_PATH
    return json.loads(path.read_text(encoding="utf-8"))


def broker_enabled(config: dict[str, Any], broker: str) -> bool:
    return config.get("brokers", {}).get(broker, {}).get("enabled", True) is not False


def is_usable_account_module(module: str, value: Any) -> bool:
    return isinstance(value, dict) and bool(value.get("overview")) if module == "portfolio" else bool(value)


def scoped_account(raw: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """Exclude a disabled broker's cache as well as its live fetch, without rewriting history."""
    result = dict(raw)
    if not broker_enabled(config, "futu"):
        result.pop("futu", None)
        result["fallbacks"] = [r for r in result.get("fallbacks", []) if r.get("module") not in ("futu", "futu_account")]
    return result


def _atomic_write(path: Path, data: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "wb" if isinstance(data, bytes) else "w"
    kwargs = {} if isinstance(data, bytes) else {"encoding": "utf-8"}
    with tempfile.NamedTemporaryFile(mode, dir=path.parent, delete=False, **kwargs) as handle:
        handle.write(data)
        temp_name = handle.name
    os.chmod(temp_name, 0o600)
    os.replace(temp_name, path)


def write_json_atomic(path: Path, payload: Any) -> None:
    _atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def write_json_gz_atomic(path: Path, payload: Any, compresslevel: int = 6) -> None:
    encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    _atomic_write(path, gzip.compress(encoded, compresslevel=compresslevel))


def write_text_atomic(path: Path, content: str) -> None:
    _atomic_write(path, content)


def read_json_safe(path: Path, default: Any = None) -> Any:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if default is None and not isinstance(data, dict):
            return {}
        return data
    except (OSError, ValueError):
        return {} if default is None else default


def read_json_maybe_gz(path: Path) -> Any:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return json.load(handle)
    return json.loads(path.read_text(encoding="utf-8"))


def iso_datetime(value: Any, *, assume_utc: bool = False) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None and assume_utc:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed
    except (TypeError, ValueError):
        return None


@contextmanager
def file_lock(path: Path, *, blocking: bool = True, error_message: str | None = None, mode: str = "a"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open(mode) as handle:
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(handle.fileno(), flags)
        except BlockingIOError as exc:
            if error_message is not None:
                raise RuntimeError(error_message) from exc
            raise
        yield handle


def percentile(values: list[float], current: float) -> float | None:
    clean = [x for x in values if math.isfinite(x)]
    return round(100 * sum(x <= current for x in clean) / len(clean), 1) if clean else None


def parse_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    try:
        if isinstance(value, (float, int)) or str(value).isdigit():
            return datetime.fromtimestamp(int(value), tz=timezone.utc).isoformat()
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
    except (ValueError, OSError):
        return str(value)
