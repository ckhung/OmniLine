"""Offline regression checks for web chat-list filtering."""

import importlib
import tempfile
import unittest
from contextlib import ExitStack
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from omniline.ufl import uflContact, uflGroup, uflMessage


class Page(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.rows = []
        self.links = []
        self.forms = {}
        self.active_filters = []
        self.filter_links = []
        self.in_filters = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "nav" and attrs.get("class") == "chat-filters":
            self.in_filters = True
        if "data-chat-id" in attrs:
            self.rows.append(attrs["data-chat-id"])
        if tag == "a":
            self.links.append(attrs["href"])
            if self.in_filters:
                self.filter_links.append(attrs["href"])
                if attrs.get("aria-current") == "true":
                    self.active_filters.append(attrs["href"])
        if tag == "form" and "id" in attrs:
            self.forms[attrs["id"]] = attrs["action"]

    def handle_endtag(self, tag):
        if tag == "nav":
            self.in_filters = False


class ChatFilterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.home.cleanup)
        # Importing web creates a default app; keep all auth/log files temporary.
        with patch("pathlib.Path.home", return_value=Path(cls.home.name)):
            cls.web = importlib.import_module("omniline.web")

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        config = self.web.load_config()
        config.pinned_chats = ["u-pm"]
        stack.enter_context(patch.object(self.web, "load_config", return_value=config))
        self.chats = [
            uflGroup(
                id="c-group", name="Group", last_message_time="2026-12-03", unread_count=4
            ),
            uflContact(
                id="u-official",
                name="Official",
                last_message_time="2026-12-02",
                raw={"capableBuddy": True},
                unread_count=3,
            ),
            uflContact(
                id="u-pm",
                name="PM",
                last_message_time="2026-12-01",
                raw={"capableBuddy": False},
                unread_count=2,
            ),
            uflContact(id="u-unknown", name="Unknown"),
            uflContact(
                id="u-wrapper",
                name="Wrapped official",
                raw={"contact": {"capableBuddy": True}},
            ),
        ]
        self.api = Mock()
        self.api.tokens = SimpleNamespace(mid="u-self")
        self.app = self.web.create_app(auth_dir=root, api=self.api)
        self.app.config.update(TESTING=True, SECRET_KEY="test-only-secret")
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["authenticated"] = True
            session["csrf_token"] = "test-csrf"
        stack.enter_context(patch.object(self.web, "list_chats", return_value=self.chats))
        stack.enter_context(
            patch.object(
                self.web,
                "recent_messages",
                return_value=[
                    uflMessage(id="m1", from_mid="u-self", text="hello", created_time=1)
                ],
            )
        )
        stack.enter_context(patch.object(self.web, "resolve_contact_names", return_value={}))

    def page(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return Page(response.get_data(as_text=True))

    def test_categories_and_pinned_order(self):
        expected = {
            "all": ["u-pm", "c-group", "u-official", "u-unknown", "u-wrapper"],
            "pm": ["u-pm", "u-unknown"],
            "group": ["c-group"],
            "official": ["u-official", "u-wrapper"],
        }
        for category, ids in expected.items():
            with self.subTest(category=category):
                page = self.page("/?chat_type=" + category)
                self.assertEqual(page.rows, ids)
                self.assertEqual(len(page.active_filters), 1)
                self.assertEqual(
                    parse_qs(urlsplit(page.active_filters[0]).query)["chat_type"], [category]
                )
        self.assertEqual(self.page("/").rows, expected["all"])

    def test_heading_and_filters_share_header(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        header = (
            response.get_data(as_text=True)
            .split('<header class="chat-list-header">', 1)[1]
            .split("</header>", 1)[0]
        )
        self.assertIn('<h2 id="chat-list-heading">Chats</h2>', header)
        self.assertIn('<nav class="chat-filters"', header)
        self.assertEqual(header.count("<a "), 4)

    def test_unknown_filter_defaults_to_all(self):
        self.assertEqual(self.page("/?chat_type=invalid").rows, self.page("/").rows)

    def test_empty_filtered_list(self):
        self.chats[:] = [self.chats[0]]
        response = self.client.get("/?chat_type=official")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Page(response.get_data(as_text=True)).rows, [])
        self.assertIn("No conversations of this type.", response.get_data(as_text=True))

    def test_filter_preserved_in_links_and_forms(self):
        page = self.page(
            "/chat/u-pm?chat_type=pm&theme=light&react_to=m1&reply_to=m1&unsend_to=m1"
        )
        for url in page.links:
            parts = urlsplit(url)
            if url not in page.filter_links and (
                parts.path == "/" or parts.path.startswith("/chat/")
            ):
                self.assertEqual(parse_qs(parts.query)["chat_type"], ["pm"])
        self.assertTrue(
            any(parse_qs(urlsplit(url).query).get("theme") == ["dark"] for url in page.links)
        )
        for form in ("composer", "reaction-form", "unsend-form"):
            self.assertEqual(parse_qs(urlsplit(page.forms[form]).query)["chat_type"], ["pm"])

    def test_filter_does_not_restrict_chat_access(self):
        for url in ("/chat/u-pm", "/chat/u-pm/profile", "/chat/c-group/members"):
            page = self.page(url + "?chat_type=official")
            self.assertEqual(page.rows, ["u-official", "u-wrapper"])
        self.assertEqual(self.client.get("/chat/c-missing?chat_type=group").status_code, 404)

    def test_post_redirects_preserve_filter(self):
        for suffix, helper in (
            ("send", "send_message"),
            ("react", "react_message"),
            ("unsend", "unsend_message"),
        ):
            with self.subTest(suffix=suffix), patch.object(self.web, helper):
                response = self.client.post(
                    "/chat/u-pm/" + suffix + "?chat_type=pm",
                    data={
                        "csrf_token": "test-csrf",
                        "theme": "light",
                        "text": "hello",
                        "message_id": "m1",
                        "reaction": "LOVE",
                    },
                )
                self.assertEqual(response.status_code, 303)
                query = parse_qs(urlsplit(response.headers["Location"]).query)
                self.assertEqual(query["chat_type"], ["pm"])
                self.assertEqual(query["theme"], ["light"])

    def test_csrf_still_required(self):
        self.assertEqual(
            self.client.post(
                "/chat/u-pm/send?chat_type=pm", data={"text": "hello"}
            ).status_code,
            400,
        )

    def test_notifications_still_include_all_chats(self):
        self.page("/?chat_type=pm")
        boxes = {chat.id: {"unreadCount": chat.unread_count or 0} for chat in self.chats}
        with patch.object(self.web, "message_boxes_by_id", return_value=boxes) as fetch:
            response = self.client.get("/notifications?chat_type=pm")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["total_unread"], 9)
        self.assertEqual({chat["id"] for chat in response.json["chats"]}, set(boxes))
        self.assertEqual(set(fetch.call_args.args[1]), set(boxes))

    def test_authentication_still_required(self):
        with self.client.session_transaction() as session:
            session.clear()
        response = self.client.get("/?chat_type=official")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlsplit(response.headers["Location"]).path, "/login")


if __name__ == "__main__":
    unittest.main()
