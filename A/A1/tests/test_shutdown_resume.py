"""
Ctrl+C 优雅退出与断点续跑验收（阶段 4）

本地慢速服务器 + 定时 SIGINT：
  - 第一次 Ctrl+C：停止接收新任务、在途任务收尾、已完成结果落盘；
  - 台账/索引可正常解析，无 .part 残留；
  - 中止时 main() 返回 130（run_all.py 据此中止后续步骤）；
  - 立即重跑：只补未完成文章，最终全部 ok，main() 返回 0。

运行：python A/A1/tests/test_shutdown_resume.py
"""

import asyncio
import json
import os
import signal
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

for _p in Path(__file__).resolve().parents:
    if (_p / "common" / "crawler_common.py").exists():
        sys.path.insert(0, str(_p))
        break
else:
    raise RuntimeError("找不到仓库根（common/crawler_common.py）")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fetch"))

import pandas as pd
from aiohttp import web

import techfin_fetch_async as fetch_async

STATE = {"requests": Counter(), "first_seen": False}
N = 40
BODY = ("<html><body><p>这是用于 Ctrl+C 中断与断点续跑验证的正文。"
        "内容足够长，确保正文抽取器能够识别并保留它。"
        "异步抓取应该在收到中断时停止接收新任务，并让在途任务合理收尾。</p></body></html>")


async def handler(request: web.Request) -> web.StreamResponse:
    path = request.path
    STATE["requests"][path] += 1
    STATE["first_seen"] = True
    if path == "/robots.txt":
        raise web.HTTPNotFound()
    if path.startswith("/article"):
        await asyncio.sleep(0.3)
        return web.Response(text=BODY, content_type="text/html")
    raise web.HTTPNotFound()


class ServerThread(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.port = None
        self.loop = None
        self.runner = None
        self.ready = threading.Event()

    def run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._start())
        self.ready.set()
        self.loop.run_forever()

    async def _start(self):
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handler)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = self.runner.addresses[0][1]

    def stop(self):
        if self.loop is not None and self.runner is not None:
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    self.runner.cleanup(), self.loop)
                fut.result(timeout=5)
            except Exception:
                pass
            self.loop.call_soon_threadsafe(self.loop.stop)
        self.join(timeout=5)


def _write_inputs(out_root, base, n=30):
    rows = [{
        "article_id": f"c{i:02d}",
        "title": f"中断测试文章{i}",
        "url": f"{base}/article{i}",
        "real_url": "",
        "source": "测试源",
        "date": "2026-11-20",
        "keyword": "科技金融",
        "level3_code": "A101",
        "level3_name": "高新技术企业数量",
        "unit": "家",
        "region_code": "440100",
        "region_name": "广州市",
    } for i in range(n)]
    out_root.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(
        out_root / "tech_fin_news.csv", index=False, encoding="utf-8-sig")


def _args(out_root):
    return [
        "--output-dir", str(out_root),
        "--kinds", "search",
        "--concurrency", "4",
        "--host-interval", "0",
        "--max-retries", "0",
        "--batch-size", "5",
        "--flush-interval", "0.1",
        "--shutdown-grace", "1.5",
    ]


def _progress(out_root):
    path = out_root / "body_cache" / "body_progress.csv"
    assert path.exists(), "body_progress.csv 未生成"
    df = pd.read_csv(path, dtype=str, encoding="utf-8-sig").fillna("")
    df = df[df["source"] == "body"].drop_duplicates(subset=["plan_key"], keep="last")
    return dict(zip(df["plan_key"], df["status"]))


def _latest_run(out_root):
    runs = sorted(
        (p for p in out_root.iterdir() if p.is_dir() and p.name[:1].isdigit()),
        key=lambda p: p.name)
    assert runs
    return runs[-1]


def _latest_status(out_root):
    runs = [p for p in out_root.iterdir()
            if p.is_dir() and p.name[:1].isdigit()]
    assert runs
    run = sorted(runs, key=lambda p: p.name)[-1]
    return json.loads((run / "_run.json").read_text(encoding="utf-8")).get("status")


def main():
    server = ServerThread()
    server.start()
    server.ready.wait(timeout=10)
    base = f"http://127.0.0.1:{server.port}"

    try:
        with tempfile.TemporaryDirectory() as d:
            out_root = Path(d)
            _write_inputs(out_root, base, n=N)

            def trigger():
                # 等第一篇文章请求真正开始，确保信号处理器已安装
                while not STATE["first_seen"]:
                    time.sleep(0.02)
                time.sleep(0.4)
                signal.raise_signal(signal.SIGINT)

            threading.Thread(target=trigger, daemon=True).start()
            rc1 = fetch_async.main(_args(out_root))
            assert rc1 == 130, f"Ctrl+C 后退出码应为 130，实际 {rc1}"

            # 中断后：台账/索引可读，且已完成的文章已落盘
            st = _progress(out_root)
            assert st, "中断后没有任何进度落盘"
            assert any(s == "ok" for s in st.values()), st
            assert _latest_status(out_root) == "interrupted", _latest_status(out_root)
            for run in (p for p in out_root.iterdir()
                        if p.is_dir() and p.name[:1].isdigit()):
                idx = run / "body_index.csv"
                if idx.exists():
                    pd.read_csv(idx, dtype=str, encoding="utf-8-sig")
            done_before = sum(1 for s in st.values() if s == "ok")
            assert done_before < N, f"中断测试未生效（已完成 {done_before} 篇）"

            # 立即重跑：应跳过已完成文章，补齐其余文章
            rc2 = fetch_async.main(_args(out_root))
            assert rc2 == 0, f"续跑正常完成应为 0，实际 {rc2}"
            st2 = _progress(out_root)
            assert len(st2) == N, len(st2)
            assert all(s == "ok" for s in st2.values()), st2

            # 无临时文件残留
            for p in (out_root / "body_cache" / "attach").rglob("*.part"):
                raise AssertionError(f"残留临时文件：{p}")

        print("PASS Ctrl+C 优雅退出与断点续跑")
    finally:
        server.stop()


if __name__ == "__main__":
    main()
