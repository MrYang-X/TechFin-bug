"""
科技金融指数研究 · 二级抓取（异步版）：正文 + 文字型附件

与同步版 techfin_fetch_body.py 的关系：
  - 本脚本只负责**异步获取**（网页、附件）、**任务调度**与**结果落盘**；
  - HTML/PDF/Excel/Word 等**解析逻辑仍复用同步脚本**，通过有界线程池执行，
    不阻塞事件循环；
  - 同步脚本保持可运行，作为回退入口。

关键行为：
  - 8 篇文章并发、全局 16 连接、单域 2 连接、同域请求间隔沿用 HOST_MIN_INTERVAL；
  - 单篇文章附件并发 2；附件解析线程 2；
  - 附件流式下载：临时文件 → SHA1/大小/真实类型校验 → 原子替换；
  - 单一 ResultWriter 负责 index.csv 与 body_progress.csv，先落数据后台账；
  - 正文成功但附件可重试失败时，JSON 顶层仍为 ok + attach_pending，
    body_index/body_progress 记 partial，下次运行只补附件、不重抓网页；
  - 断点续跑以缓存内容完整性为判据（不再依赖 body_progress.csv），台账缺失时自动补记；
  - 本次结果劣于磁盘旧缓存（失败/无正文/附件待补）时保留旧缓存，不覆盖成功数据；
  - Ctrl+C（优雅收尾或二次强退）后退出码 130，便于 run_all.py 中止后续步骤。

用法：
  python techfin_fetch_async.py --limit 30
  python techfin_fetch_async.py --kinds official
  python techfin_fetch_async.py --retry-attachments-only
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import io
import json
import os
import signal
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd

# ---- 引导：仓库根（common/crawler_common.py / common/async_client.py）、主题配置目录、fetch 目录 ----
_REPO_ROOT = _TOPIC_DIR = None
for _p in Path(__file__).resolve().parents:
    if _REPO_ROOT is None and (_p / "common" / "crawler_common.py").exists():
        _REPO_ROOT = _p
    if _TOPIC_DIR is None and (_p / "config" / "topic_config.py").exists():
        _TOPIC_DIR = _p
    if _REPO_ROOT and _TOPIC_DIR:
        break
if not (_REPO_ROOT and _TOPIC_DIR):
    raise RuntimeError("找不到 common/crawler_common.py（仓库根）或 config/topic_config.py（主题目录）")

sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_TOPIC_DIR / "config"))
sys.path.insert(0, str(_TOPIC_DIR / "fetch"))

# noinspection PyUnresolvedReferences
import topic_config as cfg  # noqa: E402
# noinspection PyUnresolvedReferences
from paths import finish_run_manifest, new_pipeline_run, pipeline_root  # noqa: E402
from common.crawler_common import append_progress, blocking_reason_text, run_logging  # noqa: E402
import techfin_fetch_body as sync_body  # noqa: E402
from common.async_client import AsyncHttpClient, AsyncHttpConfig  # noqa: E402


def _cfg(name, default):
    return getattr(cfg, name, default)


# ==================== 数据结构 ====================

@dataclass
class WorkItem:
    seq: int
    row: object = None                 # pandas.Series；repair 模式为 None
    repair_obj: dict | None = None     # --retry-attachments-only 时直接带 JSON
    json_path: str = ""


@dataclass
class ArticleResult:
    seq: int
    aid: str
    index_status: str                  # ok / partial / no_body / blocked / failed / error
    obj: dict | None = None            # 写入 body_cache 的 JSON；error 时为 None
    index_row: dict | None = None
    attachment_texts: list = field(default_factory=list)  # [(path, text)]
    raw_html: str | None = None
    error: str = ""
    protected: bool = False            # 本次结果劣于旧缓存，已保留旧缓存
    progress_status: str = ""          # 台账状态；空则沿用 index_status


@dataclass
class Context:
    cache_dir: str
    attach_concurrency: int
    save_html: bool
    parse_pool: ThreadPoolExecutor
    max_attach_attempts: int
    attach_min_bytes: int
    body_max_bytes: int
    refresh: bool

    async def run_parse(self, fn, *args):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.parse_pool, fn, *args)


# ==================== 续跑与缓存工具 ====================

def load_latest_status(progress_path):
    """body_progress.csv 中每个 plan_key 的**最后一条**状态。"""
    if not os.path.exists(progress_path):
        return {}
    try:
        df = pd.read_csv(progress_path, dtype=str, encoding="utf-8-sig").fillna("")
    except Exception:
        return {}
    if not {"source", "plan_key", "status"}.issubset(df.columns):
        return {}
    df = df[df["source"] == "body"]
    df = df.drop_duplicates(subset=["plan_key"], keep="last")
    return dict(zip(df["plan_key"], df["status"]))


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _attachment_text_exists(att, cache_dir):
    """附件解析文本是否存在；绝对路径失效时回退到 text_rel。"""
    text_path = att.get("text_path") or ""
    if text_path and os.path.exists(text_path):
        return True
    text_rel = att.get("text_rel") or ""
    if text_rel and os.path.exists(os.path.join(cache_dir, text_rel)):
        return True
    return False


def _obj_quality(obj, cache_dir, check_files=True):
    """缓存质量分级：0 无；1 正文不可用；2 正文可用但附件待补；3 完整。

    check_files=False 用于本次刚抓到的结果——附件文本此刻可能还没落盘，
    不能按磁盘判断。
    """
    if not obj:
        return 0
    if obj.get("status") != sync_body.OK_STATUS:
        return 1
    if not str(obj.get("body_text", "") or "").strip():
        return 1
    if sync_body.attachment_pending(obj):
        return 2
    if check_files:
        for att in obj.get("attachments", []) or []:
            if att.get("status") == "ok" and not _attachment_text_exists(att, cache_dir):
                return 2
    return 3


def is_skippable(aid, cache_dir):
    """缓存内容完整即跳过；不再读 body_progress.csv。

    落盘顺序是「数据 → index → 台账」，进程可能在「JSON 已写、台账未写」
    之间退出；若仍以台账为准会重抓，并可能用失败结果覆盖完整缓存。
    TXT 只是派生文件，缺失时由 process_one_async 本地重建。
    """
    bucket = os.path.join(cache_dir, aid[:2])
    json_path = os.path.join(bucket, f"{aid}.json")
    if not os.path.exists(json_path):
        return False
    if not os.path.exists(os.path.join(bucket, f"{aid}.txt")):
        return False
    return _obj_quality(load_json(json_path), cache_dir) == 3


def load_repair_items(cache_dir):
    """扫描 body_cache，找出正文 ok 但仍有待补附件的文章。"""
    items = []
    base = Path(cache_dir)
    if not base.exists():
        return items
    for bucket in base.iterdir():
        if not bucket.is_dir() or bucket.name == "attach":
            continue
        for jf in bucket.glob("*.json"):
            obj = load_json(jf)
            if (obj and obj.get("status") == sync_body.OK_STATUS
                    and sync_body.attachment_pending(obj)):
                items.append(WorkItem(seq=len(items), repair_obj=obj,
                                      json_path=str(jf)))
    return items


# ==================== 附件记录构造 ====================

def _att_ok(att, dl, txt, method, scanned, att_dir, cache_dir):
    txt_path = os.path.join(att_dir, f"{dl.sha1[:12]}.txt")
    return {
        "url": att.get("url", ""),
        "filename": att.get("filename", ""),
        "ext": att.get("ext", ""),
        "path": dl.path,
        "path_rel": os.path.relpath(dl.path, cache_dir),
        "sha1": dl.sha1,
        "bytes": dl.bytes,
        "status": "ok",
        "kind": dl.kind,
        "text_path": txt_path,
        "text_rel": os.path.relpath(txt_path, cache_dir),
        "text_chars": len(txt),
        "text_method": method,
        "is_scanned": scanned,
        "http_status": dl.http_status,
        "attempts": dl.attempts,
        "retryable": False,
    }


def _att_fail(att, dl, attempts=None):
    return {
        "url": att.get("url", ""),
        "filename": att.get("filename", ""),
        "ext": att.get("ext", ""),
        "path": "",
        "path_rel": "",
        "sha1": "",
        "bytes": 0,
        "status": dl.status,
        "kind": "",
        "text_path": "",
        "text_rel": "",
        "text_chars": 0,
        "text_method": "",
        "is_scanned": False,
        "http_status": dl.http_status,
        "attempts": dl.attempts if attempts is None else attempts,
        "retryable": dl.retryable,
        "error": dl.error,
    }


def _att_exception(att, exc, attempts=1):
    return {
        "url": att.get("url", ""),
        "filename": att.get("filename", ""),
        "ext": att.get("ext", ""),
        "path": "",
        "path_rel": "",
        "sha1": "",
        "bytes": 0,
        "status": "pending",
        "kind": "",
        "text_path": "",
        "text_rel": "",
        "text_chars": 0,
        "text_method": "",
        "is_scanned": False,
        "http_status": 0,
        "attempts": attempts,
        "retryable": True,
        "error": f"{type(exc).__name__}: {exc}",
    }


def _is_permanent(att):
    return sync_body.attachment_class(att) == "failed"


# ==================== 单篇处理 ====================

async def fetch_html_async(url, client, *, dest_dir=None):
    """
    返回 (PageResult | None, reason, blocked)。

    - robots 禁止 / 网络失败：page 为 None；
    - 200 但命中反爬：page 为 None，blocked=True；
    - PDF 直链：page.page_type == "pdf"，不做 anti-bot 判定。
    """
    page = await client.fetch_page(url, dest_dir=dest_dir)
    if not page.ok:
        return None, page.error or f"HTTP {page.status}", page.blocked
    if page.page_type == "pdf":
        return page, None, False
    reason = blocking_reason_text(page.text)
    if reason:
        return None, reason, True
    return page, None, False


def _safe_row_get(row, key, default=""):
    try:
        value = row.get(key, default) if row is not None else default
    except Exception:
        value = default
    return default if value is None else value


def _result_from_obj(item, aid, obj, index_status):
    index_row = sync_body.build_index_row(obj, item.row)
    index_row["status"] = index_status
    return ArticleResult(seq=item.seq, aid=aid, index_status=index_status,
                         obj=obj, index_row=index_row)


def _blocked_or_failed_result(item, aid, url, status, page, error):
    obj = sync_body.assemble_article_obj(
        aid=aid, fetch_url=url,
        final_url=(page.final_url if page is not None else ""),
        http_status=(page.status if page is not None else ""),
        page_type="html", body_text="", body_method="empty",
        attachments=[], row=item.row, status=status)
    result = _result_from_obj(item, aid, obj, status)
    result.error = error or ""
    return result


def _keep_existing_cache(r, cache_dir):
    """本次结果劣于磁盘旧缓存时返回旧对象（应保留），否则 None（正常写入）。

    只看内存里的本次结果（附件文本可能还没落盘），旧缓存才查磁盘。
    """
    new_rank = _obj_quality(r.obj, cache_dir, check_files=False)
    if new_rank == 3:                      # 本次已完整，直接覆盖，免读旧 JSON
        return None
    old = load_json(os.path.join(cache_dir, r.aid[:2], f"{r.aid}.json"))
    if old is None:
        return None
    return old if _obj_quality(old, cache_dir) > new_rank else None


async def process_one_async(item, client, ctx):
    """处理一篇：补抓附件 / 抓网页或 PDF 直链 / 下载并解析附件。"""
    # 0) 补抓模式：已有 ok JSON 且附件待补，不重抓网页
    if item.repair_obj is not None:
        return await repair_attachments_async(
            item.repair_obj, item.json_path, client, ctx, item)

    aid = str(item.row["article_id"])
    url = sync_body.pick_url(item.row)
    bucket = os.path.join(ctx.cache_dir, aid[:2])
    json_path = os.path.join(bucket, f"{aid}.json")
    att_dir = os.path.join(ctx.cache_dir, "attach", aid)
    os.makedirs(bucket, exist_ok=True)

    if not ctx.refresh:
        existing = load_json(json_path)
        if existing:
            if (existing.get("status") == sync_body.OK_STATUS
                    and sync_body.attachment_pending(existing)):
                return await repair_attachments_async(
                    existing, json_path, client, ctx, item)
            if (_obj_quality(existing, ctx.cache_dir) == 3
                    and not os.path.exists(os.path.join(bucket, f"{aid}.txt"))):
                # 正文与附件都完整，仅派生的 <aid>.txt 丢失：本地重建，不重抓网页
                print(f"    [本地修复] 仅缺正文 TXT，由缓存 JSON 重建：{aid}")
                result = _result_from_obj(item, aid, existing, "skipped")
                result.progress_status = sync_body.OK_STATUS
                return result

    # 1) 网页（或 PDF 直链）
    page, reason, blocked = await fetch_html_async(url, client, dest_dir=att_dir)
    if page is None:
        status = "blocked" if (blocked or "robots" in (reason or "")) else "failed"
        print(f"    [失败] {reason} ← {url[:80]}")
        return _blocked_or_failed_result(item, aid, url, status, None, reason)

    # 2) PDF 直链：正文就是 PDF 文本
    if page.page_type == "pdf":
        if not page.pdf_path:
            return _blocked_or_failed_result(
                item, aid, url, "failed", page, page.error or "PDF 落盘失败")
        txt, method, scanned = await ctx.run_parse(
            sync_body.extract_attachment_text, page.pdf_path, ".pdf")
        sha = page.sha1 or os.path.splitext(os.path.basename(page.pdf_path))[0]
        txt_path = os.path.join(att_dir, f"{sha[:12]}.txt")
        att = {
            "url": page.final_url,
            "filename": os.path.basename(urlparse(page.final_url).path) or "inline.pdf",
            "ext": ".pdf",
            "path": page.pdf_path,
            "path_rel": os.path.relpath(page.pdf_path, ctx.cache_dir),
            "sha1": page.sha1,
            "bytes": page.bytes,
            "status": "ok",
            "kind": page.kind,
            "text_path": txt_path,
            "text_rel": os.path.relpath(txt_path, ctx.cache_dir),
            "text_chars": len(txt),
            "text_method": method,
            "is_scanned": scanned,
            "http_status": page.status,
            "attempts": page.attempts,
            "retryable": False,
        }
        status = sync_body.OK_STATUS if txt else "no_body"
        obj = sync_body.assemble_article_obj(
            aid=aid, fetch_url=url, final_url=page.final_url,
            http_status=page.status, page_type="pdf", body_text=txt,
            body_method=method, attachments=[att], row=item.row,
            status=status, attach_pending=False)
        result = _result_from_obj(item, aid, obj, status)
        result.attachment_texts = [(txt_path, txt)]
        return result

    # 3) HTML：抽正文 + 找附件（都是同步 CPU，放线程池）
    body_text, body_method = await ctx.run_parse(
        sync_body.extract_main_text, page.text)
    found = await ctx.run_parse(
        sync_body.find_attachments, page.text, page.final_url)

    # 4) 单篇文章附件并发（上限 2）
    sem = asyncio.Semaphore(ctx.attach_concurrency)

    async def _one(att):
        try:
            async with sem:
                dl = await client.download(
                    att["url"], att_dir,
                    ext=att.get("ext", ""),
                    filename=att.get("filename", ""),
                    min_bytes=ctx.attach_min_bytes,
                    max_bytes=ctx.body_max_bytes,
                    referer=page.final_url,
                )
            if dl.status == "ok":
                txt, method, scanned = await ctx.run_parse(
                    sync_body.extract_attachment_text, dl.path, att.get("ext", ""))
                return (_att_ok(att, dl, txt, method, scanned, att_dir, ctx.cache_dir),
                        (os.path.join(att_dir, f"{dl.sha1[:12]}.txt"), txt))
            return _att_fail(att, dl), None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return _att_exception(att, exc), None

    raw = await asyncio.gather(*(_one(a) for a in found))
    attachments = [r[0] for r in raw]
    attachment_texts = [r[1] for r in raw if r[1] is not None]

    status = sync_body.OK_STATUS if body_text else "no_body"
    pending = any(sync_body.attachment_class(a) == "pending" for a in attachments)
    obj = sync_body.assemble_article_obj(
        aid=aid, fetch_url=url, final_url=page.final_url,
        http_status=page.status, page_type="html", body_text=body_text,
        body_method=body_method, attachments=attachments, row=item.row,
        status=status, attach_pending=pending)
    index_status = "partial" if (status == sync_body.OK_STATUS and pending) else status
    result = _result_from_obj(item, aid, obj, index_status)
    result.attachment_texts = attachment_texts
    if ctx.save_html:
        result.raw_html = page.text
    return result


async def repair_attachments_async(obj, json_path, client, ctx, item):
    """只补失败/待补附件；保留已有 ok 附件与 OCR 字段，不重抓网页。"""
    aid = str(obj.get("article_id", ""))
    att_dir = os.path.join(ctx.cache_dir, "attach", aid)
    sem = asyncio.Semaphore(ctx.attach_concurrency)
    attachments = obj.get("attachments", []) or []
    texts = []

    async def _one(att):
        cls = sync_body.attachment_class(att)
        if cls in ("ok", "failed"):
            return
        attempts = int(att.get("attempts", 0) or 0)
        if attempts >= ctx.max_attach_attempts:
            att.update({"status": "failed", "retryable": False,
                        "error": "重试次数已达上限"})
            return
        try:
            async with sem:
                dl = await client.download(
                    att.get("url", ""), att_dir,
                    ext=att.get("ext", ""),
                    filename=att.get("filename", ""),
                    min_bytes=ctx.attach_min_bytes,
                    max_bytes=ctx.body_max_bytes,
                    referer=obj.get("final_url") or att.get("url", ""),
                )
            att["attempts"] = attempts + dl.attempts
            if dl.status == "ok":
                txt, method, scanned = await ctx.run_parse(
                    sync_body.extract_attachment_text, dl.path, att.get("ext", ""))
                att.update(_att_ok(att, dl, txt, method, scanned,
                                   att_dir, ctx.cache_dir))
                texts.append((os.path.join(att_dir, f"{dl.sha1[:12]}.txt"), txt))
            else:
                att.update(_att_fail(att, dl, attempts=att["attempts"]))
                if att.get("retryable") and att["attempts"] >= ctx.max_attach_attempts:
                    att.update({"status": "failed", "retryable": False,
                                "error": "重试次数已达上限"})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            att["attempts"] = attempts + 1
            att.update({"status": "pending", "retryable": True,
                        "error": f"{type(exc).__name__}: {exc}"})
            if att["attempts"] >= ctx.max_attach_attempts:
                att.update({"status": "failed", "retryable": False,
                            "error": "重试次数已达上限"})

    await asyncio.gather(*(_one(a) for a in attachments))

    counts = sync_body.attach_counts(attachments)
    pending = sync_body.attachment_pending(obj)
    obj["attach_pending"] = pending
    obj["n_attach_pending"] = counts["pending"]
    obj["n_attach_failed"] = counts["failed"]
    obj["attach_retry_time"] = sync_body.now_str()

    index_status = "partial" if (obj.get("status") == sync_body.OK_STATUS and pending) else obj.get("status", "failed")
    index_row = sync_body.build_index_row(obj, None)
    index_row["status"] = index_status
    return ArticleResult(seq=item.seq, aid=aid, index_status=index_status,
                         obj=obj, index_row=index_row, attachment_texts=texts)


# ==================== 单写者：结果落盘 ====================

class ResultWriter:
    """唯一的索引/台账写者，避免多协程并发写同一个 CSV。"""

    STAT_KEYS = ("ok", "partial", "no_body", "blocked", "failed", "error",
                 "skipped", "attach_ok", "scanned", "protected")

    def __init__(self, index_path, progress_path, cache_dir, total,
                 batch_size, flush_seconds, queue_size):
        self.index_path = index_path
        self.progress_path = progress_path
        self.cache_dir = cache_dir
        self.total = total
        self.batch_size = batch_size
        self.flush_seconds = flush_seconds
        self.queue = asyncio.Queue(maxsize=queue_size)
        self._batch = []
        self._index_rows = []
        self._pool = ThreadPoolExecutor(max_workers=1,
                                        thread_name_prefix="result-writer")
        self.task = None
        self.error = None
        self.done_count = 0
        self.stats = {k: 0 for k in self.STAT_KEYS}

    def start(self):
        self.task = asyncio.create_task(self.run(), name="result-writer")

    async def put(self, result):
        if self.error is not None:
            raise self.error
        await self.queue.put(result)

    async def run(self):
        loop = asyncio.get_running_loop()
        last_flush = loop.time()
        try:
            while True:
                timeout = max(0.0, self.flush_seconds - (loop.time() - last_flush))
                try:
                    item = await asyncio.wait_for(self.queue.get(), timeout)
                except asyncio.TimeoutError:
                    await self._flush()
                    last_flush = loop.time()
                    continue
                try:
                    if item is None:
                        break
                    self._batch.append(item)
                    if len(self._batch) >= self.batch_size:
                        await self._flush()
                        last_flush = loop.time()
                finally:
                    self.queue.task_done()
        finally:
            await self._flush()

    async def _flush(self):
        if not self._batch:
            return
        batch, self._batch = self._batch, []
        await asyncio.get_running_loop().run_in_executor(
            self._pool, self._flush_sync, batch)

    def _flush_sync(self, batch):
        batch.sort(key=lambda r: r.seq)
        for r in batch:
            if r.obj is not None:
                # 最后防线：写在任何数据之前判断。否则会留下
                # 「新附件文本已写、JSON 仍旧」的半新半旧状态。
                kept = _keep_existing_cache(r, self.cache_dir)
                if kept is not None:
                    # 保住旧 JSON/TXT/附件；索引记 skipped，台账记缓存真实状态
                    old_rank = _obj_quality(kept, self.cache_dir)
                    r.protected = True
                    r.index_status = "skipped"
                    r.index_row = sync_body.build_index_row(kept, None)
                    r.index_row["status"] = "skipped"
                    r.progress_status = "ok" if old_rank == 3 else "partial"
                    print(f"    [缓存保护] 本次结果劣于旧缓存，保留旧数据："
                          f"{r.aid}{(' | ' + r.error) if r.error else ''}")
                else:
                    # 先数据：附件 txt / 文章 txt / JSON
                    for path, text in r.attachment_texts:
                        sync_body.atomic_write_text(path, text)
                    bucket = os.path.join(self.cache_dir, r.aid[:2])
                    sync_body.atomic_write_text(
                        os.path.join(bucket, f"{r.aid}.txt"),
                        r.obj.get("body_text", ""))
                    sync_body.atomic_write_text(
                        os.path.join(bucket, f"{r.aid}.json"),
                        json.dumps(r.obj, ensure_ascii=False, indent=1))
                    if r.raw_html is not None:
                        self._write_raw_html(r.aid, r.raw_html)
            if r.index_row is not None:
                self._index_rows.append(r.index_row)

        # 再索引（原子重写）
        self._write_index()

        # 后台账（单写者批量追加）；保护结果记缓存真实状态，兼容同步版续跑
        progress_rows = [
            ("body", r.aid, r.progress_status or r.index_status,
             (r.index_row or {}).get("n_attachments", 0), sync_body.now_str())
            for r in batch if r.index_row is not None
        ]
        if progress_rows:
            append_progress(self.progress_path, progress_rows)

        # 统计与控制台按 seq 顺序汇报
        for r in batch:
            if r.protected:
                # 旧缓存的附件数不代表本轮下载，不计入 attach_ok/scanned
                self.stats["protected"] = self.stats.get("protected", 0) + 1
            else:
                self.stats[r.index_status] = self.stats.get(r.index_status, 0) + 1
                if r.index_row:
                    self.stats["attach_ok"] += r.index_row.get("n_attach_ok", 0) or 0
                    self.stats["scanned"] += r.index_row.get("n_attach_scanned", 0) or 0
            self.done_count += 1
            extra = f" | {r.error}" if r.error else ""
            print(f"[{self.done_count}/{self.total}] {r.index_status:8s} "
                  f"正文 {(r.index_row or {}).get('body_chars', 0):>6} 字 | "
                  f"附件 {(r.index_row or {}).get('n_attachments', 0)}"
                  f"（成功 {(r.index_row or {}).get('n_attach_ok', 0)}） | "
                  f"{r.aid}{extra}")

    def _write_index(self):
        df = pd.DataFrame(self._index_rows, columns=sync_body.INDEX_COLS)
        buf = io.StringIO()
        df.to_csv(buf, index=False)
        sync_body.atomic_write_bytes(
            self.index_path, buf.getvalue().encode("utf-8-sig"))

    def _write_raw_html(self, aid, html):
        raw_dir = os.path.join(self.cache_dir, "raw_html")
        os.makedirs(raw_dir, exist_ok=True)
        path = os.path.join(raw_dir, f"{aid}.html.gz")
        try:
            with gzip.open(path, "wt", encoding="utf-8") as f:
                f.write(html)
        except OSError as exc:
            print(f"    [警告] 保存原始 HTML 失败：{exc}")

    async def close(self):
        """发送结束哨兵，等待 writer 处理完队列并最终 flush。"""
        if self.error is None:
            try:
                await asyncio.wait_for(self.queue.put(None), timeout=5.0)
            except Exception:
                pass
        try:
            await self.task
        except asyncio.CancelledError:
            await self.flush_final()
            raise
        except Exception as exc:
            self.error = exc
        await self.flush_final()

    async def flush_final(self):
        """硬中断时把已完成但尚未 flush 的结果尽量落盘。"""
        while True:
            try:
                item = self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            try:
                if item is not None:
                    self._batch.append(item)
            finally:
                self.queue.task_done()
        try:
            await self._flush()
        except Exception as exc:
            print(f"[警告] 最终落盘失败：{exc}")


# ==================== 调度与优雅退出 ====================

class Shutdown:
    """Windows 下用 signal.signal 捕获 Ctrl-C（Proactor 不支持 add_signal_handler）。"""

    def __init__(self, loop, event):
        self.loop = loop
        self.event = event
        self.graceful = False
        self.hard = False
        self.tasks = []
        self._old = None

    def install(self):
        self._old = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, self._handle)

    def _handle(self, signum, frame):
        if not self.graceful:
            self.graceful = True
            print("\n[中断] 收到 Ctrl-C：停止接收新任务，等待在途任务收尾；再按一次强制退出。")
            try:
                self.loop.call_soon_threadsafe(self.event.set)
            except Exception:
                pass
            return
        self.hard = True
        print("\n[中断] 第二次 Ctrl-C：立即取消在途任务。")
        try:
            self.loop.call_soon_threadsafe(self._cancel_tasks)
        except Exception:
            pass
        signal.signal(signal.SIGINT, self._old or signal.SIG_DFL)

    def _cancel_tasks(self):
        for task in self.tasks:
            if not task.done():
                task.cancel()

    def restore(self):
        try:
            signal.signal(signal.SIGINT, self._old or signal.SIG_DFL)
        except Exception:
            pass


async def _worker(queue, client, ctx, writer, article_sem):
    while True:
        if writer.error is not None:
            return
        item = await queue.get()
        try:
            if item is None:
                return
            async with article_sem:
                result = await process_one_async(item, client, ctx)
            await writer.put(result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if writer.error is not None:
                continue
            try:
                await writer.put(_error_result(item, exc))
            except Exception:
                pass
        finally:
            queue.task_done()


def _error_result(item, exc):
    aid = str(_safe_row_get(item.row, "article_id", "")) if item.row is not None \
        else str((item.repair_obj or {}).get("article_id", ""))
    index_row = {col: "" for col in sync_body.INDEX_COLS}
    index_row.update({
        "article_id": aid,
        "status": "error",
        "title": str(_safe_row_get(item.row, "title", "")),
        "fetch_url": sync_body.pick_url(item.row) if item.row is not None else "",
        "fetch_time": sync_body.now_str(),
        "body_chars": 0,
        "n_attachments": 0,
        "n_attach_ok": 0,
        "n_attach_scanned": 0,
        "n_attach_pending": 0,
        "n_attach_failed": 0,
    })
    print(f"    [异常] {type(exc).__name__}: {exc}")
    return ArticleResult(seq=item.seq, aid=aid, index_status="error",
                         obj=None, index_row=index_row,
                         error=f"{type(exc).__name__}: {exc}")


async def _produce(targets, queue, latest, cache_dir, refresh, stop_event,
                   stats, worker_count, backfill_rows):
    try:
        for seq, row in targets.iterrows():
            if stop_event.is_set():
                break
            aid = str(row["article_id"])
            if not refresh and is_skippable(aid, cache_dir):
                stats["skipped"] += 1
                # 缓存完整但台账缺失/落后（如中断在 JSON 与台账之间）：
                # 补记一条 ok，避免切回同步版时被当成未抓。
                if latest.get(aid, "") != sync_body.OK_STATUS:
                    obj = load_json(os.path.join(
                        cache_dir, aid[:2], f"{aid}.json")) or {}
                    backfill_rows.append((
                        "body", aid, sync_body.OK_STATUS,
                        len(obj.get("attachments") or []), sync_body.now_str()))
                continue
            await queue.put(WorkItem(seq=seq, row=row))
    finally:
        for _ in range(worker_count):
            try:
                await queue.put(None)
            except asyncio.CancelledError:
                break


async def _run_async(args, out_root, cache_dir, run_dir, paths):
    http_cfg = AsyncHttpConfig(
        max_connections=args.global_limit,
        max_connections_per_host=args.per_host_limit,
        host_min_interval=args.host_interval,
        host_jitter=args.host_jitter,
        connect_timeout=args.connect_timeout,
        sock_read_timeout=args.read_timeout,
        page_total_timeout=args.page_timeout,
        download_total_timeout=args.download_timeout,
        max_retries=args.max_retries,
        robots_enforce=bool(getattr(cfg, "ROBOTS_ENFORCE", True)),
        max_html_bytes=_cfg("HTTP_HTML_MAX_BYTES", 32 * 1024 * 1024),
        max_binary_bytes=int(getattr(cfg, "BODY_MAX_BYTES", 20 * 1024 * 1024)),
    )

    # 目标
    if args.retry_attachments_only:
        items = load_repair_items(cache_dir)
        total = len(items)
        if not items:
            print("[完成] 没有需要补抓的附件。")
            return _empty_stats(), False, 0
        targets = None
    else:
        targets = sync_body.load_targets(
            out_root, kinds=args.kinds, limit=args.limit, offset=args.offset)
        if getattr(args, "from_curated", False):
            queue_ids = sync_body.load_curated_queue(out_root)
            before = len(targets)
            targets = targets[targets["article_id"].isin(queue_ids)].reset_index(drop=True)
            print(f"[队列] --from-curated：{before} 条 → {len(targets)} 条")
        total = len(targets)
        items = None
        if targets.empty:
            print("[中止] 没有可抓的语料（请先运行 TechFin-bug.py / techfin_authoritative.py）。")
            return _empty_stats(), False, 0

    progress_path = os.path.join(cache_dir, cfg.BODY_PROGRESS)
    latest = load_latest_status(progress_path)
    backfill_rows = []          # 缓存完整但台账缺失的记录，待 writer 关闭后补写

    writer = ResultWriter(
        index_path=paths["index"], progress_path=progress_path,
        cache_dir=cache_dir, total=total,
        batch_size=args.batch_size, flush_seconds=args.flush_interval,
        queue_size=_cfg("FETCH_RESULT_QUEUE_SIZE", 16),
    )

    ctx = Context(
        cache_dir=cache_dir,
        attach_concurrency=args.attach_concurrency,
        save_html=args.save_html,
        parse_pool=ThreadPoolExecutor(
            max_workers=args.parse_threads, thread_name_prefix="parse"),
        max_attach_attempts=_cfg("FETCH_MAX_ATTACH_ATTEMPTS", 3),
        attach_min_bytes=int(getattr(cfg, "ATTACH_MIN_BYTES", 1024)),
        body_max_bytes=int(getattr(cfg, "BODY_MAX_BYTES", 20 * 1024 * 1024)),
        refresh=args.refresh,
    )

    queue = asyncio.Queue(maxsize=max(args.concurrency * 2, 1))
    article_sem = asyncio.Semaphore(args.concurrency)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    shutdown = Shutdown(loop, stop_event)
    shutdown.install()

    writer.start()
    workers = []

    def _watch_writer(task):
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            writer.error = exc
            stop_event.set()
            for t in shutdown.tasks:
                if not t.done():
                    t.cancel()

    writer.task.add_done_callback(_watch_writer)

    try:
        async with AsyncHttpClient(http_cfg) as client:
            workers = [
                asyncio.create_task(
                    _worker(queue, client, ctx, writer, article_sem),
                    name=f"worker-{i}")
                for i in range(args.concurrency)
            ]
            shutdown.tasks = list(workers)

            if items is not None:
                async def _produce_items():
                    try:
                        for it in items:
                            if stop_event.is_set():
                                break
                            await queue.put(it)
                    finally:
                        for _ in range(args.concurrency):
                            try:
                                await queue.put(None)
                            except asyncio.CancelledError:
                                break

                producer = asyncio.create_task(_produce_items(), name="producer")
            else:
                producer = asyncio.create_task(
                    _produce(targets, queue, latest, cache_dir, args.refresh,
                             stop_event, writer.stats, args.concurrency,
                             backfill_rows),
                    name="producer")
            shutdown.tasks.append(producer)
            if writer.error is not None:
                # writer 在 worker/producer 注册前就已失败：立即取消，避免队列卡死。
                for task in shutdown.tasks:
                    if not task.done():
                        task.cancel()

            await producer
            if stop_event.is_set() or shutdown.graceful or shutdown.hard:
                # 收到 Ctrl+C：给在途任务一个收尾宽限，超时后取消。
                _done, pending = await asyncio.wait(
                    workers, timeout=args.shutdown_grace)
                if pending:
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
            else:
                # 正常完成：必须等所有 worker 处理完，不能被宽限误伤。
                await asyncio.gather(*workers, return_exceptions=True)
    except asyncio.CancelledError:
        pass
    finally:
        shutdown.restore()
        for task in shutdown.tasks:
            if task is not writer.task and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in shutdown.tasks if t is not writer.task),
            return_exceptions=True)
        await writer.close()
        # writer 已停止，此后追加台账不会与并发写入交叉
        if backfill_rows:
            try:
                append_progress(progress_path, backfill_rows)
                print(f"[台账] 补记 {len(backfill_rows)} 条缓存完整但台账缺失的记录")
            except Exception as exc:
                print(f"[警告] 台账补记失败：{exc}")
        ctx.parse_pool.shutdown(wait=True, cancel_futures=True)

    interrupted = shutdown.graceful or shutdown.hard
    if writer.error is not None:
        raise writer.error
    return dict(writer.stats), interrupted, total


def _empty_stats():
    return {k: 0 for k in ResultWriter.STAT_KEYS}


# ==================== CLI / main ====================

def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description=f"{cfg.TOPIC_LABEL} · 二级抓取异步版（正文 + 文字型附件）")
    ap.add_argument("--output-dir", help="数据根目录（覆盖 topic_config.DATA_ROOT）")
    ap.add_argument("--kinds", nargs="*", default=["search", "official"],
                    help="抓哪些语料：search / official（默认两者）")
    ap.add_argument("--limit", type=int, default=None, help="本轮最多抓前 N 条")
    ap.add_argument("--offset", type=int, default=0, help="跳过前 N 条（分批切片）")
    ap.add_argument("--refresh", action="store_true",
                    help="忽略缓存与续跑台账，全量重抓；若本次结果劣于旧缓存则保留旧缓存并记 skipped")
    ap.add_argument("--from-curated", action="store_true",
                    help="只抓 techfin_curate.py 挑出的待抓队列")
    ap.add_argument("--save-html", action="store_true",
                    help="额外保存原始 HTML（body_cache/raw_html/<aid>.html.gz）")
    ap.add_argument("--retry-attachments-only", action="store_true",
                    help="只扫描缓存并补抓失败/待补附件，不抓正文")

    ap.add_argument("--concurrency", type=int,
                    default=_cfg("FETCH_CONCURRENCY", 8),
                    help="同时处理的文章数")
    ap.add_argument("--global-limit", type=int,
                    default=_cfg("HTTP_MAX_CONNECTIONS", 16),
                    help="全局 HTTP 连接上限")
    ap.add_argument("--per-host-limit", type=int,
                    default=_cfg("HTTP_MAX_CONNECTIONS_PER_HOST", 2),
                    help="单域名连接上限")
    ap.add_argument("--host-interval", type=float,
                    default=float(getattr(cfg, "HOST_MIN_INTERVAL", 3.0)),
                    help="同域名请求间隔（秒）")
    ap.add_argument("--host-jitter", type=float,
                    default=_cfg("HTTP_HOST_JITTER", 0.3),
                    help="同域名限速抖动上限（秒）")
    ap.add_argument("--attach-concurrency", type=int,
                    default=_cfg("FETCH_ATTACHMENT_CONCURRENCY", 2),
                    help="单篇文章附件并发数")
    ap.add_argument("--parse-threads", type=int,
                    default=_cfg("FETCH_PARSE_THREADS", 2),
                    help="同步解析线程数")
    ap.add_argument("--max-retries", type=int,
                    default=_cfg("HTTP_MAX_RETRIES", 3),
                    help="首次之外的最大重试次数")
    ap.add_argument("--connect-timeout", type=float,
                    default=_cfg("HTTP_CONNECT_TIMEOUT", 10.0))
    ap.add_argument("--read-timeout", type=float,
                    default=_cfg("HTTP_READ_TIMEOUT", 30.0))
    ap.add_argument("--page-timeout", type=float,
                    default=_cfg("HTTP_PAGE_TIMEOUT", 60.0))
    ap.add_argument("--download-timeout", type=float,
                    default=_cfg("HTTP_DOWNLOAD_TIMEOUT", 300.0))
    ap.add_argument("--batch-size", type=int,
                    default=_cfg("FETCH_RESULT_BATCH_SIZE", 20))
    ap.add_argument("--flush-interval", type=float,
                    default=_cfg("FETCH_RESULT_FLUSH_SECONDS", 0.5))
    ap.add_argument("--shutdown-grace", type=float,
                    default=_cfg("FETCH_SHUTDOWN_GRACE_SECONDS", 30.0))
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    topic_dir = _TOPIC_DIR
    out_root = pipeline_root(topic_dir, args.output_dir)
    cache_dir = str(out_root / cfg.BODY_CACHE_DIR)

    run_dir = new_pipeline_run("fetch", override=args.output_dir, topic_dir=topic_dir)
    paths = sync_body.artifact_paths(run_dir)
    status = "failed"
    stats = {}
    try:
        with run_logging(paths["log"]):
            print(f"数据根目录：{out_root}")
            print(f"异步模式：文章并发 {args.concurrency} | 全局连接 {args.global_limit}"
                  f" | 单域 {args.per_host_limit} | 附件并发 {args.attach_concurrency}"
                  f" | 解析线程 {args.parse_threads}")
            stats, interrupted, total = asyncio.run(
                _run_async(args, out_root, cache_dir, run_dir, paths))
            status = "interrupted" if interrupted else "ok"
        sync_body._print_summary(stats, total, status == "interrupted")
        if stats.get("partial"):
            print(f"  附件待补 {stats['partial']} 条（下次运行只补附件，不重抓正文）")
        if stats.get("protected"):
            print(f"  [缓存保护] {stats['protected']} 条本次结果劣于旧缓存，已保留旧缓存。")
    except KeyboardInterrupt:
        status = "interrupted"
        print("\n[中断] 已退出；已完成的结果已落盘，重跑会补缺口。")
    finally:
        finish_run_manifest(run_dir, status=status, counts=stats)
        print(f"[归档] 本轮产物目录：{run_dir}")

    # Ctrl+C：Shutdown 优雅收尾（interrupted=True）或信号冒泡成
    # KeyboardInterrupt，都返回 130，使 run_all.py 的 rc != 0 判断生效。
    if status == "interrupted":
        return 130
    return 0 if status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
