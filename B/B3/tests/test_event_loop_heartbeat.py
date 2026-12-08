"""
事件循环心跳验收（阶段 3 验证缺口）

把附件解析替换为 0.4s 的阻塞函数，并发执行两个解析任务，
同时用 10ms 心跳协程记录事件循环的最大停顿：
  - 若解析在事件循环内执行，最大停顿 ≈0.4s；
  - 若解析在线程池执行，最大停顿应 <0.2s。

运行：python A/A1/tests/test_event_loop_heartbeat.py
"""

import asyncio
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

for _p in Path(__file__).resolve().parents:
    if (_p / "common" / "crawler_common.py").exists():
        sys.path.insert(0, str(_p))
        break
else:
    raise RuntimeError("找不到仓库根（common/crawler_common.py）")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fetch"))

import techfin_fetch_body as sync_body
import techfin_fetch_async as fetch_async


def slow_parse(path, ext):
    time.sleep(0.4)
    return "慢解析正文", "fake", False


async def main():
    original = sync_body.extract_attachment_text
    sync_body.extract_attachment_text = slow_parse
    pool = ThreadPoolExecutor(max_workers=2)
    try:
        with tempfile.TemporaryDirectory() as d:
            ctx = fetch_async.Context(
                cache_dir=d,
                attach_concurrency=2,
                save_html=False,
                parse_pool=pool,
                max_attach_attempts=3,
                attach_min_bytes=1,
                body_max_bytes=10 ** 9,
                refresh=False,
            )

            loop = asyncio.get_running_loop()
            gaps = []
            stop = asyncio.Event()

            async def heartbeat():
                last = loop.time()
                while not stop.is_set():
                    await asyncio.sleep(0.01)
                    now = loop.time()
                    gaps.append(now - last)
                    last = now

            hb = asyncio.create_task(heartbeat())
            t0 = loop.time()
            await asyncio.gather(
                ctx.run_parse(sync_body.extract_attachment_text, "a", ".pdf"),
                ctx.run_parse(sync_body.extract_attachment_text, "b", ".pdf"),
            )
            elapsed = loop.time() - t0
            stop.set()
            await hb

            max_gap = max(gaps) if gaps else 0.0
            assert elapsed >= 0.35, f"两个解析任务未并发执行：{elapsed:.3f}s"
            assert max_gap < 0.2, f"事件循环被阻塞 {max_gap:.3f}s"
            print(f"PASS 事件循环心跳（最大停顿 {max_gap * 1000:.1f}ms，"
                  f"两个解析耗时 {elapsed:.2f}s）")
    finally:
        sync_body.extract_attachment_text = original
        pool.shutdown(wait=True, cancel_futures=True)


if __name__ == "__main__":
    asyncio.run(main())
