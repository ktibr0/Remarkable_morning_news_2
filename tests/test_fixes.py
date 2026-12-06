"""Regression tests for the security and reliability fixes."""

import asyncio
import logging
import os
import time

import httpx
import pytest

import remarkable_news.delivery as delivery
import remarkable_news.pipeline as pipeline
from remarkable_news.db import utcnow

PNG = b"\x89PNG\r\n\x1a\n"


def add_feed(db, url="https://example.org/rss", name="Example"):
    with db.connect() as conn:
        return int(
            conn.execute(
                "INSERT INTO feeds(name, url, enabled, created_at) VALUES (?, ?, 1, ?)",
                (name, url, utcnow()),
            ).lastrowid
        )


# --- Authentication ---------------------------------------------------------


def test_api_requires_password_when_one_is_configured(api, monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "s3cret")
    assert api.get("/api/feeds").status_code == 401
    assert api.get("/api/feeds", auth=("admin", "wrong")).status_code == 401
    assert api.get("/api/feeds", auth=("admin", "s3cret")).status_code == 200


def test_unauthorised_response_asks_browser_for_basic_auth(api, monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "s3cret")
    response = api.get("/")
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Basic")


def test_health_check_stays_open_when_password_is_configured(api, monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "s3cret")
    assert api.get("/health").status_code == 200


def test_custom_username_is_honoured(api, monkeypatch):
    monkeypatch.setenv("APP_USERNAME", "graham")
    monkeypatch.setenv("APP_PASSWORD", "s3cret")
    assert api.get("/api/feeds", auth=("admin", "s3cret")).status_code == 401
    assert api.get("/api/feeds", auth=("graham", "s3cret")).status_code == 200


# --- Private network (SSRF) guard ------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://localhost:8000/api/settings",
        "http://10.1.2.3/feed",
        "http://192.168.1.10/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://gotenberg:3000/",  # unresolvable here, so refused
    ],
)
def test_private_and_unresolvable_addresses_are_refused(url, monkeypatch):
    from remarkable_news.netguard import BlockedURL, check_url

    monkeypatch.delenv("APP_ALLOW_PRIVATE_URLS", raising=False)
    with pytest.raises(BlockedURL):
        asyncio.run(check_url(url))


def test_public_address_is_allowed(monkeypatch):
    from remarkable_news.netguard import check_url

    monkeypatch.delenv("APP_ALLOW_PRIVATE_URLS", raising=False)
    asyncio.run(check_url("https://93.184.215.14/feed.xml"))


def test_private_addresses_can_be_allowed_explicitly(monkeypatch):
    from remarkable_news.netguard import check_url

    monkeypatch.setenv("APP_ALLOW_PRIVATE_URLS", "true")
    asyncio.run(check_url("http://192.168.1.10/rss"))


def test_redirect_to_private_address_is_refused(monkeypatch):
    from remarkable_news.netguard import BlockedURL, guarded_client

    monkeypatch.delenv("APP_ALLOW_PRIVATE_URLS", raising=False)

    def handler(request):
        if request.url.host == "93.184.215.14":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/secret"})
        return httpx.Response(200, text="internal data")

    async def fetch():
        async with guarded_client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
            await client.get("http://93.184.215.14/article")

    with pytest.raises(BlockedURL):
        asyncio.run(fetch())


def test_article_fetch_uses_the_guard(database, monkeypatch):
    from remarkable_news.fetcher import collect

    monkeypatch.delenv("APP_ALLOW_PRIVATE_URLS", raising=False)
    feed_id = add_feed(database, url="http://127.0.0.1:8000/api/settings")
    asyncio.run(collect(run_id=None))
    with database.connect() as conn:
        error = conn.execute("SELECT last_error FROM feeds WHERE id=?", (feed_id,)).fetchone()[0]
    assert "BlockedURL" in error


# --- Image download limits and cache ---------------------------------------


def _image_client(chunks_sent, chunk_count=10, chunk_size=1000, headers=None):
    class CountingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for index in range(chunk_count):
                chunks_sent.append(index)
                yield (PNG if index == 0 else b"") + b"x" * chunk_size

    def handler(request):
        return httpx.Response(200, headers=headers or {}, stream=CountingStream())

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_oversized_image_download_is_abandoned_early(monkeypatch, tmp_path):
    monkeypatch.setattr(delivery, "IMAGES_DIR", tmp_path)
    sent = []

    async def run():
        async with _image_client(sent) as client:
            return await delivery.embed_images('<p><img src="https://example.org/a.png"></p>', client, 2500)

    result = asyncio.run(run())
    assert "<img" not in result
    assert len(sent) <= 4


def test_image_with_oversized_content_length_is_not_downloaded(monkeypatch, tmp_path):
    monkeypatch.setattr(delivery, "IMAGES_DIR", tmp_path)
    sent = []

    async def run():
        async with _image_client(sent, headers={"Content-Length": "10000"}) as client:
            return await delivery.embed_images('<p><img src="https://example.org/a.png"></p>', client, 2500)

    result = asyncio.run(run())
    assert "<img" not in result
    assert sent == []


def test_small_image_is_still_embedded(monkeypatch, tmp_path):
    monkeypatch.setattr(delivery, "IMAGES_DIR", tmp_path)
    sent = []

    async def run():
        async with _image_client(sent, chunk_count=1) as client:
            return await delivery.embed_images('<p><img src="https://example.org/a.png"></p>', client, 2500)

    assert 'src="data:image/png;base64,' in asyncio.run(run())


def test_embedding_images_writes_nothing_to_disk(monkeypatch, tmp_path):
    monkeypatch.setattr(delivery, "IMAGES_DIR", tmp_path)

    async def run():
        async with _image_client([], chunk_count=1) as client:
            await delivery.embed_images('<p><img src="https://example.org/a.png"></p>', client, 2500)

    asyncio.run(run())
    assert list(tmp_path.iterdir()) == []


def test_retention_cleanup_removes_old_cached_images(database, monkeypatch, tmp_path):
    images = tmp_path / "images"
    images.mkdir()
    old = images / "old.jpg"
    new = images / "new.jpg"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    long_ago = time.time() - 60 * 86400
    os.utime(old, (long_ago, long_ago))
    monkeypatch.setattr(delivery, "IMAGES_DIR", images)

    delivery.cleanup_retention()

    assert not old.exists()
    assert new.exists()


# --- Article retry ----------------------------------------------------------


def test_requeued_dead_article_gets_a_full_set_of_attempts(api, database):
    feed_id = add_feed(database)
    with database.connect() as conn:
        conn.execute(
            "INSERT INTO articles(feed_id, url, title, status, attempts, created_at, updated_at) "
            "VALUES (?, 'https://example.org/a', 'A', 'dead', 5, ?, ?)",
            (feed_id, utcnow(), utcnow()),
        )
    assert api.post("/api/articles/retry").json() == {"queued": 1}
    with database.connect() as conn:
        status, attempts = conn.execute("SELECT status, attempts FROM articles").fetchone()
    assert (status, attempts) == ("pending", 0)


# --- Upload retry -----------------------------------------------------------


def test_failed_upload_ids_lists_only_failed_editions(database):
    with database.connect() as conn:
        for name, status in (("a.pdf", "uploaded"), ("b.pdf", "upload_failed"), ("c.pdf", "created")):
            conn.execute(
                "INSERT INTO editions(filename, path, article_count, status, created_at) VALUES (?, ?, 1, ?, ?)",
                (name, f"/data/editions/{name}", status, utcnow()),
            )
    assert delivery.failed_upload_ids() == [2]


def _fake_pipeline(monkeypatch, tmp_path, *, failed_ids, upload_result=True):
    import sqlite3
    from contextlib import contextmanager

    database = tmp_path / "pipeline.db"
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TABLE runs (id INTEGER PRIMARY KEY, trigger TEXT, status TEXT, started_at TEXT, "
            "finished_at TEXT, feeds_ok INTEGER DEFAULT 0, feeds_failed INTEGER DEFAULT 0, "
            "articles_ready INTEGER DEFAULT 0, articles_failed INTEGER DEFAULT 0, edition_id INTEGER, error TEXT)"
        )

    @contextmanager
    def connect():
        connection = sqlite3.connect(database)
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    uploaded = []

    async def collect(_run_id):
        return 1, 0, 1, 0

    async def render(_run_id):
        return 42

    async def upload(edition_id, *, run_id=None):
        uploaded.append(edition_id)
        return upload_result

    monkeypatch.setattr(pipeline, "connect", connect)
    monkeypatch.setattr(pipeline, "collect", collect)
    monkeypatch.setattr(pipeline, "render_edition", render)
    monkeypatch.setattr(pipeline, "upload_edition", upload)
    monkeypatch.setattr(pipeline, "failed_upload_ids", lambda: list(failed_ids))
    monkeypatch.setattr(pipeline, "cleanup_retention", lambda: 0)
    monkeypatch.setattr(pipeline, "get_settings", lambda: {"remarkable_enabled": True})
    return uploaded


def test_pipeline_retries_earlier_failed_uploads(monkeypatch, tmp_path):
    uploaded = _fake_pipeline(monkeypatch, tmp_path, failed_ids=[3, 5])
    result = asyncio.run(pipeline.run_pipeline("schedule"))
    assert uploaded == [3, 5, 42]
    assert result["status"] == "success"


def test_pipeline_marks_run_partial_when_a_retried_upload_fails(monkeypatch, tmp_path):
    _fake_pipeline(monkeypatch, tmp_path, failed_ids=[3], upload_result=False)
    result = asyncio.run(pipeline.run_pipeline("schedule"))
    assert result["status"] == "partial"


# --- Scheduler error visibility --------------------------------------------


def test_scheduler_logs_unexpected_errors(monkeypatch, caplog):
    def broken_settings():
        raise RuntimeError("database is locked")

    async def stop(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(pipeline, "get_settings", broken_settings)
    monkeypatch.setattr(pipeline.asyncio, "sleep", stop)
    with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError):
        asyncio.run(pipeline.scheduler_loop())
    assert "database is locked" in caplog.text


# --- API error codes --------------------------------------------------------


def test_renaming_a_feed_to_an_existing_url_returns_conflict(api, database):
    add_feed(database, url="https://example.org/one", name="One")
    second = add_feed(database, url="https://example.org/two", name="Two")
    response = api.patch(f"/api/feeds/{second}", json={"name": "Two", "url": "https://example.org/one"})
    assert response.status_code == 409


def test_updating_a_feed_rejects_non_http_urls(api, database):
    feed_id = add_feed(database)
    response = api.patch(f"/api/feeds/{feed_id}", json={"name": "X", "url": "file:///etc/passwd"})
    assert response.status_code == 422


def test_uploading_a_missing_edition_returns_not_found(api):
    assert api.post("/api/editions/999/upload").status_code == 404
