"""阿里云百炼 Embedding 客户端（OpenAI 兼容接口 + 无 Key / 异常自动降级）。

严格遵守 安全与隔离红线 2C2G 红线：
- 严禁在本地加载任何深度学习或 Embedding 模型；
- 使用纯标准库 array('f') + math 实现二进制向量打包与余弦相似度计算，零 numpy/torch 内存开销；
- 当 BAILIAN_API_KEY 为空、鉴权失败（401/403）、网络超时或触发硬限预算时，
  静默返回 None，上层自动降级为 SQLite FTS5 + 短词 LIKE 检索，绝不阻塞主流程。
"""

from __future__ import annotations

import logging
import math
import time
from array import array

import httpx

from app.core.budget import BudgetGuard, BudgetHardLimitError
from app.ops.notifier import AlertNotifier

logger = logging.getLogger(__name__)

# 阿里云百炼 text-embedding-v4 / v3 单次批量上限为 10 行文本
BAILIAN_MAX_BATCH_SIZE = 10


def pack_embedding(vector: list[float] | array) -> bytes:
    """将浮点向量序列化为紧凑的 float32 二进制 BLOB（1024 维仅占 4 KiB）。"""
    arr = array("f", vector)
    return arr.tobytes()


def unpack_embedding(blob: bytes | None) -> array | None:
    """从 SQLite BLOB 还原 float32 向量数组。"""
    if not blob or len(blob) % 4 != 0:
        return None
    arr = array("f")
    arr.frombytes(blob)
    return arr


def cosine_similarity(vec_a: list[float] | array, vec_b: list[float] | array) -> float:
    """纯 Python 计算两个向量的余弦相似度（适配 2C2G 零重依赖约束）。"""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a, b in zip(vec_a, vec_b):
        dot += a * b
        norm_a += a * a
        norm_b += b * b
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


class BailianEmbeddingClient:
    """阿里云百炼 text-embedding-v4 / v3 OpenAI 兼容调用封装。"""

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1",
        model: str = "text-embedding-v4",
        dimensions: int = 1024,
        *,
        budget_guard: BudgetGuard | None = None,
        notifier: AlertNotifier | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout_sec: float = 10.0,
        degrade_alert_cooldown_sec: float = 3600.0,
    ) -> None:
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.dimensions = int(dimensions)
        self.budget_guard = budget_guard
        self.notifier = notifier
        self._http_client = http_client
        self.timeout_sec = timeout_sec
        self.degrade_alert_cooldown_sec = degrade_alert_cooldown_sec
        self._last_degrade_alert_ts: float = 0.0
        self.last_error: str | None = None

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    async def _notify_degraded(self, reason: str) -> None:
        self.last_error = reason
        logger.warning("百炼 Embedding 不可用，已自动降级为 FTS5 + 短词 LIKE：%s", reason)
        if self.notifier is None:
            return
        now = time.time()
        if now - self._last_degrade_alert_ts < self.degrade_alert_cooldown_sec:
            return
        self._last_degrade_alert_ts = now
        try:
            await self.notifier.emit(
                "embedding_degraded",
                f"百炼 Embedding 调用异常（{reason}），已自动降级为 SQLite FTS5 + 短词 LIKE 检索，主流程不受影响。",
                title="向量检索已自动降级为关键词检索",
            )
        except Exception:  # pragma: no cover
            pass

    async def embed_texts(
        self,
        texts: list[str],
        *,
        session_id: str = "system",
    ) -> list[list[float]] | None:
        """批量生成文本向量；未配置 Key 或发生任何异常时返回 None（触发优雅降级）。"""
        if not self.is_configured or not texts:
            return None

        cleaned = [t.strip() for t in texts]
        if any(not t for t in cleaned):
            return None

        all_vectors: list[list[float]] = []
        for start in range(0, len(cleaned), BAILIAN_MAX_BATCH_SIZE):
            chunk = cleaned[start : start + BAILIAN_MAX_BATCH_SIZE]
            chunk_vecs = await self._embed_chunk(chunk, session_id=session_id)
            if chunk_vecs is None:
                return None
            all_vectors.extend(chunk_vecs)

        self.last_error = None
        return all_vectors

    async def embed_one(
        self,
        text: str,
        *,
        session_id: str = "system",
    ) -> list[float] | None:
        """生成单条文本向量；失败或未配置 Key 时返回 None。"""
        result = await self.embed_texts([text], session_id=session_id)
        if not result:
            return None
        return result[0]

    async def _embed_chunk(
        self,
        chunk: list[str],
        *,
        session_id: str,
    ) -> list[list[float]] | None:
        reservation = None
        # 粗估输入 token（中文按约 1 字符 ≈ 1.5 token 计，极便宜）
        est_tokens = sum(max(8, int(len(t) * 1.5)) for t in chunk)
        est_cost = (est_tokens / 1_000_000.0) * 0.50

        if self.budget_guard is not None:
            try:
                reservation = await self.budget_guard.reserve(
                    session_id=session_id,
                    provider=self.model,
                    estimated_cost_cny=est_cost,
                )
            except BudgetHardLimitError:
                logger.info("预算硬限生效，跳过百炼 Embedding 并降级为本地检索")
                return None

        payload = {
            "model": self.model,
            "input": chunk,
            "dimensions": self.dimensions,
            "encoding_format": "float",
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        url = f"{self.base_url}/embeddings"

        try:
            if self._http_client is not None:
                resp = await self._http_client.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=self.timeout_sec,
                )
            else:
                async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
                    resp = await client.post(url, headers=headers, json=payload)

            if resp.status_code != 200:
                if self.budget_guard is not None:
                    await self.budget_guard.release(reservation)
                await self._notify_degraded(
                    f"HTTP {resp.status_code}: {resp.text[:200]}"
                )
                return None

            data = resp.json()
            items = data.get("data")
            if not isinstance(items, list) or len(items) != len(chunk):
                if self.budget_guard is not None:
                    await self.budget_guard.release(reservation)
                await self._notify_degraded("响应体 data 长度与请求不匹配")
                return None

            # 按 index 排序确保与输入顺序严格一致
            items_sorted = sorted(items, key=lambda x: int(x.get("index", 0)))
            vectors = [list(map(float, item["embedding"])) for item in items_sorted]

            usage = data.get("usage") or {}
            prompt_tokens = int(usage.get("prompt_tokens") or usage.get("total_tokens") or est_tokens)
            if self.budget_guard is not None:
                await self.budget_guard.settle(
                    reservation,
                    session_id=session_id,
                    provider=self.model,
                    prompt_tokens=prompt_tokens,
                    cache_hit_tokens=0,
                    completion_tokens=0,
                )
            return vectors
        except Exception as exc:
            if self.budget_guard is not None:
                await self.budget_guard.release(reservation)
            await self._notify_degraded(f"{type(exc).__name__}: {exc}")
            return None
