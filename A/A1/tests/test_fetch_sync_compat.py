"""
同步抓取兼容性回归（重构后）

确认 techfin_fetch_body.py 的 process_one 尾部重构（assemble_article_obj /
build_index_row / 原子写 / INDEX_COLS 新增列）没有改变原有行为：
  - 正文与附件正常落盘
  - 附件解析仍走 docx(zipfile) 路径
  - body_index.csv 含新增的 n_attach_pending / n_attach_failed
  - body_progress.csv 仍为 ok

运行：python A/A1/tests/test_fetch_sync_compat.py
"""

import io
import json
import sys
import tempfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

for _p in Path(__file__).resolve().parents:
    if (_p / "common" / "crawler_common.py").exists():
        sys.path.insert(0, str(_p))
        break
else:
    raise RuntimeError("找不到仓库根（common/crawler_common.py）")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fetch"))

import pandas as pd

import techfin_fetch_body as sync_body


def _docx_bytes(text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "word/document.xml",
            '<w:document><w:body><w:p><w:r><w:t>' + text +
            '</w:t></w:r></w:p></w:body></w:document>')
        z.writestr("padding.bin", b"x" * 2048)
    return buf.getvalue()


DOCX = _docx_bytes("同步附件正文")
BODY = ("<html><body><p>这是同步抓取兼容性测试的正文内容。"
        "内容足够长，确保 trafilatura 或 BeautifulSoup 能识别并保留它。"
        "重构后的 process_one 不应改变正文与附件的行为。</p>"
        '<a href="/ok.docx">附件</a></body></html>')


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/robots.txt":
            self.send_response(404)
            self.end_headers()
            return
        if self.path == "/article":
            data = BODY.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/ok.docx":
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(DOCX)))
            self.end_headers()
            self.wfile.write(DOCX)
            return
        self.send_response(404)
        self.end_headers()


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with tempfile.TemporaryDirectory() as d:
            out_root = Path(d)
            pd.DataFrame([{
                "article_id": "s1",
                "title": "同步兼容测试",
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
            }]).to_csv(out_root / "tech_fin_news.csv",
                       index=False, encoding="utf-8-sig")

            sync_body.main(["--output-dir", str(out_root),
                            "--kinds", "search", "--limit", "1"])

            obj = json.loads((out_root / "body_cache" / "s1" / "s1.json")
                             .read_text(encoding="utf-8"))
            assert obj["status"] == "ok", obj["status"]
            assert "同步抓取兼容性测试" in obj["body_text"]
            assert len(obj["attachments"]) == 1
            att = obj["attachments"][0]
            assert att["status"] == "ok", att
            assert att["text_method"] == "zip-docx", att
            assert "同步附件正文" in Path(att["text_path"]).read_text(
                encoding="utf-8")
            assert "attach_pending" not in obj  # 同步路径保持旧 JSON 形状

            runs = sorted(p for p in out_root.iterdir()
                          if p.is_dir() and p.name[:1].isdigit())
            assert runs
            index = pd.read_csv(runs[0] / "body_index.csv",
                                dtype=str, encoding="utf-8-sig").fillna("")
            assert list(index["status"]) == ["ok"]
            assert "n_attach_pending" in index.columns
            assert "n_attach_failed" in index.columns

            prog = pd.read_csv(out_root / "body_cache" / "body_progress.csv",
                               dtype=str, encoding="utf-8-sig").fillna("")
            assert list(prog["status"])[-1] == "ok"
            for p in (out_root / "body_cache").rglob("*.tmp"):
                raise AssertionError(f"残留临时文件：{p}")

        print("PASS 同步抓取兼容性（正文/附件/索引/台账）")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
