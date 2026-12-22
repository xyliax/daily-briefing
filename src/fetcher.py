from __future__ import annotations

import calendar
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin, urlparse

import feedparser
import httpx
import trafilatura
from bs4 import BeautifulSoup

from src.config import Settings
from src.llm_client import StatelessLLMClient
from src.memory import MemoryStore, canonicalize_url

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

SKIP_PATH_KEYWORDS = (
    "/login",
    "/signin",
    "/signup",
    "/register",
    "/about",
    "/contact",
    "/privacy",
    "/terms",
    "/careers",
    "/tag/",
    "/tags/",
    "/category/",
    "/author/",
    "/search",
)

SKIP_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".webp",
    ".pdf",
    ".zip",
    ".mp4",
    ".css",
    ".js",
)


@dataclass
class RawArticle:
    title: str
    url: str
    source: str
    published_at: str
    clean_text: str


def _clean_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _strip_html_tags(raw_html: str) -> str:
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "lxml")
    return _clean_whitespace(soup.get_text(" "))


def _discover_feed_url(html: str, page_url: str) -> str | None:
    soup = BeautifulSoup(html, "lxml")
    for link in soup.find_all(
        "link",
        attrs={"rel": lambda v: v and "alternate" in str(v).lower()},
    ):
        ltype = str(link.get("type", "")).lower()
        href = link.get("href")
        if href and any(t in ltype for t in ("rss", "atom", "xml")):
            return urljoin(page_url, str(href))
    return None


def _extract_web_candidates(
    html: str,
    page_url: str,
    memory: MemoryStore,
    selector: str = "",
) -> list[dict[str, str]]:
    """从普通网页提取干净的候选链接清单（剥离全部 HTML 标签，仅保留标题和 URL）。"""
    soup = BeautifulSoup(html, "lxml")
    base_host = urlparse(page_url).netloc.lower()
    page_norm = canonicalize_url(page_url)

    if not selector:
        for noisy in soup.find_all(["nav", "footer", "aside", "script", "style"]):
            noisy.decompose()
        anchors = (
            soup.select("main a[href], article a[href], h1 a[href], h2 a[href], h3 a[href]")
            or soup.find_all("a", href=True)
        )
    else:
        anchors = soup.select(selector)

    seen_local: set[str] = set()
    candidates: list[dict[str, str]] = []

    for a in anchors:
        href = str(a.get("href", "")).strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        abs_url = urljoin(page_url, href)
        parsed = urlparse(abs_url)
        if parsed.scheme not in ("http", "https"):
            continue
        if parsed.netloc.lower() != base_host:
            continue
        lower_path = parsed.path.lower()
        if lower_path in ("", "/") or lower_path.endswith(SKIP_EXTENSIONS):
            continue
        if any(kw in lower_path for kw in SKIP_PATH_KEYWORDS):
            continue

        norm = canonicalize_url(abs_url)
        if norm == page_norm or norm in seen_local or memory.is_seen(abs_url):
            continue

        title = _clean_whitespace(a.get_text(" "))
        if len(title) < 6:
            continue

        seen_local.add(norm)
        candidates.append({"title": title[:140], "url": abs_url})
        if len(candidates) >= 35:
            break

    return candidates


def _pick_links_with_agent(
    llm: StatelessLLMClient | None,
    source_name: str,
    candidates: list[dict[str, str]],
    max_items: int,
    fast_model: str,
) -> list[dict[str, str]]:
    """
    轻量无状态选链 Agent：
    仅传入几十行紧凑的 `序号. 标题 | URL` 清单（绝不传原始 HTML），挑选真正的新发布文章。
    """
    if llm is None or len(candidates) <= max_items:
        return candidates[:max_items]

    listing = "\n".join(
        f"{idx}. {item['title']} | {item['url']}"
        for idx, item in enumerate(candidates)
    )
    system_prompt = (
        "你是网页文章链接筛选器。根据给定的紧凑链接清单，挑选出最可能是最新发布的正文文章链接，"
        "排除栏目索引页、登录页、帮助文档、静态介绍页或广告。\n"
        '严格返回 JSON：{"selected_indices": [0, 2, ...]}，最多返回指定数量。'
    )
    user_prompt = (
        f"来源站点：{source_name}\n"
        f"最多挑选：{max_items} 篇\n\n"
        f"候选链接清单：\n{listing}"
    )

    try:
        result = llm.complete_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            model=fast_model,
            temperature=0.0,
            max_tokens=300,
        )
        indices = result.get("selected_indices", [])
        picked = [
            candidates[i]
            for i in indices
            if isinstance(i, int) and 0 <= i < len(candidates)
        ]
        if picked:
            return picked[:max_items]
    except Exception as exc:
        logger.warning("[%s] 智能选链失败，回退为前 %d 条候选链接: %s", source_name, max_items, exc)

    return candidates[:max_items]


def _extract_clean_body(
    client: httpx.Client,
    url: str,
    fallback_text: str,
    max_chars: int,
) -> str:
    """下载单篇文章并抽取干净正文（剥离 HTML 样式/导航/脚本），并强制截断。"""
    text = ""
    try:
        resp = client.get(url)
        resp.raise_for_status()
        extracted = trafilatura.extract(
            resp.text,
            url=url,
            include_comments=False,
            include_tables=False,
            no_fallback=False,
        )
        if extracted:
            text = _clean_whitespace(extracted)
        else:
            soup = BeautifulSoup(resp.text, "lxml")
            container = soup.find("article") or soup.find("main") or soup.body
            if container:
                paragraphs = [
                    _clean_whitespace(p.get_text(" "))
                    for p in container.find_all("p")
                ]
                text = " ".join(p for p in paragraphs if len(p) > 20)
    except Exception as exc:
        logger.warning("正文抓取失败 (%s)，尝试使用 RSS 摘要兜底: %s", url, exc)

    if len(text) < 120 and len(fallback_text) > len(text):
        text = fallback_text

    return text[:max_chars]


def _parse_feed_entries(
    feed_text: str,
    source_name: str,
    max_items: int,
    lookback_hours: int,
    memory: MemoryStore,
) -> list[dict[str, str]]:
    parsed = feedparser.parse(feed_text)
    if not parsed.entries:
        return []

    cutoff_ts = time.time() - lookback_hours * 3600
    selected: list[dict[str, str]] = []

    for entry in parsed.entries:
        link = str(entry.get("link", "")).strip()
        title = _clean_whitespace(str(entry.get("title", "")))
        if not link or not title or memory.is_seen(link):
            continue

        time_struct = entry.get("published_parsed") or entry.get("updated_parsed")
        published_iso = ""
        if time_struct:
            entry_ts = calendar.timegm(time_struct)
            if entry_ts < cutoff_ts:
                continue
            published_iso = datetime.fromtimestamp(entry_ts, tz=timezone.utc).strftime("%Y-%m-%d")

        raw_summary = ""
        if entry.get("content") and isinstance(entry.content, list):
            raw_summary = str(entry.content[0].get("value", ""))
        elif entry.get("summary"):
            raw_summary = str(entry.get("summary", ""))

        selected.append(
            {
                "title": title,
                "url": link,
                "source": source_name,
                "published_at": published_iso,
                "fallback_text": _strip_html_tags(raw_summary),
            }
        )
        if len(selected) >= max_items:
            break

    return selected


def fetch_new_articles(
    settings: Settings,
    memory: MemoryStore,
    llm: StatelessLLMClient | None,
) -> list[RawArticle]:
    """遍历 sources.json，抓取本期未处理的新文章，返回已净化截断的纯文本对象列表。"""
    if not settings.sources_path.exists():
        raise FileNotFoundError(f"找不到信源配置文件: {settings.sources_path}")

    cfg = json.loads(settings.sources_path.read_text(encoding="utf-8"))
    sources: list[dict[str, Any]] = cfg.get("sources", [])
    if not sources:
        raise ValueError("config/sources.json 中没有配置任何 sources")

    articles: list[RawArticle] = []
    seen_in_run: set[str] = set()
    failed_sources = 0

    with httpx.Client(headers=DEFAULT_HEADERS, timeout=20.0, follow_redirects=True) as client:
        for src in sources:
            if len(articles) >= settings.max_total_articles:
                break

            name = str(src.get("name", src.get("url", "未知来源")))
            url = str(src.get("url", "")).strip()
            src_type = str(src.get("type", "auto")).lower()
            max_items = int(src.get("max_items", 5))
            selector = str(src.get("link_selector", "")).strip()

            if not url:
                continue

            logger.info("开始巡检信源 [%s]: %s (mode=%s)", name, url, src_type)
            try:
                resp = client.get(url)
                resp.raise_for_status()
                body_text = resp.text
                candidates: list[dict[str, str]] = []

                if src_type in ("rss", "auto"):
                    candidates = _parse_feed_entries(
                        body_text, name, max_items, settings.lookback_hours, memory
                    )

                if not candidates and src_type == "auto":
                    discovered_feed = _discover_feed_url(body_text, str(resp.url))
                    if discovered_feed:
                        logger.info("[%s] 自动发现 RSS 订阅源: %s", name, discovered_feed)
                        feed_resp = client.get(discovered_feed)
                        feed_resp.raise_for_status()
                        candidates = _parse_feed_entries(
                            feed_resp.text, name, max_items, settings.lookback_hours, memory
                        )

                if not candidates and src_type in ("web", "auto"):
                    raw_links = _extract_web_candidates(body_text, str(resp.url), memory, selector)
                    picked = _pick_links_with_agent(
                        llm, name, raw_links, max_items, settings.openai_fast_model
                    )
                    candidates = [
                        {
                            "title": item["title"],
                            "url": item["url"],
                            "source": name,
                            "published_at": "",
                            "fallback_text": "",
                        }
                        for item in picked
                    ]

                logger.info("[%s] 发现 %d 篇待抓取新文章", name, len(candidates))

                for item in candidates:
                    if len(articles) >= settings.max_total_articles:
                        break
                    norm = canonicalize_url(item["url"])
                    if norm in seen_in_run or memory.is_seen(item["url"]):
                        continue
                    seen_in_run.add(norm)

                    clean_text = _extract_clean_body(
                        client,
                        item["url"],
                        item.get("fallback_text", ""),
                        settings.max_article_chars,
                    )
                    if len(clean_text) < 80:
                        logger.warning("跳过正文过短的文章: %s (%s)", item["title"], item["url"])
                        continue

                    articles.append(
                        RawArticle(
                            title=item["title"],
                            url=item["url"],
                            source=name,
                            published_at=item.get("published_at", ""),
                            clean_text=clean_text,
                        )
                    )
            except Exception as exc:
                failed_sources += 1
                logger.error("信源 [%s] 抓取异常（已跳过不影响其余信源）: %s", name, exc)

    if failed_sources == len(sources):
        raise RuntimeError("所有配置的监控信源均抓取失败，请检查网络或目标站点可用性")

    return articles
