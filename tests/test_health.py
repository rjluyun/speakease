"""GET /health is a liveness check and does not open the database."""

from fastapi.testclient import TestClient

from app import __version__
from app.main import app


def test_health_returns_ok() -> None:
    response = TestClient(app).get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


def test_health_does_not_use_the_database(monkeypatch) -> None:
    def explode(*_args, **_kwargs):
        raise AssertionError("database was touched")

    monkeypatch.setattr("app.db.get_engine", explode)
    response = TestClient(app).get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
