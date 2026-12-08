"""
同步 / 异步抓取 A/B 对照

按 article_id 对齐两个 body_cache，比较：
  - JSON 顶层状态
  - 正文 SHA-256（原文与去空白归一化后）
  - body_chars / body_method
  - 附件按 URL 对齐后的 sha1 / bytes / text_chars / text_method / is_scanned / status

用法：
  python A/A1/tests/compare_fetch_ab.py <sync_root> <async_root> [--report ab_report.md]
"""

import argparse
import hashlib
import json
import re
from collections import Counter
from pathlib import Path


def _sha256(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _norm(text):
    return re.sub(r"\s+", "", text or "")


def load_cache(root):
    out = {}
    base = Path(root) / "body_cache"
    if not base.exists():
        return out
    for bucket in base.iterdir():
        if not bucket.is_dir() or bucket.name == "attach":
            continue
        for jf in bucket.glob("*.json"):
            try:
                obj = json.loads(jf.read_text(encoding="utf-8"))
            except Exception:
                continue
            out[str(obj.get("article_id", ""))] = obj
    return out


def _norm_att_status(att):
    """把同步版的旧字符串状态与异步版的 ok/pending/failed/robots 归一化。"""
    status = str(att.get("status", "") or "")
    if status == "ok":
        return "ok"
    if status in ("pending", "failed", "robots"):
        return "failed" if status == "robots" else status
    if status.startswith("HTTP 429") or status.startswith("HTTP 5"):
        return "pending"
    if status.startswith("HTTP 4") or status == "robots":
        return "failed"
    if "超限" in status or "过小" in status:
        return "failed"
    return "pending"


def att_map(obj):
    out = {}
    for i, att in enumerate(obj.get("attachments", []) or []):
        key = att.get("url") or f"#{i}"
        if key in out:
            key = f"{key}#{i}"
        out[key] = att
    return out


def _status_counts(objs):
    return Counter(str(o.get("status", "")) for o in objs.values())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("sync_root")
    ap.add_argument("async_root")
    ap.add_argument("--report", default=None)
    args = ap.parse_args()

    sync = load_cache(args.sync_root)
    asyn = load_cache(args.async_root)
    common = sorted(set(sync) & set(asyn))
    only_sync = sorted(set(sync) - set(asyn))
    only_async = sorted(set(asyn) - set(sync))

    lines = ["# 同步 / 异步抓取 A/B 对照", "",
             f"- 同步根：`{args.sync_root}`（{len(sync)} 篇）",
             f"- 异步根：`{args.async_root}`（{len(asyn)} 篇）",
             f"- 共同 article_id：{len(common)}", ""]

    if only_sync:
        lines.append(f"- 仅同步：{', '.join(only_sync[:30])}")
    if only_async:
        lines.append(f"- 仅异步：{', '.join(only_async[:30])}")
    lines.append("")

    # 状态分布
    sc, ac = _status_counts({k: sync[k] for k in common}), _status_counts({k: asyn[k] for k in common})
    lines += ["## 状态分布（共同条目）", "", "| 状态 | 同步 | 异步 |", "|---|---|---|"]
    for status in sorted(set(sc) | set(ac)):
        lines.append(f"| {status or '(空)'} | {sc.get(status, 0)} | {ac.get(status, 0)} |")
    status_diff = [k for k in common if sync[k].get("status") != asyn[k].get("status")]
    lines += ["", f"- 状态不一致：{len(status_diff)} 篇"]
    for aid in status_diff[:50]:
        lines.append(f"  - `{aid}`：{sync[aid].get('status')} → {asyn[aid].get('status')}")
    lines.append("")

    # 正文
    body_same = body_norm_same = method_same = chars_same = 0
    body_diff = []
    for aid in common:
        s, a = sync[aid], asyn[aid]
        st, at = s.get("body_text", "") or "", a.get("body_text", "") or ""
        if _sha256(st) == _sha256(at):
            body_same += 1
        elif _sha256(_norm(st)) == _sha256(_norm(at)):
            body_norm_same += 1
        if s.get("body_method") == a.get("body_method"):
            method_same += 1
        if s.get("body_chars") == a.get("body_chars"):
            chars_same += 1
        if _sha256(st) != _sha256(at):
            body_diff.append((aid, s, a))

    n = max(len(common), 1)
    lines += ["## 正文", "",
              f"- body_text 完全一致：{body_same}/{len(common)}（{body_same / n:.1%}）",
              f"- 去掉空白后一致：{body_same + body_norm_same}/{len(common)}"
              f"（{(body_same + body_norm_same) / n:.1%}）",
              f"- body_method 一致：{method_same}/{len(common)}（{method_same / n:.1%}）",
              f"- body_chars 一致：{chars_same}/{len(common)}（{chars_same / n:.1%}）", ""]
    if body_diff:
        lines.append(f"正文差异（最多列 30 条，共 {len(body_diff)} 条）：")
        for aid, s, a in body_diff[:30]:
            lines.append(
                f"- `{aid}`：sync={s.get('status')}/{s.get('body_method')}/{s.get('body_chars')} 字，"
                f"async={a.get('status')}/{a.get('body_method')}/{a.get('body_chars')} 字，"
                f"url={a.get('fetch_url', '')[:100]}")
    lines.append("")

    # 附件
    att_total = att_same_sha = att_same_bytes = att_same_chars = att_same_method = att_same_scanned = 0
    att_status_diff = []
    only_sync_att, only_async_att = [], []
    for aid in common:
        sm, am = att_map(sync[aid]), att_map(asyn[aid])
        for key in sorted(set(sm) | set(am)):
            if key not in sm:
                only_async_att.append((aid, key))
                continue
            if key not in am:
                only_sync_att.append((aid, key))
                continue
            s, a = sm[key], am[key]
            att_total += 1
            att_same_sha += int(s.get("sha1") == a.get("sha1"))
            att_same_bytes += int(s.get("bytes") == a.get("bytes"))
            att_same_chars += int(s.get("text_chars") == a.get("text_chars"))
            att_same_method += int(s.get("text_method") == a.get("text_method"))
            att_same_scanned += int(bool(s.get("is_scanned")) == bool(a.get("is_scanned")))
            if _norm_att_status(s) != _norm_att_status(a):
                att_status_diff.append((aid, key, s, a))

    an = max(att_total, 1)
    lines += ["## 附件（按 URL 对齐）", "",
              f"- 对齐附件数：{att_total}",
              f"- 仅同步：{len(only_sync_att)}；仅异步：{len(only_async_att)}",
              f"- sha1 一致：{att_same_sha}/{att_total}（{att_same_sha / an:.1%}）",
              f"- bytes 一致：{att_same_bytes}/{att_total}（{att_same_bytes / an:.1%}）",
              f"- text_chars 一致：{att_same_chars}/{att_total}（{att_same_chars / an:.1%}）",
              f"- text_method 一致：{att_same_method}/{att_total}（{att_same_method / an:.1%}）",
              f"- is_scanned 一致：{att_same_scanned}/{att_total}（{att_same_scanned / an:.1%}）",
              f"- 下载状态不一致：{len(att_status_diff)}", ""]
    for aid, key, s, a in att_status_diff[:30]:
        lines.append(f"- `{aid}` {key[:100]}：{s.get('status')} → {a.get('status')}"
                     f"（归一化 {_norm_att_status(s)} → {_norm_att_status(a)}，"
                     f"attempts {s.get('attempts', '-')} → {a.get('attempts', '-')}）")
    if only_sync_att:
        lines.append(f"- 仅同步附件示例：{only_sync_att[:10]}")
    if only_async_att:
        lines.append(f"- 仅异步附件示例：{only_async_att[:10]}")
    lines.append("")

    report = "\n".join(lines) + "\n"
    print(report)
    if args.report:
        Path(args.report).write_text(report, encoding="utf-8")
        print(f"[已写入] {args.report}")


if __name__ == "__main__":
    main()
