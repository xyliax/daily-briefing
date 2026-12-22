from __future__ import annotations

import argparse
import json
import logging
import sys

from src.agent import distill_single_article, generate_html_page, synthesize_briefing
from src.config import Settings
from src.fetcher import fetch_new_articles
from src.llm_client import StatelessLLMClient
from src.memory import MemoryStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("main")


def run_pipeline(
    settings: Settings,
    *,
    llm: StatelessLLMClient | None = None,
    check_fetch_only: bool = False,
) -> dict:
    now_local = settings.now_local()
    date_str = now_local.strftime("%Y-%m-%d")
    now_iso = now_local.isoformat(timespec="seconds")

    logger.info("=== 启动无状态 AI 简报任务 (%s) ===", date_str)

    # 1. 读取极简外置记忆
    memory = MemoryStore(
        settings.memory_path,
        max_entries=settings.max_memory_entries,
        max_entry_chars=settings.max_memory_entry_chars,
        max_tokens=settings.max_memory_tokens,
        max_seen_urls=settings.max_seen_urls,
    )
    memory_context = memory.format_for_prompt()

    if check_fetch_only:
        raw_articles = fetch_new_articles(settings, memory, llm=None)
        logger.info("抓取检测完成：共发现 %d 篇新文章", len(raw_articles))
        for idx, art in enumerate(raw_articles, start=1):
            logger.info("  [%d] (%s) %s -> %s (%d chars)", idx, art.source, art.title, art.url, len(art.clean_text))
        return {"fetched": len(raw_articles)}

    # 2. 初始化严格无状态 LLM 客户端
    client = llm or StatelessLLMClient(settings)

    # 3. 抓取本期新文章（已做 URL 硬去重 + 正文净提取）
    raw_articles = fetch_new_articles(settings, memory, client)
    logger.info("抓取完成：获得 %d 篇待蒸馏新文章", len(raw_articles))

    # 4. Stage 1：单篇独立无状态蒸馏（原文在此阶段消耗后即销毁）
    distilled_notes = []
    for idx, article in enumerate(raw_articles, start=1):
        logger.info("正在蒸馏 [%d/%d]: %s", idx, len(raw_articles), article.title)
        note = distill_single_article(client, article, settings)
        if note:
            distilled_notes.append(note)

    # 5. Stage 2：结合极简记忆做语义去重与 300~450 字汇总
    logger.info("开始生成本期总览与语义去重（有效要点 %d 篇）...", len(distilled_notes))
    briefing = synthesize_briefing(
        client,
        date_str=date_str,
        memory_context=memory_context,
        distilled_notes=distilled_notes,
        settings=settings,
    )

    # 6. Stage 3：AI 独立生成 report.html
    logger.info("开始生成网页 report.html...")
    html_content = generate_html_page(client, briefing, settings)
    settings.report_path.write_text(html_content, encoding="utf-8")
    logger.info("已生成明文网页: %s (%d bytes)", settings.report_path, len(html_content.encode("utf-8")))

    # 7. 更新并裁剪 memory.json（强制 <=200字、仅留最近7期、总Token <=1500）
    all_fetched_urls = [a.url for a in raw_articles]
    memory.update_and_save(
        date_str=date_str,
        summary_text=briefing.get("memory_entry", ""),
        new_urls=all_fetched_urls,
        updated_iso=now_iso,
    )

    # 8. 写入临时推送元信息（已被 .gitignore 忽略，专供 Bark 推送使用）
    summary_text = briefing.get("overall_summary", "")
    run_meta = {
        "date": date_str,
        "headline": briefing.get("headline", f"{date_str} AI 每日简报"),
        "article_count": len(briefing.get("selected_articles", [])),
        "summary_preview": summary_text[:90] + ("…" if len(summary_text) > 90 else ""),
    }
    settings.run_meta_path.write_text(
        json.dumps(run_meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    logger.info("=== AI 简报生成与记忆裁剪全部完成 ===")
    return run_meta


def main() -> int:
    parser = argparse.ArgumentParser(description="Stateless Daily AI Briefing Agent")
    parser.add_argument(
        "--check-fetch",
        action="store_true",
        help="仅测试抓取 config/sources.json（不调用 LLM、不修改 memory.json）",
    )
    args = parser.parse_args()

    settings = Settings.from_env(require_api_key=not args.check_fetch)
    run_pipeline(settings, check_fetch_only=args.check_fetch)
    return 0


if __name__ == "__main__":
    sys.exit(main())
