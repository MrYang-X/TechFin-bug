"""
缓存保护与台账补记验收

本地 aiohttp 服务器 + 临时数据根，验证：
  - 缓存完整但 body_progress.csv 缺失：不重抓网页，自动补记 ok；
  - --refresh 重抓失败/无正文：保留已有完整 JSON/TXT，索引记 skipped；
  - 旧缓存只有 partial（正文 ok + 附件待补）时，失败结果同样不得覆盖；
  - 没有旧缓存时失败结果照常落盘，避免保护过度。

运行：python A/A1/tests/test_cache_guard.py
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
    "version": "v1",
    "fail": {"4"},          # 返回 500 的文章编号，如 {"1", "3"}；k4 首轮即失败
    "attach_ok": False,     # 附件是否成功（False 时返回 503，制造 partial）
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


def _body(version, with_link):
    link = '<a href="/files/flaky.docx">附件</a>' if with_link else ""
    return ("<html><body><p>"
            f"版本{version}：这是用于缓存保护测试的正文，"
            "内容足够长，以确保正文抽取器能够识别并保留它。"
            "科技金融指数研究需要稳定的正文抓取与缓存保护能力。"
            f"</p>{link}</body></html>")


async def handler(request: web.Request) -> web.StreamResponse:
    path = request.path
    STATE["counts"][path] += 1
    if path == "/robots.txt":
        raise web.HTTPNotFound()
    if path in ("/article1", "/article2", "/article3", "/article4"):
        aid = path[-1]
        if aid in STATE["fail"]:
            return web.Response(status=500, text="boom")
        return web.Response(
            text=_body(STATE["version"], with_link=(aid == "3")),
            content_type="text/html")
    if path == "/files/flaky.docx":
        if not STATE["attach_ok"]:
            return web.Response(status=503, text="temporary")
        return web.Response(body=DOCX, content_type="application/octet-stream")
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
    rows = [{
        "article_id": f"k{i}",
        "title": f"缓存保护测试文章{i}",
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
    } for i in range(1, 5)]
    out_root.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(
        out_root / "tech_fin_news.csv", index=False, encoding="utf-8-sig")


def _run(out_root, *extra):
    return fetch_async.main([
        "--output-dir", str(out_root),
        "--kinds", "search",
        "--concurrency", "4",
        "--host-interval", "0",
        "--max-retries", "0",
        "--batch-size", "10",
        "--flush-interval", "0.1",
        *extra,
    ])


def _json_path(out_root, aid):
    return out_root / "body_cache" / aid[:2] / f"{aid}.json"


def _txt_path(out_root, aid):
    return out_root / "body_cache" / aid[:2] / f"{aid}.txt"


def _read_json(out_root, aid):
    return json.loads(_json_path(out_root, aid).read_text(encoding="utf-8"))


def _last_status(out_root):
    path = out_root / "body_cache" / "body_progress.csv"
    assert path.exists(), "body_progress.csv 未生成"
    df = pd.read_csv(path, dtype=str, encoding="utf-8-sig").fillna("")
    df = df[df["source"] == "body"].drop_duplicates(subset=["plan_key"], keep="last")
    return dict(zip(df["plan_key"], df["status"]))


def _latest_run(out_root):
    runs = [p for p in out_root.iterdir() if p.is_dir() and p.name[:1].isdigit()]
    assert runs, "没有运行目录"
    return sorted(runs, key=lambda p: p.name)[-1]


def _latest_counts(out_root):
    return json.loads(
        (_latest_run(out_root) / "_run.json").read_text(encoding="utf-8")
    ).get("counts", {})


def _index_status(out_root):
    path = _latest_run(out_root) / "body_index.csv"
    assert path.exists(), "本轮未生成 body_index.csv"
    df = pd.read_csv(path, dtype=str, encoding="utf-8-sig").fillna("")
    return dict(zip(df["article_id"], df["status"]))


def main():
    server = ServerThread()
    server.start()
    server.ready.wait(timeout=10)
    base = f"http://127.0.0.1:{server.port}"
    try:
        with tempfile.TemporaryDirectory() as d:
            out_root = Path(d)
            _write_inputs(out_root, base)

            # ---------- 首轮：k1/k2 完整；k3 正文 ok + 附件 503（partial）；k4 失败 ----------
            rc = _run(out_root)
            assert rc == 0, rc
            assert _read_json(out_root, "k1")["status"] == "ok"
            assert _read_json(out_root, "k3")["attach_pending"] is True
            assert _read_json(out_root, "k4")["status"] == "failed"

            k1_json = _json_path(out_root, "k1").read_bytes()
            k1_txt = _txt_path(out_root, "k1").read_bytes()
            assert "版本v1" in _read_json(out_root, "k1")["body_text"]

            # ---------- 1) 台账缺失：完整缓存不重抓，并补记 ok ----------
            (out_root / "body_cache" / "body_progress.csv").unlink()
            before = Counter(STATE["counts"])
            rc = _run(out_root)
            assert rc == 0, rc

            # k1/k2 缓存完整，不得再请求网页；k3 只补附件；k4 重试
            assert STATE["counts"]["/article1"] - before["/article1"] == 0
            assert STATE["counts"]["/article2"] - before["/article2"] == 0
            assert _json_path(out_root, "k1").read_bytes() == k1_json
            assert _txt_path(out_root, "k1").read_bytes() == k1_txt

            st = _last_status(out_root)
            assert st["k1"] == "ok" and st["k2"] == "ok", st
            assert st["k3"] == "partial" and st["k4"] == "failed", st
            assert _latest_counts(out_root).get("skipped") == 2, _latest_counts(out_root)
            assert _latest_counts(out_root).get("protected") == 0

            # 补附件会更新 k3 的 attempts/attach_retry_time，刷新前重新取快照
            k3_json = _json_path(out_root, "k3").read_bytes()

            # ---------- 2) --refresh 重抓失败：保留旧缓存，索引记 skipped ----------
            STATE["version"] = "v2"
            STATE["fail"] = {"1", "3", "4"}
            before = Counter(STATE["counts"])
            rc = _run(out_root, "--refresh")
            assert rc == 0, rc

            # 确实发生了重抓：四篇网页各 +1
            for i in range(1, 5):
                assert STATE["counts"][f"/article{i}"] - before[f"/article{i}"] == 1, i

            # k1：旧缓存完整，失败结果不得覆盖
            assert _json_path(out_root, "k1").read_bytes() == k1_json
            assert _txt_path(out_root, "k1").read_bytes() == k1_txt
            # k3：旧缓存 partial（正文 ok + 附件待补），同样受保护
            assert _json_path(out_root, "k3").read_bytes() == k3_json
            o3 = _read_json(out_root, "k3")
            assert o3["status"] == "ok" and o3["attach_pending"] is True
            assert "版本v1" in o3["body_text"]
            # k2：刷新成功，替换为新版正文
            assert "版本v2" in _read_json(out_root, "k2")["body_text"]
            # k4：没有旧缓存，失败结果照常落盘
            assert _read_json(out_root, "k4")["status"] == "failed"

            counts = _latest_counts(out_root)
            assert counts.get("protected") == 2, counts
            assert counts.get("ok") == 1, counts

            idx = _index_status(out_root)
            assert idx["k1"] == "skipped" and idx["k3"] == "skipped", idx
            assert idx["k2"] == "ok" and idx["k4"] == "failed", idx

            st = _last_status(out_root)
            # 台账记录缓存真实状态：k1 完整 ok；k3 正文可用但附件待补 partial
            assert st["k1"] == "ok" and st["k3"] == "partial", st
            assert st["k4"] == "failed", st

            # ---------- 3) 再次普通运行：k1 仍被跳过 ----------
            before = Counter(STATE["counts"])
            rc = _run(out_root)
            assert rc == 0, rc
            assert STATE["counts"]["/article1"] - before["/article1"] == 0
            assert _json_path(out_root, "k1").read_bytes() == k1_json

        print("PASS 缓存保护与台账补记")
    finally:
        server.stop()


if __name__ == "__main__":
    main()
