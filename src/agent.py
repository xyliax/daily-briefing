from __future__ import annotations

import json
import logging
import re
from typing import Any

from src.config import Settings
from src.fetcher import RawArticle
from src.llm_client import StatelessLLMClient, strip_code_fences

logger = logging.getLogger(__name__)


def distill_single_article(
    llm: StatelessLLMClient,
    article: RawArticle,
    settings: Settings,
) -> dict[str, Any] | None:
    """
    Stage 1（单篇独立无状态蒸馏）：
    单次会话只接收 1 篇净文本，输出紧凑结构化要点卡片后立即丢弃原文。
    """
    system_prompt = (
        "你是专业信息分析员。请阅读单篇文章正文，提取客观核心事实，不编造未提及信息。\n"
        "严格输出以下 JSON 结构：\n"
        "{\n"
        '  "is_substantive": true,\n'
        '  "title_zh": "简洁中文标题（原文为中文可保留）",\n'
        '  "category": "分类标签（如 AI模型 / 工程实践 / 行业动态 / 开源工具 / 深度观点）",\n'
        '  "key_points": ["要点1（<=35字）", "要点2（<=35字）"],\n'
        '  "short_summary": "80~120字精炼摘要"\n'
        "}\n"
        "如果正文是登录拦截页、报错页或毫无实质内容的广告，请将 is_substantive 设为 false。"
    )
    user_prompt = (
        f"来源：{article.source}\n"
        f"原标题：{article.title}\n"
        f"发布时间：{article.published_at or '近期'}\n"
        f"链接：{article.url}\n\n"
        f"文章正文（已净提取）：\n{article.clean_text}"
    )

    try:
        note = llm.complete_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            model=settings.openai_fast_model,
            temperature=0.1,
            max_tokens=600,
        )
        if not note.get("is_substantive", True):
            logger.info("过滤非实质内容页面: %s", article.url)
            return None
        return {
            "title": str(note.get("title_zh") or article.title).strip(),
            "source": article.source,
            "url": article.url,
            "published_at": article.published_at,
            "category": str(note.get("category") or "综合资讯").strip(),
            "key_points": note.get("key_points", [])[:3],
            "short_summary": str(note.get("short_summary", "")).strip(),
        }
    except Exception as exc:
        logger.warning("单篇蒸馏失败（已跳过）[%s]: %s", article.url, exc)
        return None


def synthesize_briefing(
    llm: StatelessLLMClient,
    *,
    date_str: str,
    memory_context: str,
    distilled_notes: list[dict[str, Any]],
    settings: Settings,
) -> dict[str, Any]:
    """
    Stage 2（主编级语义去重与 300~450 字总览汇总）：
    全新无状态会话，仅输入「极简历史记忆」+「本期紧凑要点卡片」。
    """
    if not distilled_notes:
        return {
            "date": date_str,
            "headline": f"{date_str} 每日简报：监控站点今日暂无新文章",
            "has_new_content": False,
            "overall_summary": (
                f"截至 {date_str}，自动化巡检系统已完成所有既定信源的常规扫描，暂未发现尚未报道过的新发布文章。"
                "往期已收录内容均已通过本地指纹与外置记忆完成去重过滤，避免重复打扰。"
                "系统将继续按计划在下个周期自动监测更新，如有重要新文发布将第一时间提炼并推送至你的手机。"
            ),
            "selected_articles": [],
            "memory_entry": "",
        }

    system_prompt = (
        "你是资深科技/资讯简报主编。请根据【近期历史记忆】与【本期新抓取文章要点】完成本期简报编排。\n\n"
        "核心约束：\n"
        "1. 语义去重：如果某篇候选文章的核心事件已在【近期历史记忆】中被完整报道过（不同媒体转发同一旧闻），"
        "请将其剔除；只有在出现重要新进展时才保留并在摘要中说明最新变化。\n"
        "2. 总览概括（overall_summary）：将本期真正值得关注的新文章融会贯通，写成一段流畅、高信息密度的中文总结，"
        "**字数严格控制在 320~420 字左右（三四百字）**，提炼共性趋势与核心看点，不要机械罗列链接。\n"
        "3. 外置极简记忆（memory_entry）：用**不超过 180 个汉字**高度压缩本期核心报道条目（保留关键实体/产品名/事件），"
        "供未来 7 期去重使用。\n"
        "4. 严禁虚构文章或修改原始 URL。\n\n"
        "严格输出以下 JSON 格式：\n"
        "{\n"
        '  "headline": "本期简报主标题（简洁有重点，<=28字）",\n'
        '  "has_new_content": true,\n'
        '  "overall_summary": "320~420字左右的高质量综合概括段落",\n'
        '  "selected_articles": [\n'
        "    {\n"
        '      "title": "中文标题",\n'
        '      "source": "来源名",\n'
        '      "url": "原始完整URL",\n'
        '      "category": "标签",\n'
        '      "takeaway": "60~100字核心看点"\n'
        "    }\n"
        "  ],\n"
        '  "memory_entry": "严格<=180字的本期核心条目极简摘要"\n'
        "}"
    )

    notes_json = json.dumps(distilled_notes, ensure_ascii=False, indent=2)
    user_prompt = (
        f"本期日期：{date_str}\n\n"
        f"【近期历史记忆（仅用于去重与连续性参考）】\n{memory_context}\n\n"
        f"【本期新抓取文章要点（共 {len(distilled_notes)} 篇）】\n{notes_json}"
    )

    result = llm.complete_json(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        model=settings.openai_model,
        temperature=0.3,
        max_tokens=2500,
    )

    selected = result.get("selected_articles", [])
    if not isinstance(selected, list):
        selected = []

    return {
        "date": date_str,
        "headline": str(result.get("headline") or f"{date_str} AI 每日简报").strip(),
        "has_new_content": bool(result.get("has_new_content", len(selected) > 0)),
        "overall_summary": str(result.get("overall_summary", "")).strip(),
        "selected_articles": selected,
        "memory_entry": str(result.get("memory_entry", "")).strip(),
    }


def _is_valid_html(html: str) -> bool:
    lower = html.lower()
    return (
        len(html) > 400
        and "<html" in lower
        and "</html>" in lower
        and "<body" in lower
        and "</body>" in lower
    )


def generate_html_page(
    llm: StatelessLLMClient,
    briefing: dict[str, Any],
    settings: Settings,
) -> str:
    """
    Stage 3（AI 网页生成）：
    全新无状态会话，仅输入本期结构化简报 JSON，生成独立完整的移动端优先 HTML5 页面。
    绝不注入历史 HTML 或原始抓取长文。
    """
    system_prompt = (
        "你是顶级前端视觉与排版设计师。请根据提供的今日简报 JSON 数据，直接生成一份完整、独立、可直接打开的 HTML5 页面。\n\n"
        "设计规范：\n"
        "1. 移动端优先（用户会从手机 Bark 通知点击打开），同时兼顾桌面端优雅居中阅读（max-width: 760px）。\n"
        "2. 所有 CSS 内联在 <style> 中，不引入任何外部 CDN 字体、图片或 JS 库，确保离线/加密解密后秒开。\n"
        "3. 支持系统自动浅色/深色模式（@media (prefers-color-scheme: dark)），配色克制高级（如杂志编辑部风格）。\n"
        "4. 页面结构清晰：\n"
        "   - 顶部 Header：日期徽章 + 本期主标题 + 收录篇数统计。\n"
        "   - 核心焦点区（Executive Summary Card）：醒目展示 300~450 字的 `overall_summary`，行高舒适（1.8）。\n"
        "   - 精选文章卡片区：按卡片渲染 `selected_articles`，展示分类标签、标题、来源、核心看点，并提供可点击的原文直达按钮（target=\"_blank\" rel=\"noopener noreferrer\"）。\n"
        "   - 底部 Footer：简洁标注自动生成日期与“Stateless AI Briefing”标识。\n"
        "5. 严格忠实于 JSON 中的文字与 URL，不得编造、删减核心概括或篡改链接。\n"
        "6. 只输出纯 HTML 源码（以 <!DOCTYPE html> 开头，以 </html> 结尾），不要输出任何额外说明或 Markdown 代码块标记。"
    )

    payload = {
        "date": briefing["date"],
        "headline": briefing["headline"],
        "has_new_content": briefing["has_new_content"],
        "article_count": len(briefing["selected_articles"]),
        "overall_summary": briefing["overall_summary"],
        "selected_articles": briefing["selected_articles"],
    }
    user_prompt = (
        "请根据以下本期简报数据生成完整 HTML5 页面：\n\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=2)}"
    )

    for attempt in range(1, 3):
        raw_html = llm.complete_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            model=settings.openai_model,
            temperature=0.4,
            max_tokens=4096,
        )
        cleaned = strip_code_fences(raw_html)
        doc_match = re.search(r"(<!doctype html>|<html[\s>])", cleaned, re.IGNORECASE)
        if doc_match:
            cleaned = cleaned[doc_match.start() :].strip()

        if _is_valid_html(cleaned):
            return cleaned
        logger.warning("第 %d 次生成的 HTML 校验未通过，准备重试...", attempt)

    raise RuntimeError("AI 生成的 report.html 连续两次校验失败，已中止发布并触发告警")
