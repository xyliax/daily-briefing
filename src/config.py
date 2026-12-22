from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent


def _env_int(key: str, default: int) -> int:
    raw = os.getenv(key, "").strip()
    if not raw:
        return default
    return int(raw)


@dataclass(frozen=True)
class Settings:
    openai_api_key: str
    openai_base_url: str | None
    openai_model: str
    openai_fast_model: str

    # 记忆与上下文硬性预算（防污染核心防线）
    max_memory_entries: int = 7        # 每日模式留 7 期；每周模式可设为 4
    max_memory_entry_chars: int = 200  # 单期记忆硬上限 200 字
    max_memory_tokens: int = 1500      # 注入上下文的历史记忆总 Token 上限
    max_seen_urls: int = 300           # 本地硬去重 URL 队列上限（不进上下文）

    # 抓取预算控制
    lookback_hours: int = 36           # 覆盖时区与定时抖动，重复靠 seen_urls 拦截
    max_article_chars: int = 3500      # 单篇送入蒸馏器的纯文本上限
    max_total_articles: int = 15       # 单期最多处理文章篇数
    timezone_offset: int = 8           # 默认 UTC+8 北京时间

    # 路径配置
    sources_path: Path = ROOT_DIR / "config" / "sources.json"
    memory_path: Path = ROOT_DIR / "memory.json"
    archive_index_path: Path = ROOT_DIR / "archive_index.json"
    archive_dir: Path = ROOT_DIR / "archive"
    build_dir: Path = ROOT_DIR / "_build"
    report_path: Path = ROOT_DIR / "report.html"
    run_meta_path: Path = ROOT_DIR / ".run_meta.json"

    @classmethod
    def from_env(cls, *, require_api_key: bool = True) -> "Settings":
        api_key = os.getenv("OPENAI_API_KEY", "").strip()
        if require_api_key and not api_key:
            raise ValueError("缺少环境变量 OPENAI_API_KEY")

        base_url = os.getenv("OPENAI_BASE_URL", "").strip() or None
        model = os.getenv("OPENAI_MODEL", "").strip() or "gpt-4o-mini"
        fast_model = os.getenv("OPENAI_FAST_MODEL", "").strip() or model

        return cls(
            openai_api_key=api_key,
            openai_base_url=base_url,
            openai_model=model,
            openai_fast_model=fast_model,
            max_memory_entries=_env_int("MAX_MEMORY_ENTRIES", 7),
            lookback_hours=_env_int("LOOKBACK_HOURS", 36),
            max_total_articles=_env_int("MAX_TOTAL_ARTICLES", 15),
            timezone_offset=_env_int("TIMEZONE_OFFSET", 8),
        )

    def now_local(self) -> datetime:
        tz = timezone(timedelta(hours=self.timezone_offset))
        return datetime.now(tz)
