from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def resolve_bark_endpoint(raw_key: str, server_override: str | None = None) -> str:
    key = raw_key.strip().rstrip("/")
    if not key:
        raise ValueError("缺少环境变量 BARK_KEY")
    if key.startswith(("http://", "https://")):
        return key
    server = (server_override if server_override is not None else os.getenv("BARK_SERVER", "")).strip().rstrip("/")
    if not server:
        server = "https://api.day.app"
    return f"{server}/{key}"


def resolve_bark_endpoints(raw_keys: str, server_override: str | None = None) -> list[str]:
    """支持多个 Bark Key（使用逗号、中文逗号、分号或换行分隔），去重保序返回端点列表。"""
    parts = [p.strip() for p in re.split(r"[,，;\n]+", raw_keys or "") if p.strip()]
    if not parts:
        raise ValueError("缺少环境变量 BARK_KEY")
    endpoints: list[str] = []
    seen: set[str] = set()
    for part in parts:
        ep = resolve_bark_endpoint(part, server_override=server_override)
        if ep not in seen:
            endpoints.append(ep)
            seen.add(ep)
    return endpoints


def append_cache_buster(url: str, now_ts: int | None = None) -> str:
    if not url:
        return ""
    sep = "&" if "?" in url else "?"
    ts = now_ts if now_ts is not None else int(time.time())
    return f"{url}{sep}v={ts}"


def build_payload(
    *,
    status: str,
    url: str,
    meta_path: Path | None = None,
    repo: str = "",
    now_ts: int | None = None,
) -> dict:
    if status == "success":
        title = "📰 今日 AI 简报已生成"
        body = "点击查看今日加密简报网页"
        if meta_path and meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                count = meta.get("article_count", 0)
                headline = meta.get("headline") or title
                preview = meta.get("summary_preview") or body
                title = f"📰 {headline}"
                body = f"精选 {count} 篇｜{preview}" if count > 0 else preview
            except Exception:
                pass

        return {
            "title": title,
            "body": body,
            "group": "AI-Daily-Briefing",
            "level": "active",
            "url": append_cache_buster(url, now_ts=now_ts),
        }

    repo_label = f"（{repo}）" if repo else ""
    return {
        "title": f"⚠️ AI 简报自动任务执行失败{repo_label}",
        "body": "GitHub Actions 流水线在执行过程中报错，点击查看详细运行日志。",
        "group": "AI-Briefing-Alert",
        "level": "timeSensitive",
        "sound": "alarm",
        "url": url,
    }


def send_bark(endpoint: str, payload: dict) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw_body = resp.read().decode("utf-8", errors="replace")
        if resp.status != 200:
            raise RuntimeError(f"Bark HTTP 状态异常: {resp.status} - {raw_body}")
        parsed = json.loads(raw_body)
        if parsed.get("code") != 200:
            raise RuntimeError(f"Bark API 返回错误: {raw_body}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Send Bark push notification")
    parser.add_argument("--status", choices=["success", "failure"], required=True)
    parser.add_argument("--url", default="", help="点击推送后打开的链接")
    parser.add_argument("--meta", default=".run_meta.json", help="成功时读取的元信息文件")
    parser.add_argument("--repo", default="", help="GitHub 仓库名（用于失败告警提示）")
    parser.add_argument("--dry-run", action="store_true", help="仅打印请求载荷，不实际发送")
    args = parser.parse_args()

    raw_key = os.getenv("BARK_KEY", "").strip()
    if not raw_key and not args.dry_run:
        print("BARK_KEY 未配置，跳过 Bark 推送。", file=sys.stderr)
        return 1 if args.status == "success" else 0

    payload = build_payload(
        status=args.status,
        url=args.url,
        meta_path=Path(args.meta),
        repo=args.repo,
    )

    if args.dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    endpoints = resolve_bark_endpoints(raw_key)
    success_count = 0
    failed_count = 0
    for idx, endpoint in enumerate(endpoints, start=1):
        try:
            send_bark(endpoint, payload)
            success_count += 1
            print(f"Bark 推送成功 [{idx}/{len(endpoints)}] (status={args.status})")
        except (urllib.error.URLError, Exception) as exc:
            failed_count += 1
            print(f"Bark 推送失败 [{idx}/{len(endpoints)}]: {exc}", file=sys.stderr)

    if failed_count == 0:
        return 0
    # 失败告警阶段只要有任意一台设备收到即视为告警送达；成功推送阶段如有设备失败则报错提示排查
    if args.status == "failure" and success_count > 0:
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
