"""
并发上限验收（阶段 3 验证缺口）

本地服务器记录同时在途的附件请求，分别验证：
  - 单篇文章附件并发（Semaphore 2）
  - 单域名连接上限（limit_per_host 2）
  - 全局连接上限（limit 4）

运行：python A/A1/tests/test_concurrency_limits.py
"""

import asyncio
import io
import sys
import tempfile
import threading
import zipfile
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

N_ATTACH = 8
STATE = {"cur": 0, "max": 0, "count": 0}


def _docx_bytes(text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml",
                   '<w:document><w:body><w:p><w:r><w:t>' + text +
                   '</w:t></w:r></w:p></w:body></w:document>')
        z.writestr("padding.bin", b"x" * 2048)
    return buf.getvalue()


DOCX = _docx_bytes("并发测试附件")
LINKS = "".join(f'<a href="/files/a{i}.docx">附件{i}</a>' for i in range(N_ATTACH))
BODY = ("<html><body><p>这是并发上限测试正文，内容足够长以确保正文抽取器"
        "能够识别并保留它。用于验证附件并发与连接池限制。</p>"
        + LINKS + "</body></html>")


async def handler(request: web.Request) -> web.StreamResponse:
    path = request.path
    if path == "/robots.txt":
        raise web.HTTPNotFound()
    if path == "/article":
        return web.Response(text=BODY, content_type="text/html")
    if path.startswith("/files/"):
        STATE["cur"] += 1
        STATE["count"] += 1
        STATE["max"] = max(STATE["max"], STATE["cur"])
        try:
            await asyncio.sleep(0.2)
            return web.Response(body=DOCX,
                                content_type="application/octet-stream")
        finally:
            STATE["cur"] -= 1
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


def _run_case(out_root, base, global_limit, per_host, attach_conc):
    out_root.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([{
        "article_id": "p1",
        "title": "并发测试",
        "url": f"{base}/article",
        "real_url": "",
        "source": "测试源",
        "date": "2026-11-20",
        "keyword": "科技金融",
        "level3_code": "A101",
        "level3_name": "高新技术企业数量",
        "unit": "家",
        "region_code": "440100",
        "region_name": "广州市",
    }]).to_csv(out_root / "tech_fin_news.csv", index=False,
               encoding="utf-8-sig")

    STATE.update(cur=0, max=0, count=0)
    fetch_async.main([
        "--output-dir", str(out_root),
        "--kinds", "search",
        "--limit", "1",
        "--concurrency", "1",
        "--global-limit", str(global_limit),
        "--per-host-limit", str(per_host),
        "--attach-concurrency", str(attach_conc),
        "--host-interval", "0",
        "--host-jitter", "0",
        "--max-retries", "0",
        "--batch-size", "5",
        "--flush-interval", "0.1",
    ])
    return STATE["max"], STATE["count"]


def main():
    server = ServerThread()
    server.start()
    server.ready.wait(timeout=10)
    base = f"http://127.0.0.1:{server.port}"
    try:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)

            # 1) 单文章附件 Semaphore(2)
            peak, count = _run_case(root / "case_attach", base, 8, 8, 2)
            assert count == N_ATTACH, count
            assert 2 <= peak <= 2, f"单文章附件并发应为 2，实测 {peak}"

            # 2) 单域名连接上限 2
            peak, count = _run_case(root / "case_host", base, 16, 2, 8)
            assert count == N_ATTACH, count
            assert 2 <= peak <= 2, f"单域名并发应为 2，实测 {peak}"

            # 3) 全局连接上限 4
            peak, count = _run_case(root / "case_global", base, 4, 4, 8)
            assert count == N_ATTACH, count
            assert 2 <= peak <= 4, f"全局并发应不超过 4，实测 {peak}"

        print("PASS 并发上限（单文章 2 / 单域 2 / 全局 4）")
    finally:
        server.stop()


if __name__ == "__main__":
    main()
