import json
from pathlib import Path
from types import SimpleNamespace

from omniline.__main__ import _build_parser
from omniline.web import _error_summary, create_app
from omniline.web_auth import hash_password, verify_password

CONTACT_MID = "u" + "1" * 32
GROUP_MID = "c" + "2" * 32
MESSAGE_ID = "m1"


def _auth_files(directory: Path, password: str) -> None:
    (directory / "password.hash").write_text(hash_password(password) + "\n", encoding="ascii")
    (directory / "session.secret").write_bytes(b"session-secret-for-tests")
    for path in directory.iterdir():
        path.chmod(0o600)


def test_password_hash_verification() -> None:
    encoded = hash_password("correct")

    assert verify_password("correct", encoded.encode("ascii"))
    assert not verify_password("wrong", encoded.encode("ascii"))
    assert not verify_password("correct", b"not-a-valid-hash")


def test_web_error_summary_is_short_and_actionable() -> None:
    error = RuntimeError("full backend URL and private payload")
    error.response = SimpleNamespace(status_code=401)  # type: ignore[attr-defined]

    assert _error_summary(error, media=True) == (
        "media download unauthorized (HTTP 401); use OkLine sealed-media support"
    )
    assert _error_summary(ValueError("bad field")) == "invalid data: bad field"


def test_login_rejects_wrong_password_and_accepts_correct_password(tmp_path: Path) -> None:
    _auth_files(tmp_path, "correct")
    app = create_app(tmp_path)
    assert app.config["PERMANENT_SESSION_LIFETIME"].total_seconds() == 24 * 60 * 60
    client = app.test_client()

    response = client.get("/")
    assert response.status_code == 302
    assert response.headers["Location"] == "/login"

    response = client.post("/login", data={"password": "wrong"})
    assert response.status_code == 303
    assert client.get(response.headers["Location"]).status_code == 200

    response = client.post("/login", data={"password": "correct"})
    assert response.status_code == 302
    assert response.headers["Location"] == "/"
    assert "Expires=" in response.headers["Set-Cookie"]
    assert client.get("/").status_code in {200, 503}
    assert b"OmniLine" in client.get("/").data


def test_unconfigured_authentication_explains_setup_command(tmp_path: Path) -> None:
    response = create_app(tmp_path).test_client().get("/")

    assert response.status_code == 503
    assert b"Run this first:" in response.data
    assert b"omniline web passwd" in response.data


def test_temporary_password_file_overrides_default(tmp_path: Path) -> None:
    _auth_files(tmp_path, "default")
    temporary = tmp_path / "temporary-password.hash"
    temporary.write_text(hash_password("temporary") + "\n", encoding="ascii")
    temporary.chmod(0o600)
    client = create_app(tmp_path, password_file=temporary).test_client()

    assert client.post("/login", data={"password": "default"}).status_code == 303
    assert client.post("/login", data={"password": "temporary"}).status_code == 302


def test_failed_attempts_are_logged_and_limited(tmp_path: Path) -> None:
    _auth_files(tmp_path, "correct")
    client = create_app(tmp_path).test_client()

    responses = [client.post("/login", data={"password": "wrong"}) for _ in range(6)]

    assert [response.status_code for response in responses] == [303, 303, 303, 303, 303, 303]
    records = [json.loads(line) for line in (tmp_path / "access.log").read_text().splitlines()]
    assert not (tmp_path / "omniline.db").exists()
    assert [record["result"] for record in records] == [
        "failure",
        "failure",
        "failure",
        "failure",
        "failure",
        "blocked",
    ]


def test_web_parser_accepts_temporary_password_file() -> None:
    args = _build_parser().parse_args(
        ["web", "--password-file", "/tmp/password.hash", "--tokens-file", "/tmp/tokens.json"]
    )

    assert args.frontend == "web"
    assert args.password_file == "/tmp/password.hash"
    assert args.tokens_file == "/tmp/tokens.json"
    assert _build_parser().parse_args(["web", "passwd"]).web_command == "passwd"
    assert _build_parser().parse_args(["web", "-vvv"]).verbose == 3


class WebApi:
    def __init__(self) -> None:
        self.tokens = SimpleNamespace(mid=CONTACT_MID)
        self.calls: list[tuple] = []

    def get_all_contact_ids(self) -> list[str]:
        return [CONTACT_MID]

    def get_contacts(self, mids: list[str]) -> dict:
        return {
            "contacts": {
                CONTACT_MID: {"contact": {"mid": CONTACT_MID, "displayName": "Alice"}}
            }
        }

    def get_all_chat_mids(self) -> dict:
        return {"memberChatMids": [GROUP_MID], "invitedChatMids": []}

    def get_chats(self, mids: list[str]) -> dict:
        return {"chats": [{"chatMid": GROUP_MID, "chatName": "Hiking"}]}

    def get_message_boxes_by_ids(self, ids: list[str], **kwargs: object) -> dict:
        return {"messageBoxesByIds": {mid: {} for mid in ids}}

    def get_recent_messages(self, mid: str, count: int) -> list[dict]:
        return [
            {
                "id": MESSAGE_ID,
                "from": CONTACT_MID,
                "createdTime": "100",
                "text": "hello",
                "contentType": 0,
                "reactions": [
                    {
                        "fromUserMid": CONTACT_MID,
                        "reactionType": {"predefinedReactionType": 3},
                    },
                    {
                        "fromUserMid": "u" + "3" * 32,
                        "reactionType": {"predefinedReactionType": 2},
                    },
                ],
            }
        ]

    def send_chat_checked(self, chat_mid: str, last_message_id: str) -> None:
        pass

    def send_text(self, chat_mid: str, text: str) -> None:
        self.calls.append(("send", chat_mid, text))

    def reply_text(self, chat_mid: str, text: str, related_message_id: str) -> None:
        self.calls.append(("reply", chat_mid, text, related_message_id))

    def react(self, message_id: str, reaction: int) -> None:
        self.calls.append(("react", message_id, reaction))

    def cancel_reaction(self, message_id: str) -> None:
        self.calls.append(("cancel", message_id))

    def unsend_message(self, message_id: str) -> None:
        self.calls.append(("unsend", message_id))


def test_web_message_forms_send_reply_and_react(tmp_path: Path) -> None:
    _auth_files(tmp_path, "correct")
    api = WebApi()
    client = create_app(tmp_path, api=api).test_client()
    client.post("/login", data={"password": "correct"})

    page = client.get(f"/chat/{GROUP_MID}")
    assert page.status_code == 200
    assert b"Send message" in page.data
    assert b'placeholder="Write a message' in page.data
    assert b'class="send-button"' in page.data
    assert page.data.index(b'<section class="conversation"') < page.data.index(
        b'<section class="chat-list"'
    )
    assert b"Reply" in page.data
    assert b"React" in page.data
    assert "❤️ 1".encode() in page.data

    details = client.get(f"/chat/{GROUP_MID}?show_reactions={MESSAGE_ID}")
    assert b"Alice:" in details.data
    assert b"LOVE" in details.data
    assert b'id="reaction-form"' not in details.data
    assert "❤️ LOVE".encode() in client.get(f"/chat/{GROUP_MID}?react_to={MESSAGE_ID}").data

    with client.session_transaction() as state:
        csrf_token = state["csrf_token"]
    response = client.post(
        f"/chat/{GROUP_MID}/send",
        data={"csrf_token": csrf_token, "text": "new message", "theme": "dark"},
    )
    assert response.status_code == 303
    response = client.post(
        f"/chat/{GROUP_MID}/send",
        data={
            "csrf_token": csrf_token,
            "text": "reply",
            "reply_to": MESSAGE_ID,
            "theme": "dark",
        },
    )
    assert response.status_code == 303
    assert "reply_to" not in response.headers["Location"]
    assert "#" not in response.headers["Location"]
    response = client.post(
        f"/chat/{GROUP_MID}/react",
        data={"csrf_token": csrf_token, "message_id": MESSAGE_ID, "reaction": "LOVE"},
    )
    assert response.status_code == 303
    response = client.post(
        f"/chat/{GROUP_MID}/react",
        data={
            "csrf_token": csrf_token,
            "message_id": MESSAGE_ID,
            "cancel": "1",
            "theme": "dark",
        },
    )
    assert response.status_code == 303
    response = client.post(
        f"/chat/{GROUP_MID}/unsend",
        data={"csrf_token": csrf_token, "message_id": MESSAGE_ID, "theme": "dark"},
    )
    assert response.status_code == 303
    assert api.calls == [
        ("send", GROUP_MID, "new message"),
        ("reply", GROUP_MID, "reply", MESSAGE_ID),
        ("react", MESSAGE_ID, 3),
        ("cancel", MESSAGE_ID),
        ("unsend", MESSAGE_ID),
    ]
    assert client.post(f"/chat/{GROUP_MID}/send", data={"text": "blocked"}).status_code == 400


def test_sender_name_links_to_profile(tmp_path: Path) -> None:
    _auth_files(tmp_path, "correct")
    api = WebApi()
    api.tokens.mid = "u" + "9" * 32
    client = create_app(tmp_path, api=api).test_client()
    client.post("/login", data={"password": "correct"})

    page = client.get(f"/chat/{GROUP_MID}")

    assert page.status_code == 200
    assert f'href="/chat/{CONTACT_MID}/profile?theme=dark"'.encode() in page.data
    assert b">Alice</a>" in page.data


def test_mobile_back_link_returns_to_chat_list_with_same_theme(tmp_path: Path) -> None:
    _auth_files(tmp_path, "correct")
    client = create_app(tmp_path, api=WebApi()).test_client()
    client.post("/login", data={"password": "correct"})

    for path in (
        f"/chat/{CONTACT_MID}",
        f"/chat/{CONTACT_MID}/profile",
        f"/chat/{GROUP_MID}/members",
    ):
        for theme in ("dark", "light"):
            response = client.get(f"{path}?theme={theme}")
            assert response.status_code == 200
            header = response.data.split(b'<header class="conversation-header">', 1)[1].split(
                b"</header>", 1
            )[0]
            expected = f'<a class="back-link" href="/?theme={theme}">← Chats</a>'.encode()
            assert expected in header
            assert client.get(f"/?theme={theme}").status_code == 200

    index = client.get("/")
    assert b'class="back-link"' not in index.data
    assert b'href="#conversation-heading"' in index.data


def test_compact_header_keeps_full_chat_name_and_type(tmp_path: Path) -> None:
    _auth_files(tmp_path, "correct")
    api = WebApi()
    name = "Long chat name " * 20
    api.get_chats = lambda mids: {"chats": [{"chatMid": GROUP_MID, "chatName": name}]}
    client = create_app(tmp_path, api=api).test_client()
    client.post("/login", data={"password": "correct"})

    response = client.get(f"/chat/{GROUP_MID}")
    assert response.status_code == 200
    header = response.data.split(b'<header class="conversation-header">', 1)[1].split(
        b"</header>", 1
    )[0]
    assert header.index(b'class="back-link"') < header.index(b'id="conversation-heading"')
    assert name.encode() in header
    assert b"<p>group" in header
    assert b"members</a>" in header


def test_notifications_endpoint_returns_unread_snapshot(tmp_path: Path) -> None:
    _auth_files(tmp_path, "correct")
    client = create_app(tmp_path, api=WebApi()).test_client()
    client.post("/login", data={"password": "correct"})

    response = client.get("/notifications")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["total_unread"] == 0
    assert {item["id"] for item in payload["chats"]} == {CONTACT_MID, GROUP_MID}
