from __future__ import annotations

import html
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

NAV_STYLE_BLOCK = """<style id="dab-archive-style">
.dab-topbar {
  position: sticky;
  top: 0;
  z-index: 999;
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  background: rgba(255, 255, 255, 0.86);
  border-bottom: 1px solid rgba(128, 128, 128, 0.22);
  padding: 10px 16px;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Hiragino Sans GB", sans-serif;
  font-size: 14px;
}
.dab-topbar-inner {
  max-width: 760px;
  margin: 0 auto;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.dab-nav-links {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.dab-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 5px 12px;
  border-radius: 999px;
  text-decoration: none;
  font-weight: 500;
  font-size: 13px;
  color: #1f2937;
  background: rgba(128, 128, 128, 0.12);
  border: 1px solid rgba(128, 128, 128, 0.2);
  transition: opacity 0.15s ease, transform 0.15s ease;
}
.dab-btn:hover { opacity: 0.85; transform: translateY(-1px); }
.dab-btn-primary {
  background: #2563eb;
  color: #ffffff !important;
  border-color: #2563eb;
}
.dab-badge {
  font-size: 12px;
  opacity: 0.72;
  white-space: nowrap;
}
.dab-archive-footer {
  max-width: 760px;
  margin: 32px auto 40px;
  padding: 20px;
  border-radius: 16px;
  background: rgba(128, 128, 128, 0.07);
  border: 1px solid rgba(128, 128, 128, 0.2);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Hiragino Sans GB", sans-serif;
  box-sizing: border-box;
}
.dab-archive-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 14px;
  flex-wrap: wrap;
}
.dab-archive-title {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
}
.dab-archive-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 8px;
}
.dab-archive-item a {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 12px;
  border-radius: 10px;
  text-decoration: none;
  color: inherit;
  background: rgba(128, 128, 128, 0.06);
  border: 1px solid rgba(128, 128, 128, 0.14);
}
.dab-archive-item a:hover {
  border-color: #2563eb;
}
.dab-archive-item-main {
  display: flex;
  align-items: baseline;
  gap: 10px;
  min-width: 0;
  flex-wrap: wrap;
}
.dab-archive-date {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  padding: 2px 7px;
  border-radius: 6px;
  background: rgba(37, 99, 235, 0.12);
  color: #2563eb;
  flex-shrink: 0;
}
.dab-archive-headline {
  font-size: 14px;
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
}
.dab-archive-meta {
  font-size: 12px;
  opacity: 0.65;
  flex-shrink: 0;
}
@media (prefers-color-scheme: dark) {
  .dab-topbar {
    background: rgba(17, 24, 39, 0.86);
    border-bottom-color: rgba(255, 255, 255, 0.12);
  }
  .dab-btn {
    color: #f3f4f6;
    background: rgba(255, 255, 255, 0.09);
    border-color: rgba(255, 255, 255, 0.14);
  }
  .dab-archive-date {
    background: rgba(96, 165, 250, 0.18);
    color: #93c5fd;
  }
}
</style>"""


class ArchiveIndex:
    """
    外置归档目录索引（archive_index.json）：
    - 仅用于确定性构建导航栏与往期归档目录页 archive.html
    - 严禁注入大模型 Prompt，绝不造成上下文污染
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.items: list[dict[str, Any]] = self._load()

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            items = raw.get("items", []) if isinstance(raw, dict) else []
            if not isinstance(items, list):
                return []
            cleaned = [i for i in items if isinstance(i, dict) and i.get("date")]
            cleaned.sort(key=lambda x: str(x.get("date", "")), reverse=True)
            return cleaned
        except json.JSONDecodeError as exc:
            logger.warning("archive_index.json 解析失败，将重新初始化: %s", exc)
            return []

    def get_by_date(self, date_str: str) -> dict[str, Any] | None:
        for item in self.items:
            if item.get("date") == date_str:
                return item
        return None

    def upsert_and_save(
        self,
        *,
        date_str: str,
        headline: str,
        article_count: int,
        updated_iso: str,
    ) -> dict[str, Any]:
        entry = {
            "date": date_str,
            "headline": headline.strip() or f"{date_str} AI 每日简报",
            "article_count": int(article_count),
            "file": f"archive/{date_str}.html",
            "updated_at": updated_iso,
        }
        remaining = [i for i in self.items if i.get("date") != date_str]
        remaining.append(entry)
        remaining.sort(key=lambda x: str(x.get("date", "")), reverse=True)
        self.items = remaining

        payload = {
            "version": 1,
            "last_updated": updated_iso,
            "total": len(self.items),
            "items": self.items,
        }
        tmp_path = self.path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, self.path)
        logger.info("archive_index.json 已更新：累计归档 %d 期", len(self.items))
        return entry


def _inject_parts(raw_html: str, topbar_html: str, footer_html: str) -> str:
    result = raw_html
    if "</head>" in result.lower():
        result = re.sub(
            r"</head>",
            lambda _: f"{NAV_STYLE_BLOCK}\n</head>",
            result,
            count=1,
            flags=re.IGNORECASE,
        )
    else:
        result = f"{NAV_STYLE_BLOCK}\n{result}"

    if re.search(r"<body\b[^>]*>", result, flags=re.IGNORECASE):
        result = re.sub(
            r"(<body\b[^>]*>)",
            lambda m: f"{m.group(1)}\n{topbar_html}",
            result,
            count=1,
            flags=re.IGNORECASE,
        )
    else:
        result = f"{topbar_html}\n{result}"

    if footer_html:
        if "</body>" in result.lower():
            result = re.sub(
                r"</body>",
                lambda _: f"{footer_html}\n</body>",
                result,
                count=1,
                flags=re.IGNORECASE,
            )
        else:
            result = f"{result}\n{footer_html}"

    return result


def decorate_daily_html(
    raw_html: str,
    *,
    date_str: str,
    archive_items: list[dict[str, Any]],
    is_archive_page: bool,
) -> str:
    """
    给 AI 生成的页面注入统一导航栏与近期归档入口（纯确定性处理，零额外 LLM Token）。
    - is_archive_page=False: 用于根目录 index.html（链接采用 ./archive.html 与 ./archive/YYYY-MM-DD.html）
    - is_archive_page=True:  用于 archive/YYYY-MM-DD.html（链接采用 ../index.html 与 ../archive.html）
    """
    total = len(archive_items)
    escaped_date = html.escape(date_str)

    if is_archive_page:
        # 找出比当前日期更早的上一期，便于顺序翻阅
        prev_item = next((i for i in archive_items if str(i.get("date", "")) < date_str), None)
        prev_link = ""
        if prev_item:
            pdate = html.escape(str(prev_item["date"]))
            prev_link = f'<a class="dab-btn" href="./{pdate}.html">← 上一期 ({pdate})</a>'

        topbar = (
            '<nav class="dab-topbar" aria-label="归档导航"><div class="dab-topbar-inner">'
            '<div class="dab-nav-links">'
            '<a class="dab-btn dab-btn-primary" href="../index.html">📰 返回今日最新</a>'
            f'<a class="dab-btn" href="../archive.html">📚 全部往期 ({total})</a>'
            f"{prev_link}"
            "</div>"
            f'<span class="dab-badge">历史归档 · {escaped_date}</span>'
            "</div></nav>"
        )
        footer = (
            '<section class="dab-archive-footer">'
            '<div class="dab-archive-header">'
            '<h2 class="dab-archive-title">📚 浏览其他日期</h2>'
            '<div class="dab-nav-links">'
            '<a class="dab-btn dab-btn-primary" href="../index.html">返回今日最新</a>'
            f'<a class="dab-btn" href="../archive.html">查看全部 {total} 期归档 →</a>'
            "</div></div></section>"
        )
        return _inject_parts(raw_html, topbar, footer)

    # 今日首页 index.html
    topbar = (
        '<nav class="dab-topbar" aria-label="站点导航"><div class="dab-topbar-inner">'
        '<div class="dab-nav-links">'
        f'<span class="dab-btn dab-btn-primary">📰 今日简报 · {escaped_date}</span>'
        f'<a class="dab-btn" href="./archive.html">📚 往期归档 ({total})</a>'
        "</div>"
        '<span class="dab-badge">AI Daily Briefing</span>'
        "</div></nav>"
    )

    recent_items = archive_items[:8]
    rows: list[str] = []
    for item in recent_items:
        idate = html.escape(str(item.get("date", "")))
        iheadline = html.escape(str(item.get("headline", "")))
        icount = int(item.get("article_count", 0))
        badge = f"{icount} 篇" if icount > 0 else "无新文"
        current_tag = "（本期）" if item.get("date") == date_str else ""
        rows.append(
            '<li class="dab-archive-item">'
            f'<a href="./archive/{idate}.html">'
            '<span class="dab-archive-item-main">'
            f'<span class="dab-archive-date">{idate}</span>'
            f'<span class="dab-archive-headline">{iheadline}{current_tag}</span>'
            "</span>"
            f'<span class="dab-archive-meta">{badge} →</span>'
            "</a></li>"
        )

    footer = (
        '<section class="dab-archive-footer" aria-label="往期归档">'
        '<div class="dab-archive-header">'
        '<h2 class="dab-archive-title">📚 往期每日简报</h2>'
        f'<a class="dab-btn" href="./archive.html">查看全部 {total} 期 →</a>'
        "</div>"
        f'<ul class="dab-archive-list">{"".join(rows)}</ul>'
        "</section>"
    )
    return _inject_parts(raw_html, topbar, footer)


def render_archive_directory_html(archive_items: list[dict[str, Any]], updated_iso: str) -> str:
    """渲染独立完整的往期归档目录页 archive.html（带前端即时关键词/日期搜索）。"""
    total = len(archive_items)
    cards: list[str] = []
    for item in archive_items:
        idate = html.escape(str(item.get("date", "")))
        iheadline = html.escape(str(item.get("headline", "")))
        icount = int(item.get("article_count", 0))
        badge = f"精选 {icount} 篇" if icount > 0 else "常规巡检 · 暂无新文"
        search_key = html.escape(f"{item.get('date', '')} {item.get('headline', '')}".lower())
        cards.append(
            f'<li class="entry" data-search="{search_key}">'
            f'<a href="./archive/{idate}.html">'
            '<div class="entry-top">'
            f'<span class="date-pill">{idate}</span>'
            f'<span class="count-pill">{badge}</span>'
            "</div>"
            f'<div class="entry-title">{iheadline}</div>'
            "</a></li>"
        )

    list_html = "".join(cards) if cards else '<li class="empty">暂无历史归档记录。</li>'

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>往期归档 · 每日 AI 简报</title>
  <style>
    :root {{
      --bg: #f8fafc;
      --card: #ffffff;
      --text: #0f172a;
      --muted: #64748b;
      --border: #e2e8f0;
      --accent: #2563eb;
      --accent-soft: rgba(37, 99, 235, 0.1);
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #0b1120;
        --card: #111827;
        --text: #f1f5f9;
        --muted: #94a3b8;
        --border: #1e293b;
        --accent: #60a5fa;
        --accent-soft: rgba(96, 165, 250, 0.16);
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Hiragino Sans GB", sans-serif;
      line-height: 1.6;
    }}
    .wrap {{
      max-width: 760px;
      margin: 0 auto;
      padding: 20px 16px 56px;
    }}
    .topbar {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 24px;
      flex-wrap: wrap;
    }}
    .back-btn {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 8px 14px;
      border-radius: 999px;
      text-decoration: none;
      background: var(--accent);
      color: #ffffff;
      font-weight: 600;
      font-size: 14px;
    }}
    h1 {{
      margin: 0 0 6px;
      font-size: 26px;
      letter-spacing: -0.02em;
    }}
    .subtitle {{
      margin: 0 0 20px;
      color: var(--muted);
      font-size: 14px;
    }}
    .search-box {{
      width: 100%;
      padding: 12px 14px;
      border-radius: 12px;
      border: 1px solid var(--border);
      background: var(--card);
      color: var(--text);
      font-size: 15px;
      margin-bottom: 18px;
      outline: none;
    }}
    .search-box:focus {{
      border-color: var(--accent);
    }}
    .entries {{
      list-style: none;
      margin: 0;
      padding: 0;
      display: grid;
      gap: 12px;
    }}
    .entry a {{
      display: block;
      padding: 16px 18px;
      border-radius: 14px;
      background: var(--card);
      border: 1px solid var(--border);
      text-decoration: none;
      color: inherit;
      transition: transform 0.12s ease, border-color 0.12s ease;
    }}
    .entry a:hover {{
      border-color: var(--accent);
      transform: translateY(-1px);
    }}
    .entry-top {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-bottom: 8px;
    }}
    .date-pill {{
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 13px;
      font-weight: 600;
      padding: 2px 9px;
      border-radius: 999px;
      background: var(--accent-soft);
      color: var(--accent);
    }}
    .count-pill {{
      font-size: 12px;
      color: var(--muted);
    }}
    .entry-title {{
      font-size: 16px;
      font-weight: 600;
      line-height: 1.45;
    }}
    .empty {{
      text-align: center;
      padding: 40px 16px;
      color: var(--muted);
    }}
    footer {{
      margin-top: 32px;
      text-align: center;
      font-size: 12px;
      color: var(--muted);
    }}
  </style>
</head>
<body>
  <main class="wrap">
    <div class="topbar">
      <a class="back-btn" href="./index.html">← 返回今日最新简报</a>
      <span class="count-pill">累计 {total} 期</span>
    </div>
    <h1>📚 往期每日简报归档</h1>
    <p class="subtitle">点击任意日期即可进入当天的完整简报页面（已勾选记住密码后跨页免密直达）。</p>
    <input id="filterInput" class="search-box" type="search" placeholder="按日期（如 2026-12）或标题关键词筛选…" autocomplete="off">
    <ul id="entriesList" class="entries">{list_html}</ul>
    <footer>Stateless AI Briefing · 最近同步：{html.escape(updated_iso)}</footer>
  </main>
  <script>
    (function () {{
      var input = document.getElementById('filterInput');
      var items = Array.prototype.slice.call(document.querySelectorAll('#entriesList .entry'));
      if (!input) return;
      input.addEventListener('input', function () {{
        var q = input.value.trim().toLowerCase();
        items.forEach(function (el) {{
          var hay = el.getAttribute('data-search') || '';
          el.style.display = (!q || hay.indexOf(q) !== -1) ? '' : 'none';
        }});
      }});
    }})();
  </script>
</body>
</html>
"""
