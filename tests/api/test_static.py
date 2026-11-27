from httpx import ASGITransport, AsyncClient

import platform_api.main as main


async def test_spa_fallback_serves_index(
    test_config, app_engine, session_factory, tmp_path, monkeypatch
):
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<html><body>spa</body></html>", encoding="utf-8")
    monkeypatch.setattr(main, "STATIC_DIR", static)
    # No Docker probe: this test only exercises SPA fallback routing.
    app = main.create_public_app(
        main.build_services(test_config, engine=app_engine, with_docker=False)
    )
    app.state.sessionmaker = session_factory

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://dsh.example.com"
    ) as http:
        assert (await http.get("/some/portal/route")).text == "<html><body>spa</body></html>"
        assert (await http.get("/admin/users")).text == "<html><body>spa</body></html>"
        # API, internal, and asset paths must 404 rather than fall through
        # to the SPA (including the bare prefixes).
        for path in ("/api/nope", "/api", "/internal/nope", "/internal", "/assets/nope.js"):
            response = await http.get(path)
            assert response.status_code == 404, path
            assert response.json()["error"]["code"] == "not_found"


async def test_no_spa_routes_without_a_build(client: AsyncClient):
    # The fixture app was created when no static build was present, so an
    # unknown path is a plain 404 instead of index.html.
    assert (await client.get("/some/portal/route")).status_code == 404
