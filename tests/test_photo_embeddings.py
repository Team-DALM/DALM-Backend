import asyncio
import math
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.photo_embeddings import (
    MockPhotoEmbeddingProvider,
    PhotoEmbeddingData,
    build_candidate_query,
    extract_and_store_embedding,
)


class FakeStore:
    def __init__(self):
        self.saved = None

    async def save(self, photo_id, embedding):
        self.saved = (photo_id, embedding)


def test_mock_embedding_is_deterministic_normalized_and_stored():
    photo_id = uuid4()
    store = FakeStore()
    provider = MockPhotoEmbeddingProvider(dimensions=6)

    first = asyncio.run(
        extract_and_store_embedding(
            store,
            provider,
            photo_id=photo_id,
            image=b"same-image",
            content_type="image/webp",
        )
    )
    second = asyncio.run(provider.extract(b"same-image", content_type="image/webp"))

    assert first == second
    assert store.saved == (photo_id, first)
    assert first.model_name == "dalm-mock-embedding"
    assert all(len(vector) == 6 for vector in _vectors(first))
    assert all(
        math.isclose(math.sqrt(sum(value * value for value in vector)), 1, abs_tol=1e-7)
        for vector in _vectors(first)
    )


def test_embedding_contract_rejects_empty_or_non_finite_vectors():
    values = {
        "scene": (0.1,),
        "object_action": (0.2,),
        "composition": (0.3,),
        "color": (0.4,),
        "mood": (0.5,),
        "labels": {},
        "model_name": "model",
        "model_version": "1",
    }
    with pytest.raises(ValueError, match="empty"):
        PhotoEmbeddingData(**{**values, "scene": ()})
    with pytest.raises(ValueError, match="finite"):
        PhotoEmbeddingData(**{**values, "mood": (float("nan"),)})


def test_candidate_query_enforces_seven_day_active_unblocked_policy():
    query = build_candidate_query(
        uuid4(),
        uuid4(),
        source_embedding=_embedding(),
        now=datetime(2026, 9, 18, tzinfo=UTC),
        limit=25,
    )
    sql = _sql(query)

    assert "JOIN photo_embeddings" in sql
    assert "photos.status = 'SEARCHING'" in sql
    assert "photos.registered_at >= '2026-09-11" in sql
    assert "photos.search_expires_at > '2026-09-18" in sql
    assert "NOT (EXISTS" in sql
    assert "blocks.blocker_id" in sql
    assert "LIMIT 25" in sql


def test_candidate_query_takes_nearest_scene_vectors_of_same_model():
    query = build_candidate_query(
        uuid4(),
        uuid4(),
        source_embedding=_embedding(scene=(0.6, 0.8, 0.0), model_name="parallel-encoder"),
        now=datetime(2026, 9, 18, tzinfo=UTC),
        limit=50,
    )
    sql = _sql(query)
    order_by = sql.split("ORDER BY", 1)[1]

    # 등록순이 아니라 scene 코사인 거리가 가까운 순으로 자르고, 등록순은 동점일 때만 쓴다
    assert order_by.index("photo_embeddings.scene_vector <=>") < order_by.index(
        "photos.registered_at ASC"
    )
    assert "photo_embeddings.model_name = 'parallel-encoder'" in sql
    assert "vector_dims(photo_embeddings.scene_vector) = 3" in sql
    assert "LIMIT 50" in sql


def _embedding(*, scene=(0.1, 0.2), model_name="dalm-mock-embedding") -> PhotoEmbeddingData:
    return PhotoEmbeddingData(
        scene=scene,
        object_action=(0.2,),
        composition=(0.3,),
        color=(0.4,),
        mood=(0.5,),
        labels={},
        model_name=model_name,
        model_version="1",
    )


def _sql(query) -> str:
    # pgvector 값은 literal_binds로 그릴 수 없어 벡터는 바인드 파라미터로 남기고 나머지만 채운다
    compiled = query.compile(dialect=postgresql.dialect())
    sql = str(compiled)
    for name, value in compiled.params.items():
        if isinstance(value, str):
            sql = sql.replace(f"%({name})s", f"'{value}'")
        elif isinstance(value, datetime):
            sql = sql.replace(f"%({name})s", f"'{value.isoformat(sep=' ')}")
        elif isinstance(value, int):
            sql = sql.replace(f"%({name})s", str(value))
    return sql


def _vectors(embedding: PhotoEmbeddingData):
    return (
        embedding.scene,
        embedding.object_action,
        embedding.composition,
        embedding.color,
        embedding.mood,
    )
