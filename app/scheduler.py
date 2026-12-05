from __future__ import annotations

import argparse
import time

from core import load_config
from refresh import refresh


def main() -> None:
    parser = argparse.ArgumentParser(description="按固定间隔刷新工作台；前台运行，Ctrl-C 停止")
    parser.add_argument("--minutes", type=int, default=None)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    minutes = args.minutes or load_config()["operations"]["refresh_minutes"]
    if minutes < 1:
        raise SystemExit("刷新间隔至少 1 分钟")
    while True:
        try:
            result = refresh()
            print(f"{result['generated_at']} quality={result['quality']['status']} errors={len(result['errors'])}", flush=True)
        except Exception as exc:
            print(f"refresh failed: {exc}", flush=True)
        if args.once:
            break
        time.sleep(minutes * 60)


if __name__ == "__main__":
    main()
