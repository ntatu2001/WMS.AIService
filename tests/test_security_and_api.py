import pytest
from fastapi import Depends, HTTPException
from fastapi.testclient import TestClient

from app.api.v1.chat import RateLimiter, build_messages
from app.core.security import decode_token, require_roles
from app.main import create_app


def test_accepts_backend_token(settings, make_token):
    user = decode_token(make_token(["Admin", "Manager"]), settings)
    assert user.id == "user-1"
    assert user.employee_id == "E01"
    assert user.roles == {"Admin", "Manager"}


def test_single_role_is_a_string_claim(settings, make_token):
    assert decode_token(make_token("Staff"), settings).roles == {"Staff"}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"key": "another-key-that-is-also-32-bytes-long"},
        {"expires_in": -120},
        {"iss": "someone-else"},
        {"aud": "someone-else"},
    ],
)
def test_rejects_bad_token(settings, make_token, kwargs):
    with pytest.raises(HTTPException) as error:
        decode_token(make_token(**kwargs), settings)
    assert error.value.status_code == 401


def _client(settings) -> TestClient:
    # No `with`: skipping the lifespan means no database or real API key is needed
    app = create_app(settings)

    @app.get("/admin-only", dependencies=[Depends(require_roles("Admin"))])
    def admin_only():
        return {}

    return TestClient(app)


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_role_dependency(settings, make_token):
    client = _client(settings)
    assert client.get("/admin-only").status_code == 401
    assert client.get("/admin-only", headers=_bearer("garbage")).status_code == 401
    assert client.get("/admin-only", headers=_bearer(make_token("Staff"))).status_code == 403
    assert client.get("/admin-only", headers=_bearer(make_token("Admin"))).status_code == 200


def test_ingestion_auth_and_validation(settings, make_token):
    client = _client(settings)
    url = "/api/v1/ingestion/documents"

    def upload(headers, name="a.txt", data=b"x"):
        return client.post(url, headers=headers, files={"file": (name, data)}).status_code

    assert upload({}) == 401
    assert upload({"X-Webhook-Key": "wrong"}) == 401
    assert upload(_bearer(make_token("Manager"))) == 403
    # Past authentication, it stops at the file check, before touching the database
    assert upload({"X-Webhook-Key": "hook-secret"}) == 415
    assert upload(_bearer(make_token("Admin"))) == 415
    assert upload({"X-Webhook-Key": "hook-secret"}, "a.md", b"x" * (1024 * 1024 + 1)) == 413
    assert upload({"X-Webhook-Key": "hook-secret"}, "a.md", b"") == 400


def test_empty_webhook_key_disables_webhook(settings):
    settings.ingestion_webhook_key = ""
    client = _client(settings)
    response = client.post(
        "/api/v1/ingestion/documents",
        headers={"X-Webhook-Key": ""},
        files={"file": ("a.md", b"x")},
    )
    assert response.status_code == 401


def test_chat_validates_message(settings, make_token):
    client = _client(settings)
    headers = _bearer(make_token())
    for message in ("", "   ", "a" * 2001):
        response = client.post("/api/v1/chat", headers=headers, json={"message": message})
        assert response.status_code == 422


def test_rate_limiter_window():
    limiter = RateLimiter(2)
    assert limiter.allow("u", now=0)
    assert limiter.allow("u", now=1)
    assert not limiter.allow("u", now=2)
    assert limiter.allow("other", now=2)
    assert limiter.allow("u", now=61)


def test_build_messages_starts_with_user_and_adds_date():
    from datetime import datetime

    history = [("assistant", "old"), ("user", "ask"), ("assistant", ""), ("assistant", "reply")]
    messages = build_messages(history, "new", datetime(2026, 12, 11))
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert "2026-12-11" in messages[-1]["content"][0]["text"]
    assert messages[-1]["content"][1]["text"] == "new"
