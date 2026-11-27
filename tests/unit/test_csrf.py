from fastapi import FastAPI
from fastapi.testclient import TestClient

from platform_api.security.csrf import CSRFMiddleware
from platform_core.errors import ApiError


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(CSRFMiddleware, public_authority="https://dsh.example.com")

    @app.post("/api/mutate")
    def mutate() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/api/auth/login")
    def login() -> dict[str, bool]:
        return {"ok": True}

    @app.exception_handler(ApiError)
    def handler(_request, exc: ApiError):
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code}})

    return app


def test_mutation_without_tokens_is_rejected():
    client = TestClient(_app())
    response = client.post("/api/mutate")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "csrf_failed"


def test_mutation_with_matching_double_submit_passes():
    client = TestClient(_app(), cookies={"dshp_csrf": "abc"})
    response = client.post("/api/mutate", headers={"X-CSRF-Token": "abc"})
    assert response.status_code == 200


def test_login_is_exempt():
    client = TestClient(_app())
    assert client.post("/api/auth/login").status_code == 200


def test_cross_origin_mutation_is_rejected():
    client = TestClient(_app(), cookies={"dshp_csrf": "abc"})
    response = client.post(
        "/api/mutate",
        headers={"X-CSRF-Token": "abc", "Origin": "https://evil.example.com"},
    )
    assert response.status_code == 403


def test_non_ascii_tokens_are_compared_not_crashing():
    # httpx refuses non-ASCII header values, so send the raw bytes a hostile
    # client would send. Starlette decodes headers as latin-1, producing str
    # values that hmac.compare_digest raises on unless they are encoded first.
    client = TestClient(_app())

    mismatched = client.post(
        "/api/mutate",
        headers={b"cookie": b"dshp_csrf=caf\xe9", b"x-csrf-token": b"caf\xe8"},
    )
    assert mismatched.status_code == 403
    assert mismatched.json()["error"]["code"] == "csrf_failed"

    matching = client.post(
        "/api/mutate",
        headers={b"cookie": b"dshp_csrf=caf\xe9", b"x-csrf-token": b"caf\xe9"},
    )
    assert matching.status_code == 200


def test_a_foreign_referer_is_rejected_when_origin_is_absent():
    client = TestClient(_app(), cookies={"dshp_csrf": "abc"})
    response = client.post(
        "/api/mutate",
        headers={"X-CSRF-Token": "abc", "Referer": "https://evil.example.com/x"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "csrf_origin_mismatch"


def test_a_same_origin_referer_is_accepted():
    client = TestClient(_app(), cookies={"dshp_csrf": "abc"})
    response = client.post(
        "/api/mutate",
        headers={"X-CSRF-Token": "abc", "Referer": "https://dsh.example.com/admin/users"},
    )
    assert response.status_code == 200
