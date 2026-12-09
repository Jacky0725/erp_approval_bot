from contextlib import asynccontextmanager
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


@pytest.fixture
def local_web_client():
    from fastapi.testclient import TestClient
    import web_app

    with TestClient(web_app.app, base_url="http://localhost:8000", headers={
        "Origin": "http://localhost:8000", "X-Reagent-CSRF": web_app.security.csrf_token,
    }) as client:
        yield client


@pytest.fixture
def run_with_ticket(local_web_client):
    def run(data):
        prepared = local_web_client.post("/api/run/prepare", json=data)
        assert prepared.status_code == 200, prepared.text
        return local_web_client.post("/api/run", data={**data, "operation_ticket": prepared.json()["ticket"]})
    return run


@pytest.fixture(autouse=True)
def isolate_web_background_connections(monkeypatch):
    # HTTP tests must not start the operator's real scheduler or DingTalk client.
    import web_app
    # Unit tests must explicitly install fake credentials when testing clients.
    # A developer's .env must never turn a fixture into a paid model request.
    for name in ("LLM_API_KEY", "SILICONFLOW_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY",
                 "QIANFAN_API_KEY", "ARK_API_KEY", "MOONSHOT_API_KEY", "DINGTALK_CHAT_API_KEY"):
        monkeypatch.setenv(name, "")
    @asynccontextmanager
    async def no_background_services(app):
        yield
    monkeypatch.setattr(web_app.app.router, "lifespan_context", no_background_services)
