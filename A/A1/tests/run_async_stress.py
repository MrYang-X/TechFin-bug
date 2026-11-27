"""
异步抓取压测入口：记录 wall time 与进程峰值 RSS

用法：
  python A/A1/tests/run_async_stress.py --output-dir E:/Python/bug_ab_test/stress --limit 100
  python A/A1/tests/run_async_stress.py --output-dir ... --limit 100 --kinds official

注意：--kinds 会吞掉其后的所有参数，故本脚本把它放在最后。
"""

import argparse
import json
import sys
import threading
import time
from pathlib import Path

for _p in Path(__file__).resolve().parents:
    if (_p / "common" / "crawler_common.py").exists():
        sys.path.insert(0, str(_p))
        break
else:
    raise RuntimeError("找不到仓库根（common/crawler_common.py）")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fetch"))

import psutil

import techfin_fetch_async as fetch_async


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--limit", type=int, default=100)
    ap.add_argument("--kinds", nargs="*", default=["search", "official"])
    ap.add_argument("--report", default=None)
    args = ap.parse_args()

    proc = psutil.Process()
    samples = []
    stop = threading.Event()

    def sampler():
        while not stop.is_set():
            try:
                samples.append(proc.memory_info().rss)
            except Exception:
                break
            stop.wait(0.2)

    thread = threading.Thread(target=sampler, daemon=True)
    thread.start()

    argv = ["--output-dir", args.output_dir, "--limit", str(args.limit)]
    if args.kinds:
        argv += ["--kinds", *args.kinds]

    t0 = time.time()
    try:
        fetch_async.main(argv)
    finally:
        elapsed = time.time() - t0
        stop.set()
        thread.join(timeout=2)

    peak = max(samples) if samples else 0
    result = {
        "limit": args.limit,
        "kinds": args.kinds,
        "elapsed_seconds": round(elapsed, 1),
        "peak_rss_mb": round(peak / 1024 / 1024, 1),
    }
    text = json.dumps(result, ensure_ascii=False)
    print(f"[压测] {text}")
    if args.report:
        Path(args.report).write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[已写入] {args.report}")


if __name__ == "__main__":
    main()
