"""Short-lived, account-scoped web chat-list cache regression checks."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock, patch

import pytest

from omniline.ufl import uflContact, uflMessage
from omniline.web import create_app


@pytest.fixture
def cached_app(tmp_path):
    api = Mock()
    api.tokens.mid = "u-self"
    app = create_app(auth_dir=tmp_path, api=api)
    app.config.update(TESTING=True, SECRET_KEY="temporary-test-secret")
    client = authenticated_client(app)
    contacts = [uflContact("u-test", "Test", unread_count=3)]
    with (
        patch("omniline.web.monotonic", return_value=100) as clock,
        patch("omniline.web.list_chats", side_effect=lambda _: contacts) as listing,
        patch(
            "omniline.web.recent_messages",
            return_value=[uflMessage(id="m1", text="hello")],
        ) as history,
        patch("omniline.web.resolve_contact_names", return_value={}),
    ):
        yield app, client, api, contacts, clock, listing, history


def authenticated_client(app):
    client = app.test_client()
    with client.session_transaction() as state:
        state["authenticated"] = True
        state["csrf_token"] = "test-csrf"
    return client


def test_cached_list_but_fresh_messages(cached_app):
    _, client, api, _, _, listing, history = cached_app
    assert client.get("/").status_code == 200
    for _ in range(2):
        assert client.get("/chat/u-test").status_code == 200
    assert listing.call_count == 1
    assert history.call_count == 2
    assert api.send_chat_checked.call_count == 2


def test_cache_expires_after_30_seconds(cached_app):
    _, client, _, contacts, clock, listing, _ = cached_app
    assert client.get("/").status_code == 200
    contacts[0].name = "Updated name"
    clock.return_value = 129.9
    assert b"Updated name" not in client.get("/").data
    assert listing.call_count == 1
    clock.return_value = 130
    assert b"Updated name" in client.get("/").data
    assert listing.call_count == 2


def test_request_changes_do_not_mutate_cached_chats(cached_app):
    _, client, _, contacts, _, listing, _ = cached_app

    def rename(rows):
        rows[0].name = "Request-only name"
        return rows

    with patch("omniline.web.sort_chats", side_effect=rename):
        assert b"Request-only name" in client.get("/").data
    assert b"Request-only name" not in client.get("/").data
    assert contacts[0].name == "Test"
    assert listing.call_count == 1


def test_empty_chat_list_is_cached(cached_app):
    _, client, _, contacts, _, listing, _ = cached_app
    contacts.clear()
    for _ in range(2):
        response = client.get("/")
        assert response.status_code == 200
        assert b"No conversations." in response.data
    assert listing.call_count == 1


def test_client_and_account_changes_invalidate_cache(cached_app):
    app, client, api, contacts, _, listing, _ = cached_app
    client.get("/")
    replacement = Mock()
    replacement.tokens.mid = api.tokens.mid
    app.config["OMNILINE_API"] = replacement
    client.get("/")
    assert listing.call_count == 2
    contacts[:] = [uflContact("u-other", "Other account")]
    replacement.tokens.mid = "u-other-account"
    response = client.get("/")
    assert b"Other account" in response.data
    assert b'data-chat-id="u-test"' not in response.data
    assert listing.call_count == 3
    boxes = {"u-other": {"unreadCount": 4}}
    with patch("omniline.web.message_boxes_by_id", return_value=boxes) as fetch:
        assert client.get("/notifications").json["total_unread"] == 4
    assert fetch.call_args.args == (replacement, ["u-other"])


def test_token_file_change_reloads_client_and_cache(cached_app, tmp_path, monkeypatch):
    app, client, _, _, _, listing, _ = cached_app
    tokens = tmp_path / "tokens.json"
    tokens.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("OMNILINE_TOKENS_FILE", str(tokens))
    app.config["OMNILINE_INJECTED_API"] = False
    first, second = Mock(), Mock()
    first.tokens.mid = second.tokens.mid = "u-self"
    with patch("okline.OkLine.from_tokens_file", side_effect=[first, second]) as load:
        assert client.get("/").status_code == 200
        assert client.get("/").status_code == 200
        assert listing.call_count == 1
        mtime = tokens.stat().st_mtime_ns
        os.utime(tokens, ns=(mtime, mtime + 1_000_000_000))
        assert client.get("/").status_code == 200
        assert listing.call_count == 2
    assert load.call_count == 2
    first.close.assert_called_once()
    assert listing.call_args.args == (second,)


def test_listing_errors_are_not_cached(cached_app):
    _, client, _, contacts, clock, listing, _ = cached_app
    client.get("/")
    clock.return_value = 130
    listing.side_effect = RuntimeError("temporary failure")
    assert client.get("/").status_code == 503
    listing.side_effect = lambda _: contacts
    assert client.get("/").status_code == 200
    assert listing.call_count == 3


def test_notifications_are_fresh_even_when_list_is_cached(cached_app):
    _, client, _, _, _, listing, _ = cached_app
    client.get("/")
    with patch(
        "omniline.web.message_boxes_by_id",
        side_effect=[{"u-test": {"unreadCount": 5}}, {"u-test": {"unreadCount": 7}}],
    ) as fetch:
        assert client.get("/notifications").json["total_unread"] == 5
        assert client.get("/notifications").json["total_unread"] == 7
    assert listing.call_count == 1
    assert fetch.call_count == 2


def test_media_reuses_list_but_validates_fresh_history(cached_app):
    _, client, _, _, _, listing, history = cached_app
    client.get("/")
    with patch(
        "omniline.web.download_media", return_value=(b"test-image", {"mime": "image/jpeg"})
    ) as download:
        assert client.get("/media/u-test/m1").status_code == 200
        assert client.get("/media/u-test/unknown").status_code == 404
        assert client.get("/media/u-missing/m1").status_code == 404
    assert listing.call_count == 1
    assert history.call_count == 2
    download.assert_called_once()


def test_unauthenticated_request_cannot_use_cache(cached_app):
    app, client, _, _, _, listing, _ = cached_app
    client.get("/")
    assert app.test_client().get("/").status_code == 302
    assert app.test_client().get("/media/u-test/m1").status_code == 302
    assert listing.call_count == 1


def test_simultaneous_requests_load_list_once(cached_app):
    app, _, _, contacts, _, listing, _ = cached_app
    started, release = Event(), Event()

    def load(_):
        started.set()
        assert release.wait(timeout=5)
        return contacts

    listing.side_effect = load
    first, second = authenticated_client(app), authenticated_client(app)
    with ThreadPoolExecutor(max_workers=2) as executor:
        request1 = executor.submit(first.get, "/")
        assert started.wait(timeout=5)
        request2 = executor.submit(second.get, "/")
        release.set()
        assert request1.result(timeout=5).status_code == 200
        assert request2.result(timeout=5).status_code == 200
    assert listing.call_count == 1
