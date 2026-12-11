import time
from types import SimpleNamespace

import jwt
import pytest

from app.core.config import Settings
from app.core.security import ROLE_CLAIM, User

SIGNING_KEY = "test-signing-key-at-least-32-bytes-long!!"


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://user:pw@localhost:1/none",
        anthropic_api_key="test",
        voyage_api_key="test",
        jwt_signing_key=SIGNING_KEY,
        jwt_issuer="WMS.Practice.APIs",
        jwt_audience="WMS.Practice.Client",
        wms_api_base_url="http://wms.test/WarehouseAPI",
        ingestion_webhook_key="hook-secret",
        max_upload_mb=1,
    )


@pytest.fixture
def make_token(settings):
    def make(roles="Staff", *, key=SIGNING_KEY, expires_in=600, **overrides):
        claims = {
            "sub": "user-1",
            "employeeId": "E01",
            "iss": settings.jwt_issuer,
            "aud": settings.jwt_audience,
            "exp": int(time.time()) + expires_in,
            ROLE_CLAIM: roles,
            **overrides,
        }
        return jwt.encode(claims, key.encode("utf-8"), algorithm="HS256")

    return make


def user(*roles: str) -> User:
    return User(id="user-1", roles=frozenset(roles), token="raw-token")


def text_block(text: str):
    return SimpleNamespace(type="text", text=text)


def tool_use(name: str, tool_input: dict, block_id: str = "t1"):
    return SimpleNamespace(type="tool_use", id=block_id, name=name, input=tool_input)


def reply(*blocks, stop_reason="end_turn", citations=()):
    return SimpleNamespace(
        content=list(blocks),
        stop_reason=stop_reason,
        citations=list(citations),
        usage=SimpleNamespace(
            input_tokens=10,
            output_tokens=5,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=2,
        ),
    )


class FakeStream:
    def __init__(self, message):
        self.message = message

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def __aiter__(self):
        for block in self.message.content:
            if block.type == "text":
                yield SimpleNamespace(type="text", text=block.text)
        for citation in self.message.citations:
            yield SimpleNamespace(type="citation", citation=citation)

    async def get_final_message(self):
        return self.message


class FakeAnthropic:
    """Trả lần lượt các câu trả lời đã định; câu cuối được lặp lại."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests: list[dict] = []
        self.messages = self

    def stream(self, **request):
        self.requests.append(request)
        index = min(len(self.requests), len(self.replies)) - 1
        return FakeStream(self.replies[index])
