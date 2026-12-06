import pytest

import remarkable_news.db as db_module


@pytest.fixture
def database(monkeypatch, tmp_path):
    """A real, initialised SQLite database in a temporary directory."""
    monkeypatch.setattr(db_module, "DB_PATH", tmp_path / "news.db")
    db_module.init_db()
    return db_module


@pytest.fixture
def api(database, monkeypatch):
    """A FastAPI test client with no password configured (lifespan not started)."""
    from fastapi.testclient import TestClient

    from remarkable_news.main import app

    monkeypatch.delenv("APP_PASSWORD", raising=False)
    monkeypatch.delenv("APP_USERNAME", raising=False)
    return TestClient(app)
