"""
异步抓取端到端离线验收（阶段 2/3）

本地 aiohttp 服务器 + 临时数据根，验证：
  - 正文/附件落盘、JSON/TXT/index/body_progress 结构
  - 附件成功解析（docx）
  - 正文 ok + 附件可重试失败 → JSON ok + attach_pending=true，台账 partial
  - 附件永久失败（404）→ 文章 ok，台账 ok，n_attach_failed 可见
  - 第二次运行只补附件、不重抓网页；永久失败不重复请求
  - 断点续跑跳过真正成功的文章

运行：python A/A1/tests/test_fetch_async_flow.py
"""

import asyncio
import io
import json
import sys
import tempfile
import threading
import zipfile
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

STATE = {
    "counts": Counter(),
    "flaky_fail": True,
}


def _docx_bytes(text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "word/document.xml",
            '<?xml version="1.0"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/'
            'wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>'
            + text +
            '</w:t></w:r></w:p></w:body></w:document>')
        # 填充到 1KB 以上，避免被 ATTACH_MIN_BYTES 判为错误页
        z.writestr("padding.bin", b"x" * 2048)
    return buf.getvalue()


DOCX = _docx_bytes("附件正文内容")
BODY = ("<html><body><p>这是一篇用于测试异步抓取的正常新闻正文，"
        "内容足够长，以确保正文抽取器能够识别并保留它。"
        "科技金融指数研究需要稳定的正文抓取与附件解析能力。</p>{links}</body></html>")


async def handler(request: web.Request) -> web.StreamResponse:
    path = request.path
    STATE["counts"][path] += 1

    if path == "/robots.txt":
        raise web.HTTPNotFound()
    if path == "/article1":
        return web.Response(
            text=BODY.format(links='<a href="/files/ok.docx">附件</a>'),
            content_type="text/html")
    if path == "/article2":
        return web.Response(
            text=BODY.format(links='<a href="/files/flaky.docx">附件</a>'),
            content_type="text/html")
    if path == "/article3":
        return web.Response(
            text=BODY.format(links='<a href="/files/missing.docx">附件</a>'),
            content_type="text/html")
    if path == "/article4":
        return web.Response(text=BODY.format(links=""), content_type="text/html")
    if path == "/article5":
        return web.Response(status=500, text="boom")
    if path == "/files/ok.docx":
        return web.Response(body=DOCX, content_type="application/octet-stream")
    if path == "/files/flaky.docx":
        if STATE["flaky_fail"]:
            return web.Response(status=503, text="temporary")
        return web.Response(body=DOCX, content_type="application/octet-stream")
    if path == "/files/missing.docx":
        raise web.HTTPNotFound()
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


def _write_inputs(out_root, base):
    rows = []
    for i in range(1, 6):
        rows.append({
            "article_id": f"t{i}",
            "title": f"测试文章{i}",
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
        })
    out_root.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(
        out_root / "tech_fin_news.csv", index=False, encoding="utf-8-sig")


def _run(out_root):
    fetch_async.main([
        "--output-dir", str(out_root),
        "--kinds", "search",
        "--concurrency", "4",
        "--host-interval", "0",
        "--max-retries", "0",
        "--batch-size", "10",
        "--flush-interval", "0.1",
    ])


def _json(out_root, aid):
    return json.loads((out_root / "body_cache" / aid[:2] / f"{aid}.json")
                      .read_text(encoding="utf-8"))


def _last_status(out_root):
    df = pd.read_csv(out_root / "body_cache" / "body_progress.csv",
                     dtype=str, encoding="utf-8-sig").fillna("")
    df = df[df["source"] == "body"].drop_duplicates(subset=["plan_key"], keep="last")
    return dict(zip(df["plan_key"], df["status"]))


def main():
    server = ServerThread()
    server.start()
    server.ready.wait(timeout=10)
    base = f"http://127.0.0.1:{server.port}"
    try:
        with tempfile.TemporaryDirectory() as d:
            out_root = Path(d)
            _write_inputs(out_root, base)

            # ---------- 第一次运行 ----------
            _run(out_root)

            o1 = _json(out_root, "t1")
            assert o1["status"] == "ok", o1["status"]
            assert "测试异步抓取" in o1["body_text"]
            assert len(o1["attachments"]) == 1
            assert o1["attachments"][0]["status"] == "ok"
            assert o1["attachments"][0]["text_method"] == "zip-docx"
            assert "附件正文内容" in Path(
                o1["attachments"][0]["text_path"]).read_text(encoding="utf-8")
            assert not o1["attach_pending"]

            o2 = _json(out_root, "t2")
            assert o2["status"] == "ok", o2["status"]
            assert o2["attach_pending"] is True
            assert o2["attachments"][0]["status"] == "pending"
            assert o2["attachments"][0]["retryable"] is True

            o3 = _json(out_root, "t3")
            assert o3["status"] == "ok", o3["status"]
            assert o3["attach_pending"] is False
            assert o3["attachments"][0]["status"] == "failed"
            assert o3["attachments"][0]["retryable"] is False
            assert o3["n_attach_failed"] == 1

            o4 = _json(out_root, "t4")
            assert o4["status"] == "ok" and o4["attachments"] == []

            o5 = _json(out_root, "t5")
            assert o5["status"] == "failed"

            # TXT 与索引/台账
            assert (out_root / "body_cache" / "t1" / "t1.txt").read_text(
                encoding="utf-8").strip()
            run_dirs = sorted(p for p in out_root.iterdir() if p.is_dir()
                              and p.name[0].isdigit())
            index = pd.read_csv(run_dirs[0] / "body_index.csv",
                                dtype=str, encoding="utf-8-sig").fillna("")
            status_by_id = dict(zip(index["article_id"], index["status"]))
            assert status_by_id["t2"] == "partial", status_by_id
            assert status_by_id["t3"] == "ok", status_by_id
            assert status_by_id["t5"] == "failed", status_by_id
            assert "n_attach_pending" in index.columns
            assert "n_attach_failed" in index.columns

            st = _last_status(out_root)
            assert st["t1"] == "ok" and st["t2"] == "partial"
            assert st["t3"] == "ok" and st["t5"] == "failed"

            # ---------- 第二次运行：只补附件 ----------
            STATE["flaky_fail"] = False
            before = Counter(STATE["counts"])
            _run(out_root)

            o2b = _json(out_root, "t2")
            assert o2b["attach_pending"] is False
            assert o2b["attachments"][0]["status"] == "ok"
            assert o2b["attachments"][0]["text_method"] == "zip-docx"
            assert "附件正文内容" in Path(
                o2b["attachments"][0]["text_path"]).read_text(encoding="utf-8")

            # 补抓不重抓网页：article2 只应在第一次运行时请求过
            assert STATE["counts"]["/article2"] - before["/article2"] == 0
            # 永久失败不重复请求；成功文章被跳过
            assert STATE["counts"]["/article1"] - before["/article1"] == 0
            assert STATE["counts"]["/article3"] - before["/article3"] == 0
            assert STATE["counts"]["/files/missing.docx"] - before["/files/missing.docx"] == 0
            # 失败文章会重试
            assert STATE["counts"]["/article5"] - before["/article5"] == 1

            st2 = _last_status(out_root)
            assert st2["t1"] == "ok" and st2["t2"] == "ok"
            assert st2["t3"] == "ok" and st2["t4"] == "ok" and st2["t5"] == "failed"

            # 无临时文件残留
            for p in (out_root / "body_cache" / "attach").rglob("*.part"):
                raise AssertionError(f"残留临时文件：{p}")

        print("PASS 异步抓取端到端（正文/附件/partial/补抓/续跑）")
    finally:
        server.stop()


if __name__ == "__main__":
    main()
