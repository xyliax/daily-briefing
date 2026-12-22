from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.agent import distill_single_article, generate_html_page, synthesize_briefing
from src.config import Settings
from src.fetcher import RawArticle
from src.main import run_pipeline
from src.memory import MemoryStore, canonicalize_url, estimate_tokens, truncate_summary
from src.notify_bark import build_payload, resolve_bark_endpoint, resolve_bark_endpoints


class FakeStatelessLLM:
    """记录每次调用的独立上下文，验证绝无历史对话累加或原文泄漏。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def complete_json(self, system_prompt: str, user_prompt: str, **kwargs) -> dict:
        self.calls.append({"kind": "json", "system": system_prompt, "user": user_prompt})
        if "信息分析员" in system_prompt:
            return {
                "is_substantive": True,
                "title_zh": "测试文章：新模型发布",
                "category": "AI模型",
                "key_points": ["推理速度提升两倍", "支持更长上下文窗口"],
                "short_summary": "某实验室发布新一代模型，在推理效率与多模态能力上有明显提升。",
            }
        if "简报主编" in system_prompt:
            return {
                "headline": "AI 模型推理效率迎来新一轮跃升",
                "has_new_content": True,
                "overall_summary": (
                    "今日关注的科技信源集中聚焦于新一代大模型的推理优化与工程落地。"
                    "最新披露的技术细节显示，通过更高效的注意力机制与量化编译方案，"
                    "端到端推理吞吐量获得了显著提升，同时长上下文成本进一步下探。"
                    "对于开发者而言，这意味着在不增加硬件预算的前提下，可以将复杂多步骤代理工作流稳定部署到生产环境。"
                    "结合近一周的行业动向来看，竞争焦点正从单纯堆叠参数转向推理延迟、工具调用稳定性与低成本自动化运维，"
                    "预计短期内还会有一批面向轻量化部署的开源工具链陆续跟进。"
                ),
                "selected_articles": [
                    {
                        "title": "测试文章：新模型发布",
                        "source": "Example Source",
                        "url": "https://example.com/post-1",
                        "category": "AI模型",
                        "takeaway": "新一代模型推理速度翻倍，降低了自动化工作流部署门槛。",
                    }
                ],
                "memory_entry": "报道 Example Source 发布新一代高效推理模型，聚焦吞吐翻倍与低成本部署。",
            }
        raise AssertionError(f"意外的 JSON 调用: {system_prompt[:40]}")

    def complete_text(self, system_prompt: str, user_prompt: str, **kwargs) -> str:
        self.calls.append({"kind": "text", "system": system_prompt, "user": user_prompt})
        return (
            "```html\n"
            "<!DOCTYPE html>\n"
            '<html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            "<title>每日 AI 简报</title>"
            "<style>body{font-family:system-ui,-apple-system,sans-serif;max-width:740px;margin:0 auto;padding:24px;line-height:1.8;}"
            ".card{border:1px solid #e5e7eb;border-radius:12px;padding:18px;margin-top:16px;}</style>"
            "</head><body><main><header><h1>AI 模型推理效率迎来新一轮跃升</h1></header>"
            '<section class="card"><p>今日关注的科技信源集中聚焦于新一代大模型的推理优化与工程落地。'
            "最新披露的技术细节显示，通过更高效的注意力机制与量化编译方案，端到端推理吞吐量获得了显著提升。</p></section>"
            '<article class="card"><h2>测试文章：新模型发布</h2><p>新一代模型推理速度翻倍，降低了自动化工作流部署门槛。</p>'
            '<a href="https://example.com/post-1" target="_blank" rel="noopener noreferrer">阅读原文</a></article>'
            "<footer>Stateless AI Briefing</footer></main></body></html>\n"
            "```"
        )


class PipelineTests(unittest.TestCase):
    def test_memory_compression_pruning_and_token_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mem_path = Path(tmp) / "memory.json"
            store = MemoryStore(mem_path, max_entries=7, max_entry_chars=200, max_tokens=1500, max_seen_urls=5)

            # 连续写入 12 期超长摘要（每期 300 字）
            for day in range(1, 13):
                store.update_and_save(
                    date_str=f"2026-12-{day:02d}",
                    summary_text=f"第{day}期核心摘要：" + ("前沿技术进展与重要发布动态" * 30),
                    new_urls=[f"https://example.com/p/{day}?utm_source=rss#top"],
                    updated_iso=f"2026-12-{day:02d}T08:00:00+08:00",
                )

            reloaded = MemoryStore(mem_path, max_entries=7, max_entry_chars=200, max_tokens=1500, max_seen_urls=5)
            # 1. 严格保留最近 7 期，淘汰更早的 5 期
            self.assertEqual(len(reloaded.data["entries"]), 7)
            self.assertEqual(reloaded.data["entries"][0]["date"], "2026-12-06")
            self.assertEqual(reloaded.data["entries"][-1]["date"], "2026-12-12")
            # 2. 单期字数 <= 200
            for entry in reloaded.data["entries"]:
                self.assertLessEqual(len(entry["summary"]), 200)
            # 3. 拼入 Prompt 的记忆估算 Token <= 1500
            prompt_mem = reloaded.format_for_prompt()
            self.assertLessEqual(estimate_tokens(prompt_mem), 1500)
            # 4. seen_urls 规范化去重 + 数量上限
            self.assertEqual(len(reloaded.data["seen_urls"]), 5)
            self.assertTrue(reloaded.is_seen("https://example.com/p/12?ref=home"))
            self.assertFalse(reloaded.is_seen("https://example.com/p/1"))

            # 5. 验证极端情况下（如 max_entries=20）仍受 1500 Token 熔断保护
            big_path = Path(tmp) / "memory_big.json"
            big_store = MemoryStore(big_path, max_entries=20, max_entry_chars=200, max_tokens=1500)
            for day in range(1, 16):
                big_store.update_and_save(
                    date_str=f"2026-12-{day:02d}",
                    summary_text="甲" * 250,
                    new_urls=[],
                    updated_iso=f"2026-12-{day:02d}T08:00:00+08:00",
                )
            self.assertLessEqual(estimate_tokens(big_store.format_for_prompt()), 1500)
            self.assertLess(len(big_store.data["entries"]), 15)

    def test_canonicalize_url_and_truncate(self) -> None:
        self.assertEqual(
            canonicalize_url("HTTPS://Example.com/blog/post/?utm_source=x&id=2&fbclid=abc#sec"),
            "https://example.com/blog/post?id=2",
        )
        self.assertLessEqual(len(truncate_summary("甲" * 260, 200)), 200)

    def test_stateless_pipeline_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sources_path = root / "sources.json"
            sources_path.write_text(json.dumps({"sources": [{"name": "Example", "url": "https://example.com"}]}), encoding="utf-8")
            memory_path = root / "memory.json"
            archive_index_path = root / "archive_index.json"
            archive_dir = root / "archive"
            build_dir = root / "_build"
            report_path = root / "report.html"
            meta_path = root / ".run_meta.json"

            settings = Settings(
                openai_api_key="test-key",
                openai_base_url="https://api.example.com/v1",
                openai_model="gpt-4o-mini",
                openai_fast_model="gpt-4o-mini",
                sources_path=sources_path,
                memory_path=memory_path,
                archive_index_path=archive_index_path,
                archive_dir=archive_dir,
                build_dir=build_dir,
                report_path=report_path,
                run_meta_path=meta_path,
            )

            raw_marker = "RAW_LONG_ARTICLE_MARKER_SHOULD_NOT_LEAK_TO_STAGE_2_OR_3"
            fake_articles = [
                RawArticle(
                    title="New Model Release",
                    url="https://example.com/post-1",
                    source="Example Source",
                    published_at="2026-12-23",
                    clean_text=f"这是一篇很长的技术原文，包含 {raw_marker}，只在蒸馏阶段读取。",
                )
            ]
            fake_llm = FakeStatelessLLM()

            with patch("src.main.fetch_new_articles", return_value=fake_articles):
                meta = run_pipeline(settings, llm=fake_llm)

            # 1. 产出有效 HTML 且注入了往期归档入口、剥离了 ```html 围栏
            html = report_path.read_text(encoding="utf-8")
            self.assertTrue(html.startswith("<!DOCTYPE html>"))
            self.assertIn("</html>", html)
            self.assertNotIn("```", html)
            self.assertIn("./archive.html", html)
            self.assertIn(f"./archive/{meta['date']}.html", html)

            # 2. 生成每日独立归档页与全部往期目录页
            day_html = (build_dir / "day.html").read_text(encoding="utf-8")
            self.assertIn("../index.html", day_html)
            self.assertIn("../archive.html", day_html)
            archive_dir_html = (build_dir / "archive.html").read_text(encoding="utf-8")
            self.assertIn(f"./archive/{meta['date']}.html", archive_dir_html)
            self.assertIn("往期每日简报归档", archive_dir_html)

            # 3. 模拟当天第二次重跑（0 篇新文章）：不应覆盖当天已生成的正式简报
            archive_dir.mkdir(parents=True, exist_ok=True)
            (archive_dir / f"{meta['date']}.html").write_text("encrypted-today", encoding="utf-8")
            report_path.unlink()
            with patch("src.main.fetch_new_articles", return_value=[]):
                meta2 = run_pipeline(settings, llm=fake_llm)
            self.assertFalse(meta2["updated_today_page"])
            self.assertFalse(report_path.exists())

            # 4. 验证零上下文污染：原文仅出现在 Stage 1，绝不泄露给 Stage 2 和 Stage 3
            self.assertEqual(len(fake_llm.calls), 3)
            self.assertIn(raw_marker, fake_llm.calls[0]["user"])
            self.assertNotIn(raw_marker, fake_llm.calls[1]["user"])
            self.assertNotIn(raw_marker, fake_llm.calls[2]["user"])

            # 5. memory.json & archive_index.json 已写入并符合约束
            mem = json.loads(memory_path.read_text(encoding="utf-8"))
            self.assertEqual(len(mem["entries"]), 1)
            self.assertLessEqual(len(mem["entries"][0]["summary"]), 200)
            arch = json.loads(archive_index_path.read_text(encoding="utf-8"))
            self.assertEqual(arch["total"], 1)
            self.assertEqual(arch["items"][0]["file"], f"archive/{meta['date']}.html")
            self.assertEqual(meta["article_count"], 1)

    def test_bark_helpers(self) -> None:
        self.assertEqual(resolve_bark_endpoint("abc123", ""), "https://api.day.app/abc123")
        self.assertEqual(
            resolve_bark_endpoint("https://bark.myhost.com/mykey/"),
            "https://bark.myhost.com/mykey",
        )
        self.assertEqual(
            resolve_bark_endpoints("key1, key2\nhttps://bark.myhost.com/key3/ ; key1", ""),
            [
                "https://api.day.app/key1",
                "https://api.day.app/key2",
                "https://bark.myhost.com/key3",
            ],
        )
        ok_payload = build_payload(status="success", url="https://u.github.io/r/", now_ts=1700000000)
        self.assertEqual(ok_payload["url"], "https://u.github.io/r/?v=1700000000")
        err_payload = build_payload(status="failure", url="https://github.com/u/r/actions/runs/1", repo="u/r")
        self.assertEqual(err_payload["sound"], "alarm")
        self.assertIn("u/r", err_payload["title"])


if __name__ == "__main__":
    unittest.main()
