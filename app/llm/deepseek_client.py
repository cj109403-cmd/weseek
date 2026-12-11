"""DeepSeek 官方 API 客户端（Flash / Pro / Vision / Web Tools / ASR）。

严格基于 M0/M1 联网实测的最新官方接口规范（https://api.deepseek.com）：
1. 当前官方模型：deepseek-flash（DeepSeek-V4.1-Flash）与 deepseek-v4-pro（DeepSeek-V4-Pro）；
2. Vision：仅 deepseek-flash 原生支持 image_url（且仅允许在 user 消息中）；deepseek-v4-pro 不支持图片输入；
3. 内置联网工具：deepseek_web_search / deepseek_read_url 为 deepseek-flash 服务端内置工具；
   当同时需要 Pro 深度推理与联网（或含图）时，走「Flash 视觉转述 / 联网检索整理 → Pro 深度回答」链路；
4. ASR：独立端点 POST https://api.deepseek.com/v1/tools/asr（multipart/form-data，字段 file，支持 WAV/Ogg Opus，<= 8 MiB / <= 120s）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.budget import (
    BudgetGuard,
    calculate_asr_cost_cny,
    calculate_llm_cost_cny,
)

logger = logging.getLogger(__name__)
MAX_ASR_FILE_BYTES = 8 * 1024 * 1024  # 8 MiB
_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


@dataclass(frozen=True)
class LLMResponse:
    content: str
    model: str
    prompt_tokens: int
    cache_hit_tokens: int
    completion_tokens: int
    cost_cny: float
    reasoning_content: str = ""
    finish_reason: str = "stop"


@dataclass(frozen=True)
class ASRResponse:
    text: str
    duration_ms: int
    request_id: str
    cost_cny: float


def _has_image_content(messages: list[dict[str, Any]]) -> bool:
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "image_url":
                    return True
    return False


def _normalize_chat_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """规范化对话消息角色序列，满足 DeepSeek（尤其是开 deepseek_web_search 时）的严格交替要求：
    1. 保留开头全部 system 消息；
    2. 丢弃首个非 system 之前的孤立 assistant 消息（避免 "an assistant message must follow a user message" 400）；
    3. 合并相邻同角色消息（如多条拆句/文件回执导致的连续 assistant），确保严格 user/assistant 交替。
    """
    system_msgs: list[dict[str, Any]] = []
    conv_msgs: list[dict[str, Any]] = []

    for msg in messages:
        role = str(msg.get("role") or "").strip().lower()
        if role == "system" and not conv_msgs:
            system_msgs.append(msg)
            continue
        if role not in ("user", "assistant"):
            continue
        if not conv_msgs and role == "assistant":
            # 开头孤立的 assistant（滑动窗口截断或定时提醒）不能直接跟在 system 后
            continue

        content = msg.get("content")
        if conv_msgs and conv_msgs[-1]["role"] == role:
            prev_content = conv_msgs[-1]["content"]
            if isinstance(prev_content, str) and isinstance(content, str):
                conv_msgs[-1] = {
                    "role": role,
                    "content": f"{prev_content}\n{content}" if prev_content and content else (prev_content or content),
                }
            elif isinstance(prev_content, str) and isinstance(content, list):
                merged_blocks: list[dict[str, Any]] = []
                if prev_content.strip():
                    merged_blocks.append({"type": "text", "text": prev_content})
                merged_blocks.extend(content)
                conv_msgs[-1] = {"role": role, "content": merged_blocks}
            elif isinstance(prev_content, list) and isinstance(content, str):
                merged_blocks = list(prev_content)
                if content.strip():
                    merged_blocks.append({"type": "text", "text": content})
                conv_msgs[-1] = {"role": role, "content": merged_blocks}
            elif isinstance(prev_content, list) and isinstance(content, list):
                conv_msgs[-1] = {"role": role, "content": list(prev_content) + list(content)}
        else:
            conv_msgs.append({"role": role, "content": content})

    if not conv_msgs:
        conv_msgs.append({"role": "user", "content": "你好"})
    elif conv_msgs[-1]["role"] == "assistant":
        conv_msgs.append({"role": "user", "content": "请继续。"})

    return system_msgs + conv_msgs


def _extract_usage(data: dict[str, Any]) -> tuple[int, int, int]:
    usage = data.get("usage") or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    # DeepSeek 兼容返回 prompt_cache_hit_tokens 或 OpenAI 标准 prompt_tokens_details.cached_tokens
    cache_hit = usage.get("prompt_cache_hit_tokens")
    if cache_hit is None:
        details = usage.get("prompt_tokens_details") or {}
        cache_hit = details.get("cached_tokens", 0)
    return prompt_tokens, int(cache_hit or 0), completion_tokens


def build_image_data_url(image_bytes: bytes, mime_type: str = "image/jpeg") -> str:
    b64 = base64.b64encode(image_bytes).decode("ascii")
    return f"data:{mime_type};base64,{b64}"


class DeepSeekClient:
    """DeepSeek 官方 API 异步客户端（集成 BudgetGuard 费用预留与精确结算）。"""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://api.deepseek.com",
        flash_model: str = "deepseek-flash",
        pro_model: str = "deepseek-v4-pro",
        asr_url: str = "https://api.deepseek.com/v1/tools/asr",
        budget_guard: BudgetGuard | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout_sec: float | None = None,
        flash_timeout_sec: float = 45.0,
        pro_timeout_sec: float = 120.0,
        retry_delays: tuple[float, ...] = (1.0, 3.0),
    ) -> None:
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.flash_model = flash_model
        self.pro_model = pro_model
        self.asr_url = asr_url
        self.budget_guard = budget_guard
        self._external_http_client = http_client
        self._owned_http_client: httpx.AsyncClient | None = None
        self.flash_timeout_sec = float(timeout_sec if timeout_sec is not None else flash_timeout_sec)
        self.pro_timeout_sec = float(timeout_sec if timeout_sec is not None else pro_timeout_sec)
        self.timeout_sec = self.flash_timeout_sec
        self.retry_delays = tuple(retry_delays)

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._external_http_client is not None:
            return self._external_http_client
        if self._owned_http_client is None or self._owned_http_client.is_closed:
            self._owned_http_client = httpx.AsyncClient(
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return self._owned_http_client

    async def aclose(self) -> None:
        """优雅关闭共享 httpx.AsyncClient 连接池（由 lifespan finally 调用）。"""
        if self._owned_http_client is not None and not self._owned_http_client.is_closed:
            await self._owned_http_client.aclose()
            self._owned_http_client = None

    def _auth_headers(self) -> dict[str, str]:
        if not self.api_key:
            raise ValueError("未配置 DEEPSEEK_API_KEY")
        return {"Authorization": f"Bearer {self.api_key}"}

    @staticmethod
    def _parse_retry_after(resp: httpx.Response, default_delay: float) -> float:
        raw = resp.headers.get("Retry-After")
        if raw is not None:
            try:
                val = float(raw.strip())
                if val >= 0:
                    return min(30.0, val)
            except ValueError:
                pass
        return default_delay

    async def _post_with_retry(
        self,
        url: str,
        *,
        headers: dict[str, str],
        timeout_sec: float,
        json_payload: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        client = self._get_http_client()
        max_attempts = 1 + len(self.retry_delays)
        last_exc: Exception | None = None

        for attempt in range(max_attempts):
            try:
                if json_payload is not None:
                    resp = await client.post(
                        url, headers=headers, json=json_payload, timeout=timeout_sec
                    )
                else:
                    resp = await client.post(
                        url, headers=headers, files=files, timeout=timeout_sec
                    )
                if resp.status_code in _RETRYABLE_STATUS_CODES or 500 <= resp.status_code < 600:
                    if attempt < len(self.retry_delays):
                        delay = self._parse_retry_after(resp, self.retry_delays[attempt])
                        logger.warning(
                            "DeepSeek HTTP %d，%.1fs 后重试 (%d/%d)",
                            resp.status_code,
                            delay,
                            attempt + 1,
                            len(self.retry_delays),
                        )
                        await asyncio.sleep(delay)
                        continue
                if resp.status_code >= 400:
                    logger.warning(
                        "DeepSeek HTTP %d 响应详情: %s",
                        resp.status_code,
                        resp.text[:500],
                    )
                resp.raise_for_status()
                return resp.json()
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_exc = exc
                if attempt < len(self.retry_delays):
                    delay = self.retry_delays[attempt]
                    logger.warning(
                        "DeepSeek 网络/超时异常 (%s)，%.1fs 后重试 (%d/%d)",
                        type(exc).__name__,
                        delay,
                        attempt + 1,
                        len(self.retry_delays),
                    )
                    await asyncio.sleep(delay)
                    continue
                raise

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("DeepSeek 请求重试耗尽")

    async def _post_json(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = {**self._auth_headers(), "Content-Type": "application/json"}
        return await self._post_with_retry(
            url,
            headers=headers,
            json_payload=payload,
            timeout_sec=timeout_sec if timeout_sec is not None else self.flash_timeout_sec,
        )

    async def chat_flash(
        self,
        messages: list[dict[str, Any]],
        *,
        session_id: str,
        temperature: float = 0.7,
        max_tokens: int = 1024,
        thinking: bool = False,
        enable_web_search: bool = False,
        enable_read_url: bool = False,
        json_mode: bool = False,
        estimated_cost_cny: float = 0.01,
    ) -> LLMResponse:
        """调用 deepseek-flash（支持 Vision、内置联网工具 deepseek_web_search / deepseek_read_url、JSON 模式）。"""
        normalized_messages = _normalize_chat_messages(messages)
        payload: dict[str, Any] = {
            "model": self.flash_model,
            "messages": normalized_messages,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if thinking:
            payload["thinking"] = {"type": "enabled"}
        else:
            payload["thinking"] = {"type": "disabled"}
            payload["temperature"] = temperature

        tools: list[dict[str, str]] = []
        if enable_web_search:
            tools.append({"type": "deepseek_web_search"})
        if enable_read_url:
            tools.append({"type": "deepseek_read_url"})
        if tools:
            payload["tools"] = tools

        if json_mode and not tools:
            payload["response_format"] = {"type": "json_object"}
        elif json_mode and tools:
            # DeepSeek 官方限制：deepseek_web_search / deepseek_read_url 仅支持 response_format=text，
            # 严禁与 json_object 同时传入（否则必返 HTTP 400）
            logger.debug("chat_flash 已启用内置联网工具，自动忽略 response_format=json_object 以避免 400")

        try:
            return await self._execute_chat(
                provider=self.flash_model,
                payload=payload,
                session_id=session_id,
                estimated_cost_cny=estimated_cost_cny,
                timeout_sec=self.flash_timeout_sec,
            )
        except httpx.HTTPStatusError as exc:
            if tools and exc.response is not None and exc.response.status_code == 400:
                logger.warning(
                    "chat_flash 联网工具请求返回 400，降级去除 tools 重试一次: %s",
                    exc.response.text[:300],
                )
                fallback_payload = dict(payload)
                fallback_payload.pop("tools", None)
                if json_mode:
                    fallback_payload["response_format"] = {"type": "json_object"}
                return await self._execute_chat(
                    provider=self.flash_model,
                    payload=fallback_payload,
                    session_id=session_id,
                    estimated_cost_cny=estimated_cost_cny,
                    timeout_sec=self.flash_timeout_sec,
                )
            raise

    async def chat_pro(
        self,
        messages: list[dict[str, Any]],
        *,
        session_id: str,
        temperature: float = 0.5,
        max_tokens: int = 4096,
        thinking: bool = True,
        estimated_cost_cny: float = 0.05,
    ) -> LLMResponse:
        """调用 deepseek-v4-pro（仅接受纯文本消息；图片与联网请先经 Flash 预处理再交 Pro）。"""
        if _has_image_content(messages):
            raise ValueError(
                "deepseek-v4-pro 不支持直接输入图片，请先通过 describe_images_for_pro 由 Flash 提取视觉描述后再交 Pro"
            )

        # R3-4 (P1-6)：Pro 开思考时 max_tokens 至少 4096，防止思考 token 吃满导致正文截断或为空
        effective_max_tokens = max(4096, int(max_tokens)) if thinking else int(max_tokens)
        normalized_messages = _normalize_chat_messages(messages)
        payload: dict[str, Any] = {
            "model": self.pro_model,
            "messages": normalized_messages,
            "max_tokens": effective_max_tokens,
            "stream": False,
        }
        if thinking:
            payload["thinking"] = {"type": "enabled"}
        else:
            payload["thinking"] = {"type": "disabled"}
            payload["temperature"] = temperature

        return await self._execute_chat(
            provider=self.pro_model,
            payload=payload,
            session_id=session_id,
            estimated_cost_cny=estimated_cost_cny,
            timeout_sec=self.pro_timeout_sec,
        )

    async def describe_images_for_pro(
        self,
        image_data_urls: list[str],
        *,
        user_question: str,
        session_id: str,
    ) -> LLMResponse:
        """由 deepseek-flash 提取图片完整视觉细节文本，供后续 deepseek-v4-pro 推理使用。"""
        content_blocks: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    "请客观、完整地提取以下图片中的所有关键视觉信息（包括清晰可读的文字、数字、图表、商品/菜品/界面细节与场景），"
                    "直接输出给下游文本推理模型参考，不要猜测未出现的信息。\n"
                    f"用户当前问题：{user_question}"
                ),
            }
        ]
        for url in image_data_urls:
            content_blocks.append({"type": "image_url", "image_url": {"url": url}})

        return await self.chat_flash(
            messages=[{"role": "user", "content": content_blocks}],
            session_id=session_id,
            temperature=0.2,
            max_tokens=800,
            thinking=False,
            estimated_cost_cny=0.015,
        )

    async def search_and_summarize_for_pro(
        self,
        query: str,
        *,
        session_id: str,
        include_read_url: bool = True,
        search_guidelines: str | None = None,
    ) -> LLMResponse:
        """「Flash 联网检索整理 → Pro 深度回答」的第一阶段：由 Flash 按高质量搜索规范联网搜集权威事实摘要。"""
        sys_content = (search_guidelines or "").strip() or (
            "你是高质量联网情报整理员。请务必调用内置工具（deepseek_web_search / deepseek_read_url）检索最新真实信息，"
            "并严格遵守以下分类检索规范：\n"
            "1. 转发/引用网页链接（含 http/https）：务必先用 deepseek_read_url 读透网页正文再提炼要点与真伪线索。\n"
            "2. 吃喝探店/本地美食/奶茶测评：检索词带上近期年份与真实口碑关键词（如小红书/大众点评真实评价/避雷）；"
            "明确避开绿茶、外婆家、云海肴、南京大牌档等放哪都一样的商场老连锁，优先挑近一两年口碑稳的具体馆子或新品，"
            "查清大致位置/距离、必点菜/具体口味、人均与真实排队或避雷点。\n"
            "3. 升学/志愿/招生/医保社保政策：强制锚定具体年份与省份/城市，优先查省教育考试院、院校官网或官方通知；"
            "若当年最新细则尚未公布必须明确注明，严禁拿往年分数线或旧政策充数。\n"
            "4. 考试学习资料（如六级真题/翻译/作文）：若公开原版文件都在网盘或付费墙后，绝不只说没搜到，"
            "自动转向检索公开考纲、高频考点、近期真题方向与题型解析，为下游整理高质量练习和 Word 文档提供扎实素材。\n"
            "输出精炼、客观、带关键数据/店名/位置/人均/年份/地区/来源信息的中文事实摘要（不超过 1000 字），供下游 Pro 模型深度分析使用。"
        )
        messages = [
            {"role": "system", "content": sys_content},
            {"role": "user", "content": query},
        ]
        return await self.chat_flash(
            messages=messages,
            session_id=session_id,
            temperature=0.2,
            max_tokens=1100,
            thinking=False,
            enable_web_search=True,
            enable_read_url=include_read_url,
            estimated_cost_cny=0.025,
        )

    async def chat_pro_with_preprocess(
        self,
        messages: list[dict[str, Any]],
        *,
        session_id: str,
        image_data_urls: list[str] | None = None,
        search_query: str | None = None,
        search_guidelines: str | None = None,
        thinking: bool = True,
        max_tokens: int = 4096,
    ) -> LLMResponse:
        """Pro 深度回答统一入口：按需先执行 Flash 视觉转述和/或 Flash 联网整理，再交 Pro 推理。"""
        enriched = list(messages)
        supplementary_notes: list[str] = []

        if image_data_urls:
            last_user_text = ""
            for msg in reversed(enriched):
                if msg.get("role") == "user" and isinstance(msg.get("content"), str):
                    last_user_text = msg["content"]
                    break
            vision_resp = await self.describe_images_for_pro(
                image_data_urls,
                user_question=last_user_text,
                session_id=session_id,
            )
            supplementary_notes.append(f"【图片视觉提取结果】\n{vision_resp.content}")

        if search_query and search_query.strip():
            web_resp = await self.search_and_summarize_for_pro(
                search_query.strip(),
                session_id=session_id,
                include_read_url=True,
                search_guidelines=search_guidelines,
            )
            supplementary_notes.append(f"【联网实时检索摘要】\n{web_resp.content}")

        if supplementary_notes:
            enriched.append(
                {
                    "role": "system",
                    "content": "\n\n".join(supplementary_notes),
                }
            )

        return await self.chat_pro(
            messages=enriched,
            session_id=session_id,
            thinking=thinking,
            max_tokens=max_tokens,
        )

    async def _execute_chat(
        self,
        *,
        provider: str,
        payload: dict[str, Any],
        session_id: str,
        estimated_cost_cny: float,
        timeout_sec: float | None = None,
    ) -> LLMResponse:
        reservation = None
        if self.budget_guard is not None:
            reservation = await self.budget_guard.reserve(
                session_id=session_id,
                provider=provider,
                estimated_cost_cny=estimated_cost_cny,
            )

        try:
            data = await self._post_json("/chat/completions", payload, timeout_sec=timeout_sec)
            choices = data.get("choices") or []
            if not choices:
                raise ValueError(f"DeepSeek 返回空 choices: {json.dumps(data, ensure_ascii=False)[:300]}")
            msg = choices[0].get("message") or {}
            content = str(msg.get("content") or "")
            reasoning = str(msg.get("reasoning_content") or "")
            finish_reason = str(choices[0].get("finish_reason") or "stop")
            prompt_tokens, cache_hit_tokens, completion_tokens = _extract_usage(data)

            if self.budget_guard is not None:
                cost = await self.budget_guard.settle(
                    reservation,
                    session_id=session_id,
                    provider=provider,
                    prompt_tokens=prompt_tokens,
                    cache_hit_tokens=cache_hit_tokens,
                    completion_tokens=completion_tokens,
                )
            else:
                cost = calculate_llm_cost_cny(
                    provider=provider,
                    prompt_tokens=prompt_tokens,
                    cache_hit_tokens=cache_hit_tokens,
                    completion_tokens=completion_tokens,
                )

            return LLMResponse(
                content=content,
                model=str(data.get("model") or provider),
                prompt_tokens=prompt_tokens,
                cache_hit_tokens=cache_hit_tokens,
                completion_tokens=completion_tokens,
                cost_cny=cost,
                reasoning_content=reasoning,
                finish_reason=finish_reason,
            )
        except Exception:
            if self.budget_guard is not None:
                await self.budget_guard.release(reservation)
            raise

    async def transcribe_asr(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "voice.ogg",
        session_id: str,
        content_type: str = "audio/ogg",
    ) -> ASRResponse:
        """调用 DeepSeek 独立 ASR 接口（POST /v1/tools/asr，支持 16-bit PCM WAV / Ogg Opus）。"""
        if not audio_bytes:
            raise ValueError("音频内容为空")
        if len(audio_bytes) > MAX_ASR_FILE_BYTES:
            raise ValueError(f"音频大小超过 DeepSeek ASR 8 MiB 限制: {len(audio_bytes)} bytes")

        reservation = None
        if self.budget_guard is not None:
            reservation = await self.budget_guard.reserve(
                session_id=session_id,
                provider="deepseek-asr",
                estimated_cost_cny=0.01,
            )

        try:
            headers = self._auth_headers()
            files = {"file": (filename, audio_bytes, content_type)}
            data = await self._post_with_retry(
                self.asr_url,
                headers=headers,
                files=files,
                timeout_sec=self.flash_timeout_sec,
            )

            text = str(data.get("text") or "").strip()
            duration_ms = int(data.get("duration_ms") or 0)
            request_id = str(data.get("request_id") or "")
            cost = calculate_asr_cost_cny(duration_ms)

            if self.budget_guard is not None:
                await self.budget_guard.settle(
                    reservation,
                    session_id=session_id,
                    provider="deepseek-asr",
                    actual_cost_cny=cost,
                )

            return ASRResponse(
                text=text,
                duration_ms=duration_ms,
                request_id=request_id,
                cost_cny=cost,
            )
        except Exception:
            if self.budget_guard is not None:
                await self.budget_guard.release(reservation)
            raise
