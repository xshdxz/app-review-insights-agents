"""检索器：FTS5 BM25 为主，可选 embedding 混合；默认排除社交舆情语料。"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

if TYPE_CHECKING:
    from app_review_insights.storage.agent_repository import AgentRepository

logger = logging.getLogger("ari-rag")
_REVIEW_PLATFORMS = {"app-store", "google-play"}


def round_robin_merge(
    buckets: Sequence[Sequence[RetrievedChunk]],
    top_k: int,
) -> list[RetrievedChunk]:
    """按名次轮转合并多路/多 App 检索结果并按 review_id 去重。"""
    if not buckets or top_k <= 0:
        return []
    merged: list[RetrievedChunk] = []
    seen: set[str] = set()
    max_len = max((len(bucket) for bucket in buckets), default=0)
    for rank in range(max_len):
        for bucket in buckets:
            if rank >= len(bucket):
                continue
            chunk = bucket[rank]
            if chunk.review_id in seen:
                continue
            seen.add(chunk.review_id)
            merged.append(chunk)
            if len(merged) >= top_k:
                return merged
    return merged


class RetrievedChunk(BaseModel):
    review_id: str
    app_id: str
    content: str
    # 检索分：纯 FTS 模式为原始 -bm25（越大越相关，可为负）；
    # 混合模式为 min-max 归一化到 [0,1] 后的加权分 0.6*fts + 0.4*vector，恒非负。
    score: float
    platform: str
    source: str
    storefront: str = "us"


class CorpusRetriever:
    def __init__(
        self,
        agent_repository: AgentRepository,
        embedding_store: Any | None = None,
        include_social: bool = False,
    ):
        self.agent_repository = agent_repository
        self.embedding_store = embedding_store
        self.include_social = include_social

    def _platforms(self) -> set[str] | None:
        return None if self.include_social else _REVIEW_PLATFORMS

    def search(
        self,
        query: str,
        app_ids: list[str] | None = None,
        top_k: int = 10,
    ) -> list[RetrievedChunk]:
        top_k = max(1, min(top_k, 100))
        fts_hits = self.agent_repository.search_corpus(
            query,
            app_ids=app_ids,
            limit=top_k * 3,
            platforms=self._platforms(),
        )
        chunks = [
            RetrievedChunk(
                review_id=hit["review_id"],
                app_id=hit["app_id"],
                content=hit["content"],
                score=float(hit["score"]),
                platform=hit.get("platform") or "app-store",
                source=hit.get("source") or "",
                storefront=hit.get("storefront") or "us",
            )
            for hit in fts_hits
        ]
        chunks = [chunk for chunk in chunks if self._allowed_platform(chunk.platform)]
        if not chunks and self.embedding_store is None:
            return []
        return self._rank(query, chunks, app_ids, top_k)

    def search_many(
        self,
        query: str,
        app_ids: list[str],
        top_k: int = 10,
    ) -> list[RetrievedChunk]:
        """跨 App：每个 App 独立取 top，再按名次轮转合并去重（避免单 App 归一化分挤占代表性）。"""
        top_k = max(1, min(top_k, 100))
        if not app_ids:
            return []
        buckets = [self.search(query, app_ids=[app_id], top_k=top_k) for app_id in app_ids]
        return round_robin_merge(buckets, top_k)

    def _allowed_platform(self, platform: str) -> bool:
        if self.include_social:
            return True
        return platform in _REVIEW_PLATFORMS

    def _rank(
        self,
        query: str,
        chunks: list[RetrievedChunk],
        app_ids: list[str] | None,
        top_k: int,
    ) -> list[RetrievedChunk]:
        # search_corpus 已将 -bm25 归一化到 [0,1]，可直接排序。
        if self.embedding_store is None:
            return sorted(chunks, key=lambda chunk: chunk.score, reverse=True)[:top_k]
        # 混合排序：FTS 分（已是 [0,1]）与 cosine [0,1] 加权融合。
        try:
            query_vector = self.embedding_store.embed_texts([query])[0]
            hits = self.agent_repository.search_embeddings(
                query_vector,
                app_ids=app_ids,
                limit=top_k * 3,
                platforms=self._platforms(),
            )
        except Exception as exc:  # noqa: BLE001 - embedding 故障降级为纯 FTS
            logger.warning("向量检索失败，已降级为纯 FTS5 排序：%s", exc)
            return sorted(chunks, key=lambda chunk: chunk.score, reverse=True)[:top_k]
        by_id = {hit["review_id"]: float(hit["score"]) for hit in hits}
        # **两路召回**：只有向量那一路找到的评论也要进来（FTS 分为 0，靠向量分竞争）。
        # 此前只对 FTS 已召回的候选重排，那样的「混合」**结构上不可能提升召回**——
        # 向量只能改动 FTS 命中的顺序（D-19，2026-09-20 造检索评测时顺藤摸出来的）。
        seen = {chunk.review_id for chunk in chunks}
        merged = list(chunks)
        for hit in hits:
            review_id = hit["review_id"]
            if review_id in seen:
                continue
            platform = hit.get("platform") or "app-store"
            if not self._allowed_platform(platform):
                # 侧门也要守：向量那一路补进来的候选同样得过平台过滤
                continue
            seen.add(review_id)
            merged.append(
                RetrievedChunk(
                    review_id=review_id,
                    app_id=hit.get("app_id") or "",
                    content=hit.get("content") or "",
                    score=0.0,
                    platform=platform,
                    source=hit.get("source") or "",
                    storefront=hit.get("storefront") or "us",
                )
            )
        for chunk in merged:
            chunk.score = 0.6 * chunk.score + 0.4 * by_id.get(chunk.review_id, 0.0)
        return sorted(merged, key=lambda chunk: chunk.score, reverse=True)[:top_k]
