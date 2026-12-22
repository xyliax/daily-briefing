from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

logger = logging.getLogger(__name__)

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "spm",
    "ref",
    "source",
}


def canonicalize_url(url: str) -> str:
    """规范化 URL，去除追踪参数、锚点与末尾多余斜杠，保证硬去重准确。"""
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/") or "/"
    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    query = urlencode(sorted(filtered_query))
    return urlunparse((scheme, netloc, path, "", query, ""))


def estimate_tokens(text: str) -> int:
    """
    保守的跨分词器 Token 估算（零外部词表依赖）：
    - 非 ASCII（中文等）按 1.0 token/字 计价（主流现代模型约 0.6~0.95 token/汉字）
    - ASCII 按 0.3 token/字符 计价
    既保证 7 期 × 200 字完整保留，又确保实际总 Token 严格低于 1500。
    """
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_chars = len(text) - non_ascii
    return int(non_ascii * 1.0 + ascii_chars * 0.3) + 1


def truncate_summary(text: str, max_chars: int = 200) -> str:
    compact = re.sub(r"\s+", " ", text or "").strip()
    if len(compact) <= max_chars:
        return compact
    return compact[: max_chars - 1].rstrip("，。；、,.; ") + "…"


class MemoryStore:
    def __init__(
        self,
        path: Path,
        *,
        max_entries: int = 7,
        max_entry_chars: int = 200,
        max_tokens: int = 1500,
        max_seen_urls: int = 300,
    ) -> None:
        self.path = path
        self.max_entries = max_entries
        self.max_entry_chars = max_entry_chars
        self.max_tokens = max_tokens
        self.max_seen_urls = max_seen_urls
        self.data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": 1, "last_updated": "", "entries": [], "seen_urls": []}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            logger.warning("memory.json 解析失败，重置为空记忆: %s", exc)
            return {"version": 1, "last_updated": "", "entries": [], "seen_urls": []}

        entries = raw.get("entries", [])
        if not isinstance(entries, list):
            entries = []
        seen_urls = raw.get("seen_urls", [])
        if not isinstance(seen_urls, list):
            seen_urls = []

        return {
            "version": 1,
            "last_updated": str(raw.get("last_updated", "")),
            "entries": entries[-self.max_entries :],
            "seen_urls": seen_urls[-self.max_seen_urls :],
        }

    def is_seen(self, url: str) -> bool:
        return canonicalize_url(url) in set(self.data["seen_urls"])

    def format_for_prompt(self) -> str:
        """仅输出极简历史摘要供语义去重，严格裁剪至 <= max_tokens。"""
        entries = list(self.data["entries"])[-self.max_entries :]
        if not entries:
            return "（暂无历史记录，本期为首期简报）"

        lines = [
            f"- [{e.get('date', '未知日期')}] {truncate_summary(str(e.get('summary', '')), self.max_entry_chars)}"
            for e in entries
            if e.get("summary")
        ]

        while len(lines) > 1 and estimate_tokens("\n".join(lines)) > self.max_tokens:
            lines.pop(0)

        formatted = "\n".join(lines) if lines else "（暂无历史记录）"
        logger.info(
            "加载外部记忆 %d 期，估算 Token ≈ %d (上限 %d)",
            len(lines),
            estimate_tokens(formatted),
            self.max_tokens,
        )
        return formatted

    def update_and_save(
        self,
        *,
        date_str: str,
        summary_text: str,
        new_urls: list[str],
        updated_iso: str,
    ) -> None:
        clean_summary = truncate_summary(summary_text, self.max_entry_chars)
        entries: list[dict[str, str]] = list(self.data["entries"])
        if clean_summary:
            entries = [e for e in entries if e.get("date") != date_str]
            entries.append({"date": date_str, "summary": clean_summary})

        entries = entries[-self.max_entries :]

        while len(entries) > 1:
            preview = "\n".join(f"- [{e['date']}] {e['summary']}" for e in entries)
            if estimate_tokens(preview) <= self.max_tokens:
                break
            entries.pop(0)

        seen_list: list[str] = list(self.data["seen_urls"])
        seen_set = set(seen_list)
        for url in new_urls:
            norm = canonicalize_url(url)
            if norm and norm not in seen_set:
                seen_list.append(norm)
                seen_set.add(norm)
        seen_list = seen_list[-self.max_seen_urls :]

        self.data = {
            "version": 1,
            "last_updated": updated_iso,
            "entries": entries,
            "seen_urls": seen_list,
        }

        tmp_path = self.path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, self.path)
        logger.info(
            "memory.json 已更新并裁剪：保留 %d 期摘要，%d 条已抓取 URL",
            len(entries),
            len(seen_list),
        )
