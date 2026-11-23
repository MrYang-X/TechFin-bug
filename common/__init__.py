"""仓库共享的通用爬虫模块。

子模块：
  - crawler_common：通用工具（目录/日志/日期/清洗/导出/HTTP 头/反爬识别等）
  - async_client：异步 HTTP 客户端（aiohttp）

本文件刻意不 import 任何子模块，避免只用 crawler_common 的脚本被迫加载 aiohttp。
"""
