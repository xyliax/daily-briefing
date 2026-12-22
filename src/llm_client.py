from __future__ import annotations

import json
import logging
import re
from typing import Any

from openai import BadRequestError, OpenAI

from src.config import Settings

logger = logging.getLogger(__name__)


def strip_code_fences(text: str) -> str:
    cleaned = text.strip()
    fence_match = re.match(
        r"^```(?:json|html)?\s*\n(.*?)\n```$",
        cleaned,
        re.DOTALL | re.IGNORECASE,
    )
    if fence_match:
        return fence_match.group(1).strip()
    return cleaned


def extract_json_object(raw: str) -> dict[str, Any]:
    cleaned = strip_code_fences(raw)
    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        data = json.loads(cleaned[start : end + 1])
        if isinstance(data, dict):
            return data
    raise ValueError(f"模型未返回合法 JSON 对象，原始输出片段：{cleaned[:300]}")


class StatelessLLMClient:
    """
    严格无状态 LLM 客户端：
    - 禁止跨天或跨步骤累加对话历史（不保存 self.messages / thread_id）
    - 每次请求只构造 [system, user] 全新消息列表，调用结束立即销毁
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = OpenAI(
            api_key=settings.openai_api_key,
            base_url=settings.openai_base_url,
            timeout=120.0,
            max_retries=2,
        )

    def complete_text(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        model: str | None = None,
        temperature: float = 0.3,
        max_tokens: int = 4096,
    ) -> str:
        target_model = model or self._settings.openai_model
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        resp = self._client.chat.completions.create(
            model=target_model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        content = resp.choices[0].message.content
        if not content or not content.strip():
            raise RuntimeError(f"模型 {target_model} 返回空内容")
        return content.strip()

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 2048,
    ) -> dict[str, Any]:
        target_model = model or self._settings.openai_model
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        try:
            resp = self._client.chat.completions.create(
                model=target_model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format={"type": "json_object"},
            )
        except BadRequestError as exc:
            logger.warning("当前网关/模型不支持 response_format=json_object，降级重试: %s", exc)
            resp = self._client.chat.completions.create(
                model=target_model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
            )

        content = resp.choices[0].message.content or ""
        try:
            return extract_json_object(content)
        except Exception as first_err:
            logger.warning("首次 JSON 解析失败，触发一次无状态格式修复重试: %s", first_err)
            retry_content = self.complete_text(
                system_prompt="你是严格的 JSON 修复器。只输出合法的 JSON 对象，不要包含任何解释或 Markdown 标记。",
                user_prompt=f"请将以下内容修复为严格合法的 JSON 对象：\n\n{content[:3000]}",
                model=self._settings.openai_fast_model,
                temperature=0.0,
                max_tokens=max_tokens,
            )
            return extract_json_object(retry_content)
