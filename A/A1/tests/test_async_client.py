"""
异步 HTTP 客户端离线验收（阶段 1）

不联网：启动本机 aiohttp 测试服务器，验证
  - GBK/GB2312 页面编码识别
  - 反爬纯文本识别
  - 404 不重试、5xx 指数退避、429 尊重 Retry-After
  - robots 禁止时不请求目标资源、同域 robots 只取一次
  - 同域名请求间隔
  - 流式下载的 SHA1、大小上限、临时文件清理

运行：python A/A1/tests/test_async_client.py
"""

import asyncio
import hashlib
import os
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

for _p in Path(__file__).resolve().parents:
    if (_p / "common" / "crawler_common.py").exists():
        sys.path.insert(0, str(_p))
        break
else:
    raise RuntimeError("找不到仓库根（common/crawler_common.py）")

import aiohttp
from aiohttp import web

from common.async_client import AsyncHttpClient, AsyncHttpConfig
from common.crawler_common import blocking_reason_text


STATE = {
    "counts": Counter(),
    "times": defaultdict(list),
    "robots_disallow": False,
    "fail_500": 0,
    "fail_429": 0,
}


async def handler(request: web.Request) -> web.StreamResponse:
    path = request.path
    STATE["counts"][path] += 1
    STATE["times"][path].append(asyncio.get_running_loop().time())

    if path == "/robots.txt":
        if STATE["robots_disallow"]:
            return web.Response(
                text="User-agent: *\nDisallow: /blocked\n",
                content_type="text/plain")
        raise web.HTTPNotFound()

    if path == "/page-gbk":
        body = ('<html><head><meta charset="gbk"></head>'
                '<body><p>中文正文测试</p></body></html>').encode("gbk")
        return web.Response(body=body, headers={"Content-Type": "text/html"})

    if path == "/page":
        return web.Response(
            text="<html><body><p>正常新闻内容</p></body></html>",
            content_type="text/html")

    if path == "/blocked":
        return web.Response(text="<html><body>不应被请求</body></html>",
                            content_type="text/html")

    if path == "/status/404":
        raise web.HTTPNotFound()

    if path == "/retry/500":
        STATE["fail_500"] += 1
        if STATE["fail_500"] <= 2:
            return web.Response(status=500, text="boom")
        return web.Response(text="<html>ok</html>", content_type="text/html")

    if path == "/retry/429":
        STATE["fail_429"] += 1
        if STATE["fail_429"] == 1:
            return web.Response(status=429, text="slow down",
                                headers={"Retry-After": "1"})
        return web.Response(text="<html>ok</html>", content_type="text/html")

    if path == "/download/pdf":
        body = b"%PDF-1.4\n" + b"x" * 2048
        return web.Response(body=body, content_type="application/pdf")

    if path == "/download/big":
        return web.Response(body=b"x" * 4096,
                            content_type="application/octet-stream")

    if path == "/download/chunked-big":
        resp = web.StreamResponse()
        resp.content_type = "application/octet-stream"
        await resp.prepare(request)
        try:
            for _ in range(100):
                await resp.write(b"x" * 100)
            await resp.write_eof()
        except (ConnectionResetError, RuntimeError):
            pass
        return resp

    if path == "/download/small":
        return web.Response(body=b"x" * 100,
                            content_type="application/octet-stream")

    raise web.HTTPNotFound()


def _cfg(**overrides):
    base = dict(
        max_connections=8,
        max_connections_per_host=4,
        host_min_interval=0.0,
        host_jitter=0.0,
        connect_timeout=5.0,
        sock_read_timeout=5.0,
        page_total_timeout=15.0,
        download_total_timeout=15.0,
        max_retries=3,
        backoff_base=0.01,
        backoff_max=0.05,
        retry_after_max=5.0,
        robots_enforce=True,
        robots_timeout=5.0,
        max_binary_bytes=20 * 1024 * 1024,
    )
    base.update(overrides)
    return AsyncHttpConfig(**base)


async def test_encoding(base):
    async with AsyncHttpClient(_cfg(host_min_interval=1.0)) as client:
        page = await client.fetch_page(base + "/page-gbk")
        assert page.ok, page.error
        assert page.encoding == "gb18030", page.encoding
        assert "中文正文测试" in page.text
    print("PASS 编码识别（GBK → gb18030）")


async def test_blocking_text():
    assert blocking_reason_text("<html>百度安全验证</html>")
    assert not blocking_reason_text("<html><body>正常新闻内容</body></html>")
    print("PASS 反爬纯文本识别")


async def test_404_no_retry(base):
    STATE["counts"]["/status/404"] = 0
    async with AsyncHttpClient(_cfg()) as client:
        page = await client.fetch_page(base + "/status/404")
        assert not page.ok
        assert page.status == 404
        assert not page.retryable
        assert STATE["counts"]["/status/404"] == 1
    print("PASS 404 不重试")


async def test_5xx_retry(base):
    STATE["fail_500"] = 0
    STATE["counts"]["/retry/500"] = 0
    async with AsyncHttpClient(_cfg()) as client:
        page = await client.fetch_page(base + "/retry/500")
        assert page.ok, page.error
        assert STATE["counts"]["/retry/500"] == 3
    print("PASS 5xx 指数退避重试")


async def test_429_retry_after(base):
    STATE["fail_429"] = 0
    STATE["counts"]["/retry/429"] = 0
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    async with AsyncHttpClient(_cfg()) as client:
        page = await client.fetch_page(base + "/retry/429")
        elapsed = loop.time() - t0
        assert page.ok, page.error
        assert STATE["counts"]["/retry/429"] == 2
        assert elapsed >= 0.9, elapsed
    print("PASS 429 尊重 Retry-After")


async def test_robots_disallow(base):
    STATE["robots_disallow"] = True
    STATE["counts"]["/blocked"] = 0
    try:
        async with AsyncHttpClient(_cfg(host_min_interval=0.0)) as client:
            page = await client.fetch_page(base + "/blocked")
            assert page.blocked
            assert page.error == "robots 禁止"
            assert STATE["counts"]["/blocked"] == 0
    finally:
        STATE["robots_disallow"] = False
    print("PASS robots 禁止时不请求目标资源")


async def test_robots_cached_once(base):
    STATE["counts"]["/robots.txt"] = 0
    async with AsyncHttpClient(_cfg()) as client:
        for i in range(10):
            page = await client.fetch_page(base + f"/page?i={i}")
            assert page.ok, page.error
    assert STATE["counts"]["/robots.txt"] == 1, STATE["counts"]["/robots.txt"]
    print("PASS 同域 robots.txt 只取一次")


async def test_host_interval(base):
    STATE["times"]["/page"] = []
    async with AsyncHttpClient(_cfg(host_min_interval=0.15)) as client:
        for i in range(3):
            page = await client.fetch_page(base + f"/page?i={i}")
            assert page.ok, page.error
    times = STATE["times"]["/page"][-3:]
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert len(gaps) == 2
    assert all(g >= 0.13 for g in gaps), gaps
    print(f"PASS 同域名请求间隔（{['%.2f' % g for g in gaps]}）")


async def test_download_sha1(base):
    with tempfile.TemporaryDirectory() as d:
        async with AsyncHttpClient(_cfg()) as client:
            dl = await client.download(base + "/download/pdf", d, ext=".pdf",
                                       min_bytes=1024)
        assert dl.status == "ok", dl.error
        assert os.path.exists(dl.path)
        data = Path(dl.path).read_bytes()
        assert dl.sha1 == hashlib.sha1(data).hexdigest()
        assert os.path.basename(dl.path).startswith(dl.sha1[:12])
        assert not any(name.endswith(".part") for name in os.listdir(d))
    print("PASS 流式下载 SHA1 与原子落盘")


async def test_download_too_large(base):
    with tempfile.TemporaryDirectory() as d:
        async with AsyncHttpClient(_cfg()) as client:
            dl = await client.download(base + "/download/big", d,
                                       max_bytes=512, min_bytes=1)
        assert dl.status == "failed"
        assert "超限" in dl.error
        assert os.listdir(d) == [], os.listdir(d)
    with tempfile.TemporaryDirectory() as d:
        async with AsyncHttpClient(_cfg()) as client:
            dl = await client.download(base + "/download/chunked-big", d,
                                       max_bytes=512, min_bytes=1)
        assert dl.status == "failed"
        assert os.listdir(d) == [], os.listdir(d)
    print("PASS 下载超限立即终止并清理临时文件")


async def test_download_too_small(base):
    with tempfile.TemporaryDirectory() as d:
        async with AsyncHttpClient(_cfg()) as client:
            dl = await client.download(base + "/download/small", d,
                                       min_bytes=1024)
        assert dl.status == "failed"
        assert "过小" in dl.error
        assert os.listdir(d) == []
    print("PASS 下载过小判为错误页")


async def main():
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    base = f"http://127.0.0.1:{port}"

    try:
        await test_encoding(base)
        await test_blocking_text()
        await test_404_no_retry(base)
        await test_5xx_retry(base)
        await test_429_retry_after(base)
        await test_robots_disallow(base)
        await test_robots_cached_once(base)
        await test_host_interval(base)
        await test_download_sha1(base)
        await test_download_too_large(base)
        await test_download_too_small(base)
    finally:
        await runner.cleanup()
    print("\n全部通过。")


if __name__ == "__main__":
    asyncio.run(main())
