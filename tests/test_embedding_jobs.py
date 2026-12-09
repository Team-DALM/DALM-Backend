import asyncio
import math
from datetime import UTC, datetime
from uuid import uuid4

from app.ai_embedding_worker import EmbeddingJob, run_embedding_once
from app.ai_validation_worker import DownloadedImage
from app.embedding_jobs import AI_SCORER, _explanation, rank_for_match, score_embeddings
from app.match_ranking import FeatureScores
from app.photo_embeddings import EmbeddingCandidate, MockPhotoEmbeddingProvider, PhotoEmbeddingData


class FakeBackend:
    def __init__(self, job=None):
        self.job = job
        self.completed = None
        self.failed = None

    async def claim(self, worker_id):
        return self.job

    async def download(self, image_url):
        return DownloadedImage(b"image", "image/webp")

    async def complete(self, job_id, **values):
        self.completed = (job_id, values)

    async def fail(self, job_id, **values):
        self.failed = (job_id, values)


def test_embedding_worker_extracts_and_submits_result():
    job = EmbeddingJob(uuid4(), uuid4(), "https://storage/photo", 1)
    backend = FakeBackend(job)

    processed = asyncio.run(
        run_embedding_once(
            backend, MockPhotoEmbeddingProvider(dimensions=4), worker_id="embedding-1"
        )
    )

    assert processed is True
    assert backend.failed is None
    assert backend.completed[0] == job.job_id
    assert backend.completed[1]["worker_id"] == "embedding-1"


def test_identical_embeddings_produce_perfect_feature_scores():
    provider = MockPhotoEmbeddingProvider(dimensions=4)
    embedding = asyncio.run(provider.extract(b"same", content_type="image/webp"))

    scores = score_embeddings(embedding, embedding)

    assert all(math.isclose(value, 1) for value in scores.values())


def test_embedding_worker_returns_false_for_empty_queue():
    assert asyncio.run(
        run_embedding_once(FakeBackend(), MockPhotoEmbeddingProvider(), worker_id="worker")
    ) is False


def _ai_embedding(seed: int, noise: float = 0.0, base: PhotoEmbeddingData | None = None):
    import random

    rng = random.Random(seed)
    dims = AI_SCORER.config["encoder"]["dims"]

    def unit(values, positive):
        values = [abs(v) for v in values] if positive else values
        norm = math.sqrt(sum(v * v for v in values))
        return tuple(v / norm for v in values)

    vectors = {}
    for name, size in dims.items():
        positive = name in {"object_action", "mood"}
        if base is None:
            vectors[name] = unit([rng.gauss(0, 1) for _ in range(size)], positive)
        else:
            vectors[name] = unit(
                [v + noise * rng.gauss(0, 1) / math.sqrt(size) for v in getattr(base, name)], positive
            )
    return PhotoEmbeddingData(
        **vectors,
        labels={"scene": ["cafe", "evening"], "objects": ["coffee"], "mood": ["calm"]},
        model_name=AI_SCORER.config["encoder"]["name"],
        model_version="1.1.0",
    )


def _candidate(embedding):
    return EmbeddingCandidate(uuid4(), uuid4(), datetime.now(UTC), embedding)


def test_ai_embeddings_use_ai_scoring_and_threshold():
    source = _ai_embedding(0)
    similar = _candidate(_ai_embedding(1, noise=0.05, base=source))
    unrelated = _candidate(_ai_embedding(2))

    ranked = rank_for_match(source, [unrelated, similar])

    assert [photo_id for photo_id, _, _ in ranked] == [similar.photo_id]
    _, explanation, scores = ranked[0]
    assert explanation.startswith("두 사진") and explanation.endswith(".")
    assert set(scores) == {"scene", "object_action", "composition", "color", "mood", "overall"}
    assert AI_SCORER.is_match(scores["overall"])


def test_mock_embeddings_keep_existing_ranking():
    provider = MockPhotoEmbeddingProvider(dimensions=4)
    source = asyncio.run(provider.extract(b"same", content_type="image/webp"))
    same = _candidate(asyncio.run(provider.extract(b"same", content_type="image/webp")))

    ranked = rank_for_match(source, [same])

    assert [photo_id for photo_id, _, _ in ranked] == [same.photo_id]
    assert ranked[0][2]["overall"] == 1


def test_fallback_explanation_uses_correct_particles():
    scores = FeatureScores(scene=0.9, semantic=0.5, objects=0.1, composition=0.8, color=0.1, mood=0.1)
    assert _explanation(scores) == "장면과 구도가 닮은 순간이에요."
