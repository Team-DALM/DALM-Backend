import asyncio
from collections import Counter
from uuid import uuid4

from fastapi.testclient import TestClient

from app.api.dependencies import get_auth_service
from app.core.config import Settings
from app.core.rate_limits import RateLimiter, client_ip_limit
from app.main import create_app


class FakeDependency:
    async def ping(self):
        pass

    async def close(self):
        pass


class FakeRedis:
    def __init__(self):
        self.counts = Counter()

    def register_script(self, _script):
        async def increment(*, keys, args):
            (key,) = keys
            limit, window, mode = args
            if self.counts[key] == limit and mode == "observe":
                self.counts[key] += 1
                return -1
            if self.counts[key] >= limit:
                return window
            self.counts[key] += 1
            return 0

        return increment


def make_app(*, enforce_ip_rate_limits=False):
    dependency = FakeDependency()
    app = create_app(
        Settings(
            jwt_secret="test-secret-that-is-long-enough-for-rate-limits",
            enforce_ip_rate_limits=enforce_ip_rate_limits,
        ),
        database=dependency,
        cache=dependency,
        rate_limiter=RateLimiter(FakeRedis()),
    )
    app.dependency_overrides[get_auth_service] = lambda: None
    return app


def test_login_ip_limit_shares_providers_and_ignores_untrusted_header():
    app = make_app(enforce_ip_rate_limits=True)
    with TestClient(app, client=("8.8.8.8", 50000)) as client:
        for provider in ("apple", "kakao") * 15:
            assert client.post(f"/v1/auth/{provider}", json={}).status_code == 422
        response = client.post(
            "/v1/auth/apple", json={}, headers={"X-Forwarded-For": "1.1.1.1"}
        )
        assert response.status_code == 429
        assert response.headers["Retry-After"] == "60"
        assert response.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
        assert client.post("/v1/auth/refresh", json={}).status_code == 422

    with TestClient(app, client=("1.1.1.1", 50000)) as other_client:
        assert other_client.post("/v1/auth/apple", json={}).status_code == 422


def test_unresolved_proxy_uses_a_separate_aggregate_bucket():
    assert client_ip_limit("172.18.0.1", "login", 30) == ("proxy:login", "unresolved", 600)



def test_default_observes_shared_login_ip_without_blocking(caplog):
    with TestClient(make_app(), client=("8.8.8.8", 50000)) as client:
        for _ in range(40):
            assert client.post("/v1/auth/apple", json={}).status_code == 422
    assert caplog.messages.count("Observed rate limit exceeded for ip:login (limit=30, window=60s)") == 1


def test_refresh_limit_is_independent_per_authenticated_account():
    app = make_app()
    service = app.state.token_service
    first = asyncio.run(service.issue_pair(str(uuid4())))
    other = asyncio.run(service.issue_pair(str(uuid4())))

    with TestClient(app, client=("8.8.8.8", 50000)) as client:
        payload = {"refresh_token": first.refresh_token}
        for _ in range(30):
            response = client.post("/v1/auth/refresh", json=payload)
            assert response.status_code == 200
            payload = {"refresh_token": response.json()["data"]["refresh_token"]}

        assert client.post("/v1/auth/refresh", json=payload).status_code == 429
        assert client.post(
            "/v1/auth/refresh", json={"refresh_token": other.refresh_token}
        ).status_code == 200
