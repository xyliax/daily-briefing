from __future__ import annotations

import argparse
import json
import logging
import sys

from src.agent import distill_single_article, generate_html_page, synthesize_briefing
from src.archive import ArchiveIndex, decorate_daily_html, render_archive_directory_html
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

    # 1. 读取极简外置记忆 & 归档索引（归档索引绝不传入 LLM，仅用于构建导航与归档页）
    memory = MemoryStore(
        settings.memory_path,
        max_entries=settings.max_memory_entries,
        max_entry_chars=settings.max_memory_entry_chars,
        max_tokens=settings.max_memory_tokens,
        max_seen_urls=settings.max_seen_urls,
    )
    memory_context = memory.format_for_prompt()
    archive_index = ArchiveIndex(settings.archive_index_path)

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

    selected_count = len(briefing.get("selected_articles", []))
    existing_today = archive_index.get_by_date(date_str)
    today_archive_file = settings.archive_dir / f"{date_str}.html"
    preserve_existing_today = (
        selected_count == 0
        and existing_today is not None
        and int(existing_today.get("article_count", 0)) > 0
        and today_archive_file.exists()
    )

    settings.build_dir.mkdir(parents=True, exist_ok=True)

    if preserve_existing_today:
        logger.info(
            "今日 (%s) 已有含 %d 篇文章的正式简报，本次无新增内容，保留今日正文页不覆盖。",
            date_str,
            existing_today["article_count"],
        )
        # 仅刷新归档目录页与 memory.json 时间戳（维持防休眠）
        archive_dir_html = render_archive_directory_html(archive_index.items, now_iso)
        (settings.build_dir / "archive.html").write_text(archive_dir_html, encoding="utf-8")

        memory.update_and_save(
            date_str=date_str,
            summary_text="",
            new_urls=[a.url for a in raw_articles],
            updated_iso=now_iso,
        )

        run_meta = {
            "date": date_str,
            "headline": str(existing_today.get("headline", f"{date_str} AI 每日简报")),
            "article_count": int(existing_today.get("article_count", 0)),
            "summary_preview": "今日暂无更多新增文章，可点击查看今日已发布简报或浏览往期归档。",
            "updated_today_page": False,
        }
    else:
        # 6. Stage 3：AI 独立生成原始网页，随后确定性注入「今日 / 往期归档」导航入口
        logger.info("开始生成网页 report.html 与每日独立归档页...")
        raw_html = generate_html_page(client, briefing, settings)

        # 更新外置归档目录索引（先更新再注入，保证最新一期出现在列表顶部）
        archive_index.upsert_and_save(
            date_str=date_str,
            headline=briefing.get("headline", f"{date_str} AI 每日简报"),
            article_count=selected_count,
            updated_iso=now_iso,
        )

        root_html = decorate_daily_html(
            raw_html,
            date_str=date_str,
            archive_items=archive_index.items,
            is_archive_page=False,
        )
        day_archive_html = decorate_daily_html(
            raw_html,
            date_str=date_str,
            archive_items=archive_index.items,
            is_archive_page=True,
        )
        archive_dir_html = render_archive_directory_html(archive_index.items, now_iso)

        settings.report_path.write_text(root_html, encoding="utf-8")
        (settings.build_dir / "day.html").write_text(day_archive_html, encoding="utf-8")
        (settings.build_dir / "archive.html").write_text(archive_dir_html, encoding="utf-8")
        logger.info(
            "已生成明文构建产物：report.html (%d bytes), _build/day.html, _build/archive.html",
            len(root_html.encode("utf-8")),
        )

        # 7. 更新并裁剪 memory.json（强制 <=200字、仅留最近7期、总Token <=1500）
        all_fetched_urls = [a.url for a in raw_articles]
        memory.update_and_save(
            date_str=date_str,
            summary_text=briefing.get("memory_entry", ""),
            new_urls=all_fetched_urls,
            updated_iso=now_iso,
        )

        summary_text = briefing.get("overall_summary", "")
        run_meta = {
            "date": date_str,
            "headline": briefing.get("headline", f"{date_str} AI 每日简报"),
            "article_count": selected_count,
            "summary_preview": summary_text[:90] + ("…" if len(summary_text) > 90 else ""),
            "updated_today_page": True,
        }

    # 8. 写入临时推送元信息（已被 .gitignore 忽略，专供加密脚本与 Bark 推送使用）
    settings.run_meta_path.write_text(
        json.dumps(run_meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    logger.info("=== AI 简报生成、归档构建与记忆裁剪全部完成 ===")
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
