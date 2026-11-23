"""
异步 HTTP 客户端（与主题无关）

职责：为抓取脚本提供可复用的 aiohttp.ClientSession、连接池、域名限速、
robots.txt 缓存、统一超时/重试，以及流式下载（临时文件 + SHA1 + 原子替换）。

本模块**不允许 import 任何主题配置**（与 common/crawler_common.py 的定位一致）。
并发数、超时、重试等由调用方通过 AsyncHttpConfig 传入；未传时使用本文件的默认值。
"""

from __future__ import annotations

import asyncio
import email.utils
import hashlib
import os
import random
import ssl
import tempfile
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Mapping
from urllib import robotparser
from urllib.parse import urlparse

import aiohttp

from .crawler_common import decode_html, get_random_headers

try:  # charset-normalizer 随 requests 安装；缺失时降级为不自动猜测
    from charset_normalizer import from_bytes as _charset_from_bytes
except Exception:  # pragma: no cover - 环境缺依赖时的兜底
    _charset_from_bytes = None


class TooLargeError(Exception):
    """响应体超过调用方允许的大小上限（不可重试）。"""


# 可重试的网络异常；SSL 证书错误与 4xx 不在此列。
RETRYABLE_EXCEPTIONS = (
    aiohttp.ClientConnectionError,   # 含 Connector / OS / Disconnected / ServerTimeout
    aiohttp.ClientPayloadError,      # 流式读取中途断开
    aiohttp.ServerTimeoutError,
    asyncio.TimeoutError,
)

# 可用 Retry-After 延迟重试的 5xx（429 单独处理）
RETRYABLE_5XX = (500, 502, 503, 504)


@dataclass(frozen=True)
class AsyncHttpConfig:
    """异步 HTTP 行为参数。默认值即本项目的初始参数，可按主题覆盖。"""

    # 并发
    max_connections: int = 16
    max_connections_per_host: int = 2
    host_min_interval: float = 3.0
    host_jitter: float = 0.3

    # 超时（秒）
    connect_timeout: float = 10.0
    sock_read_timeout: float = 30.0
    page_total_timeout: float = 60.0
    download_total_timeout: float = 300.0

    # 重试：首次 + 最多 max_retries 次重试
    max_retries: int = 3
    backoff_base: float = 1.0
    backoff_max: float = 30.0
    retry_after_max: float = 60.0

    # robots
    robots_enforce: bool = True
    robots_timeout: float = 10.0
    robots_max_bytes: int = 512 * 1024

    # 传输
    chunk_size: int = 65536
    max_html_bytes: int = 32 * 1024 * 1024
    max_binary_bytes: int = 20 * 1024 * 1024
    max_redirects: int = 10
    dns_cache_ttl: int = 300
    headers_factory: Callable[..., dict] = get_random_headers


@dataclass
class PageResult:
    """单个网页（或 PDF 直链）的抓取结果。"""

    url: str
    final_url: str = ""
    status: int = 0
    headers: dict = field(default_factory=dict)
    content: bytes = b""
    text: str = ""
    encoding: str = ""
    page_type: str = "html"          # html / pdf
    pdf_path: str = ""
    sha1: str = ""
    bytes: int = 0
    kind: str = ""
    error: str = ""
    blocked: bool = False            # robots 禁止
    retryable: bool = False
    attempts: int = 0

    @property
    def ok(self) -> bool:
        return self.status == 200 and not self.error


@dataclass
class DownloadResult:
    """单个附件的下载/校验结果。"""

    url: str
    final_url: str = ""
    status: str = "pending"          # ok / pending / failed / robots
    http_status: int = 0
    path: str = ""
    sha1: str = ""
    bytes: int = 0
    kind: str = ""
    real_ext: str = ""
    error: str = ""
    retryable: bool = True
    attempts: int = 0

    @property
    def ok(self) -> bool:
        return self.status == "ok"


# ==================== 纯函数工具 ====================

def _host(url: str) -> str:
    try:
        return urlparse(url).netloc.lower()
    except Exception:
        return ""


def _origin(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def parse_retry_after(value: str | None) -> float | None:
    """解析 Retry-After，支持秒数与 HTTP-date；无法解析返回 None。"""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return None


def backoff_delay(attempt: int, base: float, cap: float) -> float:
    """指数退避：base * 2^attempt，封顶 cap，并加少量抖动。"""
    return min(cap, base * (2 ** attempt)) + random.uniform(0.0, 0.3 * base)


def sniff_bytes(head8: bytes) -> str:
    """按 magic bytes 判断真实文件类型（与 techfin_fetch_body._sniff 一致）。"""
    if head8.startswith(b"%PDF"):
        return "pdf"
    if head8.startswith(b"PK\x03\x04"):
        return "zip"                  # docx/xlsx/pptx 都是 zip 容器
    if head8.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "ole2"                 # 老式 .doc / .xls
    return "unknown"


def _replace_with_retry(src: str, dst: str, attempts: int = 5) -> None:
    """os.replace 的 Windows 兜底：目标被占用时短暂重试。"""
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.05 * (i + 1))


# ==================== 异步客户端 ====================

class AsyncHttpClient:
    """
    复用一个 aiohttp.ClientSession 的异步 HTTP 客户端。

    典型用法：
        async with AsyncHttpClient(config) as client:
            page = await client.fetch_page(url)
            dl = await client.download(att_url, dest_dir)
    """

    def __init__(self, config: AsyncHttpConfig | None = None):
        self.cfg = config or AsyncHttpConfig()
        self._session: aiohttp.ClientSession | None = None
        self._connector: aiohttp.TCPConnector | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # 每 host 一把锁 + 下一次允许发起请求的时间
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._host_next_at: dict[str, float] = {}
        # 每 origin 一个 robots 任务，保证同一站点只取一次 robots.txt
        self._robots_jobs: dict[str, asyncio.Task] = {}

    # ---------- 生命周期 ----------

    async def __aenter__(self) -> "AsyncHttpClient":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def start(self) -> None:
        if self._session is not None:
            return
        self._loop = asyncio.get_running_loop()
        self._connector = aiohttp.TCPConnector(
            limit=self.cfg.max_connections,
            limit_per_host=self.cfg.max_connections_per_host,
            ttl_dns_cache=self.cfg.dns_cache_ttl,
            enable_cleanup_closed=True,
        )
        # total=None：不把连接池排队时间算进超时；总超时在限速之后单独包住。
        timeout = aiohttp.ClientTimeout(
            total=None,
            connect=self.cfg.connect_timeout,
            sock_connect=self.cfg.connect_timeout,
            sock_read=self.cfg.sock_read_timeout,
        )
        self._session = aiohttp.ClientSession(
            connector=self._connector,
            timeout=timeout,
            auto_decompress=True,
        )

    async def close(self) -> None:
        for job in list(self._robots_jobs.values()):
            if not job.done():
                job.cancel()
        self._robots_jobs.clear()
        if self._session is not None:
            await self._session.close()
            self._session = None
        if self._connector is not None:
            await self._connector.close()
            self._connector = None

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None:
            raise RuntimeError("AsyncHttpClient 尚未 start()")
        return self._session

    # ---------- 域名限速 ----------

    def _jitter(self, host: str) -> float:
        # 不用内置 hash()：它受 PYTHONHASHSEED 影响，跨进程不稳定。
        return self.cfg.host_jitter * (zlib.crc32(host.encode("utf-8")) % 3)

    async def _throttle(self, host: str) -> None:
        """
        锁内只计算并预留下一次发起时间，锁外 sleep。

        这样两个同 host 请求拿到的是两个错开的发起时刻，而不是在锁释放后一起冲。
        """
        lock = self._host_locks.get(host)
        if lock is None:
            lock = self._host_locks[host] = asyncio.Lock()

        async with lock:
            now = self._loop.time()
            start_at = max(now, self._host_next_at.get(host, 0.0))
            gap = self.cfg.host_min_interval + self._jitter(host)
            self._host_next_at[host] = start_at + gap
            wait = start_at - now

        if wait > 0:
            await asyncio.sleep(wait)

    # ---------- robots ----------

    async def _ensure_robots(self, origin: str) -> robotparser.RobotFileParser:
        job = self._robots_jobs.get(origin)
        if job is None:
            job = asyncio.ensure_future(self._load_robots(origin))
            self._robots_jobs[origin] = job
        # shield：某个文章任务被取消时，不连带取消其他文章共用的 robots 任务。
        return await asyncio.shield(job)

    async def _load_robots(self, origin: str) -> robotparser.RobotFileParser:
        rp = robotparser.RobotFileParser()
        host = _host(origin)
        await self._throttle(host)
        try:
            async with asyncio.timeout(self.cfg.robots_timeout):
                async with self.session.get(
                    origin + "/robots.txt",
                    headers=self.cfg.headers_factory(referer=origin + "/"),
                    allow_redirects=True,
                    max_redirects=self.cfg.max_redirects,
                    timeout=aiohttp.ClientTimeout(
                        total=self.cfg.robots_timeout,
                        connect=self.cfg.connect_timeout,
                        sock_read=self.cfg.robots_timeout,
                    ),
                ) as resp:
                    if resp.status == 200:
                        raw = await resp.content.read(self.cfg.robots_max_bytes)
                        rp.parse(raw.decode("utf-8", "ignore").splitlines())
                    else:
                        rp.parse([])      # 与同步逻辑一致：取不到视为允许
        except asyncio.CancelledError:
            raise
        except Exception:
            rp.parse([])                  # 网络异常/超时 → 允许
        return rp

    async def robots_allowed(self, url: str) -> bool:
        if not self.cfg.robots_enforce:
            return True
        try:
            rp = await self._ensure_robots(_origin(url))
            return rp.can_fetch("*", url)
        except asyncio.CancelledError:
            raise
        except Exception:
            return True

    # ---------- 内部工具 ----------

    async def _apparent_encoding(self, body: bytes) -> str | None:
        if not body or _charset_from_bytes is None:
            return None

        def _guess() -> str | None:
            try:
                best = _charset_from_bytes(body).best()
                return best.encoding if best else None
            except Exception:
                return None

        # 放到线程里，避免大页面把事件循环卡住。
        return await asyncio.to_thread(_guess)

    async def _read_limited(self, resp: aiohttp.ClientResponse,
                            max_bytes: int) -> bytes:
        chunks: list[bytes] = []
        total = 0
        async for chunk in resp.content.iter_chunked(self.cfg.chunk_size):
            total += len(chunk)
            if total > max_bytes:
                raise TooLargeError(f"响应超限(>{max_bytes} bytes)")
            chunks.append(chunk)
        return b"".join(chunks)

    async def _save_response_to_file(
        self,
        resp: aiohttp.ClientResponse,
        dest_dir: str,
        *,
        url: str,
        ext: str = "",
        force_ext: str = "",
        min_bytes: int = 0,
        max_bytes: int | None = None,
        http_status: int = 0,
    ) -> DownloadResult:
        """把已打开的响应流式写入临时文件，校验后原子替换为最终文件。"""
        max_bytes = self.cfg.max_binary_bytes if max_bytes is None else max_bytes

        # Content-Length 只用于提前拒绝明显超限；最终以实际累计字节为准。
        content_length = resp.headers.get("Content-Length")
        if content_length and content_length.isdigit() and int(content_length) > max_bytes:
            return DownloadResult(
                url=url, final_url=str(resp.url), status="failed",
                http_status=http_status or resp.status,
                error="超限(Content-Length)", retryable=False, attempts=1,
            )

        os.makedirs(dest_dir, exist_ok=True)
        tmp_path = ""
        try:
            with tempfile.NamedTemporaryFile(
                dir=dest_dir, prefix=".att-", suffix=".part", delete=False
            ) as f:
                tmp_path = f.name
                sha1 = hashlib.sha1()
                total = 0
                head = b""
                async for chunk in resp.content.iter_chunked(self.cfg.chunk_size):
                    total += len(chunk)
                    if total > max_bytes:
                        raise TooLargeError("超限")
                    if len(head) < 8:
                        head += chunk[: 8 - len(head)]
                    sha1.update(chunk)
                    f.write(chunk)

            if total < min_bytes:
                return DownloadResult(
                    url=url, final_url=str(resp.url), status="failed",
                    http_status=http_status or resp.status,
                    error="过小(疑错误页)", retryable=False, attempts=1,
                )

            digest = sha1.hexdigest()
            kind = sniff_bytes(head)
            real_ext = force_ext or {
                "pdf": ".pdf",
                "zip": ext if ext in (".docx", ".xlsx") else ".zip",
                "ole2": ext,
            }.get(kind, ext)
            final_path = os.path.join(dest_dir, f"{digest[:12]}{real_ext}")

            if os.path.exists(final_path):
                os.unlink(tmp_path)          # 内容寻址：同 SHA1 直接复用
                tmp_path = ""
            else:
                # os.replace 放在线程里，避免 Windows 上偶发 PermissionError 阻塞事件循环。
                await asyncio.to_thread(_replace_with_retry, tmp_path, final_path)
                tmp_path = ""

            return DownloadResult(
                url=url, final_url=str(resp.url), status="ok",
                http_status=http_status or resp.status,
                path=final_path, sha1=digest, bytes=total,
                kind=kind, real_ext=real_ext, retryable=False, attempts=1,
            )
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _retry_delay(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return min(max(0.0, retry_after), self.cfg.retry_after_max)
        return backoff_delay(attempt, self.cfg.backoff_base, self.cfg.backoff_max)

    # ---------- 抓网页 / PDF 直链 ----------

    async def fetch_page(
        self,
        url: str,
        *,
        referer: str | None = None,
        dest_dir: str | None = None,
        max_html_bytes: int | None = None,
        max_binary_bytes: int | None = None,
        force_ext: str = "",
    ) -> PageResult:
        """
        抓取一个网页或 PDF 直链。

        - HTML：返回解码后的 text 与原始 content；
        - PDF 直链：dest_dir 非空时流式落盘（返回 pdf_path/sha1/bytes），
          否则把响应体读入 content。
        """
        res = PageResult(url=url)
        if not url:
            res.error = "空链接"
            res.retryable = False
            return res
        if not await self.robots_allowed(url):
            res.blocked = True
            res.error = "robots 禁止"
            res.retryable = False
            return res

        host = _host(url)
        max_html = self.cfg.max_html_bytes if max_html_bytes is None else max_html_bytes
        max_bin = self.cfg.max_binary_bytes if max_binary_bytes is None else max_binary_bytes
        last_error = ""

        for attempt in range(self.cfg.max_retries + 1):
            res.attempts = attempt + 1
            await self._throttle(host)
            try:
                async with asyncio.timeout(self.cfg.page_total_timeout):
                    async with self.session.get(
                        url,
                        headers=self.cfg.headers_factory(referer=referer or url),
                        allow_redirects=True,
                        max_redirects=self.cfg.max_redirects,
                    ) as resp:
                        final_url = str(resp.url)
                        ctype = (resp.headers.get("Content-Type", "") or "").lower()
                        is_pdf = (
                            "application/pdf" in ctype
                            or urlparse(final_url).path.lower().endswith(".pdf")
                        )

                        if resp.status != 200:
                            if resp.status == 429 or resp.status in RETRYABLE_5XX:
                                retry_after = parse_retry_after(
                                    resp.headers.get("Retry-After"))
                                # Retry-After 过长：本轮不再等，留给下次运行。
                                if (resp.status == 429 and retry_after is not None
                                        and retry_after > self.cfg.retry_after_max):
                                    res.status = resp.status
                                    res.final_url = final_url
                                    res.error = f"HTTP 429 (Retry-After {retry_after:.0f}s)"
                                    res.retryable = True
                                    return res
                                if attempt < self.cfg.max_retries:
                                    delay = self._retry_delay(attempt, retry_after)
                                    print(f"    [重试] {url[:80]} HTTP {resp.status} "
                                          f"attempt={attempt + 1} wait={delay:.1f}s")
                                    await asyncio.sleep(delay)
                                    continue
                                res.status = resp.status
                                res.final_url = final_url
                                res.error = f"HTTP {resp.status}"
                                res.retryable = True
                                return res
                            # 404/403 等其他 4xx/5xx：不重试
                            res.status = resp.status
                            res.final_url = final_url
                            res.error = f"HTTP {resp.status}"
                            res.retryable = False
                            return res

                        if is_pdf:
                            res.page_type = "pdf"
                            res.status = 200
                            res.final_url = final_url
                            if dest_dir:
                                dl = await self._save_response_to_file(
                                    resp, dest_dir, url=url,
                                    force_ext=force_ext or ".pdf",
                                    min_bytes=0, max_bytes=max_bin,
                                    http_status=resp.status,
                                )
                                res.pdf_path = dl.path
                                res.sha1 = dl.sha1
                                res.bytes = dl.bytes
                                res.kind = dl.kind
                                res.error = dl.error
                                res.retryable = dl.retryable
                            else:
                                res.content = await self._read_limited(resp, max_bin)
                                res.bytes = len(res.content)
                            return res

                        body = await self._read_limited(resp, max_html)
                        res.content = body
                        res.headers = dict(resp.headers)
                        res.status = 200
                        res.final_url = final_url
                        apparent = await self._apparent_encoding(body)
                        res.text, res.encoding = decode_html(
                            body, resp.headers, apparent)
                        return res

            except asyncio.CancelledError:
                raise
            except TooLargeError as exc:
                res.error = str(exc)
                res.retryable = False
                return res
            except (ssl.SSLError, aiohttp.ClientConnectorCertificateError) as exc:
                res.error = f"SSL:{type(exc).__name__}"
                res.retryable = False
                return res
            except RETRYABLE_EXCEPTIONS as exc:
                last_error = f"请求异常：{type(exc).__name__}"
                if attempt < self.cfg.max_retries:
                    delay = backoff_delay(
                        attempt, self.cfg.backoff_base, self.cfg.backoff_max)
                    print(f"    [重试] {url[:80]} {type(exc).__name__} "
                          f"attempt={attempt + 1} wait={delay:.1f}s")
                    await asyncio.sleep(delay)
                    continue
                res.error = last_error
                res.retryable = True
                return res
            except Exception as exc:
                res.error = f"{type(exc).__name__}: {exc}"
                res.retryable = False
                return res

        res.error = last_error or "未知错误"
        res.retryable = True
        return res

    # ---------- 下载附件 ----------

    async def download(
        self,
        url: str,
        dest_dir: str,
        *,
        ext: str = "",
        filename: str = "",
        min_bytes: int = 1024,
        max_bytes: int | None = None,
        referer: str | None = None,
        force_ext: str = "",
    ) -> DownloadResult:
        """
        流式下载一个附件到 dest_dir。

        临时文件 → 分块读取并同步计算 SHA1/大小 → 校验大小/真实类型 →
        os.replace 为 <sha1[:12]><real_ext>。保留 SHA1 内容寻址去重。
        """
        rec = DownloadResult(url=url, status="pending")
        if not await self.robots_allowed(url):
            rec.status = "robots"
            rec.error = "robots 禁止"
            rec.retryable = False
            return rec

        host = _host(url)
        max_bytes = self.cfg.max_binary_bytes if max_bytes is None else max_bytes
        last_error = ""

        for attempt in range(self.cfg.max_retries + 1):
            rec.attempts = attempt + 1
            await self._throttle(host)
            try:
                async with asyncio.timeout(self.cfg.download_total_timeout):
                    async with self.session.get(
                        url,
                        headers=self.cfg.headers_factory(referer=referer or url),
                        allow_redirects=True,
                        max_redirects=self.cfg.max_redirects,
                    ) as resp:
                        if resp.status != 200:
                            if resp.status == 429 or resp.status in RETRYABLE_5XX:
                                retry_after = parse_retry_after(
                                    resp.headers.get("Retry-After"))
                                if (resp.status == 429 and retry_after is not None
                                        and retry_after > self.cfg.retry_after_max):
                                    rec.status = "pending"
                                    rec.http_status = resp.status
                                    rec.error = f"HTTP 429 (Retry-After {retry_after:.0f}s)"
                                    rec.retryable = True
                                    return rec
                                if attempt < self.cfg.max_retries:
                                    delay = self._retry_delay(attempt, retry_after)
                                    print(f"    [重试] {url[:80]} HTTP {resp.status} "
                                          f"attempt={attempt + 1} wait={delay:.1f}s")
                                    await asyncio.sleep(delay)
                                    continue
                                rec.status = "pending"
                                rec.http_status = resp.status
                                rec.error = f"HTTP {resp.status}"
                                rec.retryable = True
                                return rec
                            rec.status = "failed"
                            rec.http_status = resp.status
                            rec.error = f"HTTP {resp.status}"
                            rec.retryable = False
                            return rec

                        out = await self._save_response_to_file(
                            resp, dest_dir, url=url, ext=ext,
                            force_ext=force_ext, min_bytes=min_bytes,
                            max_bytes=max_bytes, http_status=resp.status,
                        )
                        out.attempts = attempt + 1
                        return out

            except asyncio.CancelledError:
                raise
            except TooLargeError:
                rec.status = "failed"
                rec.error = "超限"
                rec.retryable = False
                return rec
            except (ssl.SSLError, aiohttp.ClientConnectorCertificateError) as exc:
                rec.status = "failed"
                rec.error = f"SSL:{type(exc).__name__}"
                rec.retryable = False
                return rec
            except RETRYABLE_EXCEPTIONS as exc:
                last_error = f"下载异常:{type(exc).__name__}"
                if attempt < self.cfg.max_retries:
                    delay = backoff_delay(
                        attempt, self.cfg.backoff_base, self.cfg.backoff_max)
                    print(f"    [重试] {url[:80]} {type(exc).__name__} "
                          f"attempt={attempt + 1} wait={delay:.1f}s")
                    await asyncio.sleep(delay)
                    continue
                rec.status = "pending"
                rec.error = last_error
                rec.retryable = True
                return rec
            except Exception as exc:
                rec.status = "failed"
                rec.error = f"{type(exc).__name__}: {exc}"
                rec.retryable = False
                return rec

        rec.status = "pending"
        rec.error = last_error or "未知错误"
        rec.retryable = True
        return rec
