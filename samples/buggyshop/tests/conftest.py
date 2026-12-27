import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("STOCKROOM_DB", str(tmp_path / "test.db"))
    from stockroom.main import app

    with TestClient(app, follow_redirects=False) as c:
        yield c


@pytest.fixture
def sign_in(client):
    def go(role: str) -> TestClient:
        client.cookies.clear()
        r = client.post("/login", data={"email": f"{role}@stockroom.test", "password": f"Stockroom-{role}-1"})
        assert r.status_code == 303
        return client

    return go
