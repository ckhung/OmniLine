"""Accessible, server-rendered Flask web frontend for OmniLine."""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import Flask, Response, abort, jsonify, redirect, render_template, request, url_for
from markupsafe import Markup, escape
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from okline.entities import Contact
from okline.exceptions import LineApiError
from okline.hmac_signer import HmacSignerError

from .chat_service import (
    REACTION_SYMBOLS,
    REACTION_TYPES,
    cancel_reaction,
    chat_event_mids,
    download_media,
    list_chats,
    mark_chat_read,
    media_reference,
    message_boxes_by_id,
    message_display_text,
    react_message,
    reaction_details,
    reaction_summary,
    recent_messages,
    resolve_contact_names,
    send_message,
    sticker_reference,
    unsend_message,
    upload_file,
    url_matches,
)
from .config import load_config
from .paths import expand_user_path, user_home
from .ufl import TAIPEI, profile_info, sort_chats, uflChat, uflContact
from .web_auth import ensure_csrf_token, initialize_auth, install_auth, require_csrf_token


def _error_logger(path: Path, verbosity: int) -> logging.Logger:
    """Create a private per-application error logger."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.close(descriptor)
    path.chmod(0o600)
    logger = logging.getLogger(f"omniline.web.error.{id(path)}.{id(object())}")
    logger.setLevel(
        {0: logging.CRITICAL, 1: logging.ERROR, 2: logging.ERROR, 3: logging.ERROR}[verbosity]
    )
    logger.propagate = False
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger


def _error_summary(exc: Exception, *, media: bool = False) -> str:
    """Return a concise, actionable, non-sensitive backend error summary."""
    if isinstance(exc, LineApiError):
        code = getattr(exc, "code", None)
        if code == 119:
            return "LINE session requires token refresh (code 119); restart or log in again"
        suffix = f" (code {code})" if code is not None else ""
        return "LINE API request failed" + suffix
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if media and status == 401:
        return "media download unauthorized (HTTP 401); use OkLine sealed-media support"
    if status is not None:
        return f"backend request failed (HTTP {status})"
    if isinstance(exc, OSError):
        return f"local I/O error: {exc.__class__.__name__}"
    if isinstance(exc, ValueError):
        return f"invalid data: {str(exc)[:160]}"
    return f"{exc.__class__.__name__}: {str(exc)[:160]}"


class _RetryingBackend:
    """Proxy one OkLine client and recreate it after a poisoned HMAC bridge.

    Assumptions: HmacSignerError occurs before the gateway request is sent, and
    one process owns the cached client. Under those conditions one retry is
    safe and avoids modifying every service call individually. E2EE operations
    are still retried through the same public client boundary; a second failure
    is propagated rather than looping.
    """

    def __init__(self, get_backend: Any, reset_backend: Any) -> None:
        self._get_backend = get_backend
        self._reset_backend = reset_backend
        self._lock = threading.RLock()

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._get_backend(), name)
        if not callable(attribute):
            return attribute

        def call(*args: Any, **kwargs: Any) -> Any:
            try:
                return getattr(self._get_backend(), name)(*args, **kwargs)
            except HmacSignerError:
                # OkLine's persistent Node/WASM signer can return Aborted()
                # while remaining alive. Recreate the shared client once so a
                # poisoned bridge does not make every later request fail.
                with self._lock:
                    self._reset_backend()
                    return getattr(self._get_backend(), name)(*args, **kwargs)

        return call


def create_app(
    auth_dir: str | Path | None = None,
    password_file: str | Path | None = None,
    *,
    api: Any | None = None,
    tokens_file: str | Path | None = None,
    error_verbosity: int | None = None,
) -> Flask:
    """Create the authenticated OmniLine web application."""
    app = Flask(__name__)
    tokens_file = tokens_file or os.environ.get("OMNILINE_TOKENS_FILE")
    password_file = password_file or os.environ.get("OMNILINE_PASSWORD_FILE")
    configured_verbosity = (
        error_verbosity
        if error_verbosity is not None
        else int(os.environ.get("OMNILINE_ERROR_VERBOSITY", "1"))
    )
    if configured_verbosity not in range(4):
        raise ValueError("error verbosity must be between 0 and 3")
    error_log = (
        expand_user_path(auth_dir) if auth_dir else user_home() / ".omniline"
    ) / "error.log"
    error_logger = _error_logger(error_log, configured_verbosity)
    config = load_config()
    auth_root = expand_user_path(auth_dir) if auth_dir else None
    access_log = auth_root / "access.log" if auth_root else config.web_access_log
    install_auth(
        app,
        auth_dir,
        password_file,
        access_log=access_log,
        max_failed_attempts=config.web_max_failed_attempts,
        failed_attempt_window_seconds=config.web_failed_attempt_window_seconds,
        session_lifetime_hours=config.web_session_lifetime_hours,
    )
    app.config["OMNILINE_API"] = api
    app.config["OMNILINE_INJECTED_API"] = api is not None

    def _load_backend() -> Any:
        selected = app.config.get("OMNILINE_API")
        if selected is not None and app.config.get("OMNILINE_INJECTED_API"):
            return selected
        from okline import OkLine

        config = load_config()
        configured_tokens = tokens_file or os.environ.get("OMNILINE_TOKENS_FILE")
        selected_path = (
            expand_user_path(configured_tokens) if configured_tokens else config.tokens_file
        )
        token_mtime = selected_path.stat().st_mtime_ns
        if (
            selected is not None
            and app.config.get("OMNILINE_TOKENS_FILE") == str(selected_path)
            and app.config.get("OMNILINE_TOKENS_MTIME") == token_mtime
        ):
            return selected
        if selected is not None:
            selected.close()
        app.config["OMNILINE_TOKENS_FILE"] = str(selected_path)
        app.config["OMNILINE_TOKENS_MTIME"] = token_mtime
        selected = OkLine.from_tokens_file(str(selected_path))
        if not getattr(selected.tokens, "access_token", None):
            raise RuntimeError("session file has no access token; log in again")
        app.config["OMNILINE_API"] = selected
        return selected

    def reset_backend() -> None:
        """Close the cached client so its failed HMAC bridge is recreated."""
        if app.config.get("OMNILINE_INJECTED_API"):
            return
        selected = app.config.get("OMNILINE_API")
        if selected is not None:
            selected.close()
        app.config["OMNILINE_API"] = None
        app.config.pop("OMNILINE_TOKENS_MTIME", None)

    def backend() -> Any:
        proxy = app.config.get("OMNILINE_BACKEND_PROXY")
        if proxy is None:
            proxy = _RetryingBackend(_load_backend, reset_backend)
            app.config["OMNILINE_BACKEND_PROXY"] = proxy
        return proxy

    def chats() -> list[uflChat]:
        result = list_chats(backend())
        app.config["OMNILINE_CHAT_IDS"] = [chat.id for chat in result]
        config = load_config()
        for chat in result:
            chat.pinned = chat.id in config.pinned_chats
        return sort_chats(result)

    def selected_chat(chat_id: str, available: list[uflChat]) -> uflChat:
        selected = next((chat for chat in available if chat.id == chat_id), None)
        if selected is None and chat_id[:1].lower() == "u":
            result = backend().get_contacts([chat_id])
            data = (result.get("contacts", {}) if isinstance(result, dict) else {}).get(
                chat_id
            )
            if isinstance(data, dict):
                selected = uflContact.from_okline(Contact.from_dict(data), {})
        if selected is None:
            abort(404)
        return selected

    def member_mids(chat: uflChat) -> list[str]:
        raw = getattr(chat, "raw", {})
        extra = raw.get("extra", {}) if isinstance(raw, dict) else {}
        group_extra = extra.get("groupExtra", {}) if isinstance(extra, dict) else {}
        values = group_extra.get("memberMids", []) if isinstance(group_extra, dict) else []
        return [str(mid) for mid in values if mid]

    def profile_picture_url(chat: uflChat) -> str | None:
        raw = getattr(chat, "raw", {})
        path = raw.get("picturePath") if isinstance(raw, dict) else None
        if not isinstance(path, str) or not path:
            return None
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return "https://profile.line-scdn.net" + (
            path if path.startswith("/") else f"/r/talk/m/{path}"
        )

    def service_error(exc: Exception, *, media: bool = False):
        api = app.config.get("OMNILINE_API")
        tokens = getattr(api, "tokens", None)
        token_path = app.config.get("OMNILINE_TOKENS_FILE", "<not loaded>")
        try:
            token_stat = Path(token_path).stat()
            token_file_state = {
                "exists": True,
                "mode": oct(token_stat.st_mode & 0o777),
                "size": token_stat.st_size,
            }
        except OSError:
            token_file_state = {"exists": False}
        log = error_logger.exception if configured_verbosity == 3 else error_logger.error
        summary = _error_summary(exc, media=media)
        if configured_verbosity >= 2:
            log(
                "web request failed path=%s error=%s tokens_file=%s token_file_state=%s "
                "access_token_present=%s refresh_token_present=%s mid_present=%s "
                "token_issue_time=%s okline_module=%s",
                request.path,
                summary,
                token_path,
                token_file_state,
                bool(getattr(tokens, "access_token", None)),
                bool(getattr(tokens, "refresh_token", None)),
                bool(getattr(tokens, "mid", None)),
                getattr(tokens, "token_issue_time_epoch_sec", None),
                getattr(getattr(api, "__class__", None), "__module__", None),
            )
        else:
            log("web request failed path=%s error=%s", request.path, summary)
        return ("media unavailable", 404) if media else (render_template("error.html"), 503)

    @app.errorhandler(Exception)
    def unhandled_web_error(exc: Exception):
        """Log unexpected route/template failures without exposing a traceback."""
        if isinstance(exc, HTTPException):
            return exc
        return service_error(exc)

    @app.context_processor
    def common_template_values() -> dict[str, Any]:
        return {
            "theme": "light" if request.args.get("theme") == "light" else "dark",
            "message_display_text": message_display_text,
            "profile_info": profile_info,
            "profile_picture_url": profile_picture_url,
            "reaction_summary": reaction_summary,
            "reaction_choices": tuple(
                {"name": name, "symbol": REACTION_SYMBOLS[name]} for name in REACTION_TYPES
            ),
            "csrf_token": ensure_csrf_token,
        }

    @app.route("/")
    def index():
        try:
            return render_template("index.html", chats=chats(), selected=None)
        except (LineApiError, OSError, RuntimeError, ValueError) as exc:
            return service_error(exc)

    @app.route("/notifications")
    def notifications():
        """Return a small authenticated unread-count snapshot for polling."""
        try:
            chat_ids = app.config.get("OMNILINE_CHAT_IDS")
            if not chat_ids:
                chat_list = chats()
                snapshot = [
                    {
                        "id": chat.id,
                        "unread_count": chat.unread_count or 0,
                        "last_message_time": chat.last_message_time,
                    }
                    for chat in chat_list
                ]
            else:
                boxes = message_boxes_by_id(backend(), chat_ids)
                snapshot = [
                    {
                        "id": chat_id,
                        "unread_count": uflChat.unread_from_box(boxes.get(chat_id)) or 0,
                        "last_message_time": uflChat.last_time_from_box(boxes.get(chat_id)),
                    }
                    for chat_id in chat_ids
                ]
            return jsonify(
                chats=snapshot,
                total_unread=sum(item["unread_count"] for item in snapshot),
            )
        except (LineApiError, OSError, RuntimeError, ValueError) as exc:
            service_error(exc)
            return jsonify(error="notifications unavailable"), 503

    @app.route("/chat/<path:chat_id>")
    def chat_view(chat_id: str):
        try:
            available = chats()
            selected = selected_chat(chat_id, available)
            messages = list(recent_messages(backend(), selected, load_config().history_limit))
            unread_count = selected.unread_count or 0
            mark_chat_read(backend(), selected, messages)
            mids = {message.from_mid for message in messages if message.from_mid}
            for message in messages:
                mids.update(chat_event_mids(message))
                mids.update(
                    detail["from_mid"]
                    for detail in reaction_details(message)
                    if detail.get("from_mid")
                )
            names = resolve_contact_names(backend(), sorted(mids))
            media_messages = {
                message.id: media_reference(message)
                for message in messages
                if media_reference(message) is not None
            }
            sticker_messages = {
                message.id: sticker_reference(message)
                for message in messages
                if sticker_reference(message) is not None
            }
            reply_target = next(
                (
                    message
                    for message in messages
                    if message.id == request.args.get("reply_to")
                ),
                None,
            )
            reaction_target = next(
                (
                    message
                    for message in messages
                    if message.id == request.args.get("react_to")
                ),
                None,
            )
            reaction_details_target = next(
                (
                    message
                    for message in messages
                    if message.id == request.args.get("show_reactions")
                ),
                None,
            )
            unsend_target = next(
                (
                    message
                    for message in messages
                    if message.id == request.args.get("unsend_to")
                ),
                None,
            )
            details_target = reaction_details_target or reaction_target
            shown_reaction_details = reaction_details(details_target) if details_target else []
            self_mid = getattr(getattr(backend(), "tokens", None), "mid", None)
            return render_template(
                "index.html",
                chats=available,
                selected=selected,
                messages=messages,
                sender_names=names,
                media_messages=media_messages,
                sticker_messages=sticker_messages,
                unread_count=unread_count,
                reply_target=reply_target,
                reaction_target=reaction_target,
                unsend_target=unsend_target,
                reaction_details=shown_reaction_details,
                reaction_details_message_id=details_target.id if details_target else None,
                reaction_names=names,
                user_reacted=any(
                    detail.get("from_mid") == self_mid for detail in shown_reaction_details
                ),
                send_error=request.args.get("send_error"),
                reaction_error=request.args.get("reaction_error"),
            )
        except (LineApiError, OSError, RuntimeError, ValueError) as exc:
            return service_error(exc)

    def _chat_and_messages(chat_id: str) -> tuple[uflChat, list[Any]]:
        available = chats()
        selected = selected_chat(chat_id, available)
        messages = list(recent_messages(backend(), selected, load_config().history_limit))
        return selected, messages

    @app.route("/chat/<path:chat_id>/send", methods=["POST"])
    def send_chat_message(chat_id: str):
        require_csrf_token()
        theme = request.form.get("theme") or "dark"
        try:
            selected, messages = _chat_and_messages(chat_id)
            reply_to = request.form.get("reply_to") or None
            if reply_to and not any(message.id == reply_to for message in messages):
                abort(404)
            send_message(backend(), selected, request.form.get("text", ""), reply_to)
        except (LineApiError, OSError, RuntimeError) as exc:
            return service_error(exc)
        except ValueError as exc:
            return redirect(
                url_for("chat_view", chat_id=chat_id, theme=theme, send_error=str(exc)),
                code=303,
            )
        return redirect(url_for("chat_view", chat_id=chat_id, theme=theme), code=303)

    @app.route("/chat/<path:chat_id>/upload", methods=["POST"])
    def upload_chat_file(chat_id: str):
        require_csrf_token()
        theme = request.form.get("theme") or "dark"
        try:
            selected = selected_chat(chat_id, chats())
            upload = request.files.get("file")
            if upload is None or not upload.filename:
                raise ValueError("choose a file to upload")
            upload_file(backend(), selected, upload.filename, upload.read())
        except (LineApiError, OSError, RuntimeError) as exc:
            return service_error(exc)
        except ValueError as exc:
            return redirect(
                url_for("chat_view", chat_id=chat_id, theme=theme, send_error=str(exc)),
                code=303,
            )
        return redirect(url_for("chat_view", chat_id=chat_id, theme=theme), code=303)

    @app.route("/chat/<path:chat_id>/react", methods=["POST"])
    def react_chat_message(chat_id: str):
        require_csrf_token()
        theme = request.form.get("theme") or "dark"
        try:
            _, messages = _chat_and_messages(chat_id)
            message_id = request.form.get("message_id", "")
            if not any(message.id == message_id for message in messages):
                abort(404)
            if request.form.get("cancel") == "1":
                cancel_reaction(backend(), message_id)
            else:
                react_message(backend(), message_id, request.form.get("reaction", ""))
        except (LineApiError, OSError, RuntimeError) as exc:
            return service_error(exc)
        except ValueError as exc:
            return redirect(
                url_for("chat_view", chat_id=chat_id, theme=theme, reaction_error=str(exc)),
                code=303,
            )
        return redirect(url_for("chat_view", chat_id=chat_id, theme=theme), code=303)

    @app.route("/chat/<path:chat_id>/unsend", methods=["POST"])
    def unsend_chat_message(chat_id: str):
        require_csrf_token()
        theme = request.form.get("theme") or "dark"
        try:
            _, messages = _chat_and_messages(chat_id)
            message_id = request.form.get("message_id", "")
            message = next((item for item in messages if item.id == message_id), None)
            self_mid = getattr(getattr(backend(), "tokens", None), "mid", None)
            if message is None or message.from_mid != self_mid:
                abort(404)
            unsend_message(backend(), message_id)
        except (LineApiError, OSError, RuntimeError) as exc:
            return service_error(exc)
        except ValueError as exc:
            return redirect(
                url_for("chat_view", chat_id=chat_id, theme=theme, send_error=str(exc)),
                code=303,
            )
        return redirect(url_for("chat_view", chat_id=chat_id, theme=theme), code=303)

    @app.route("/chat/<path:chat_id>/profile")
    def chat_profile(chat_id: str):
        try:
            available = chats()
            selected = selected_chat(chat_id, available)
            return render_template(
                "index.html", chats=available, selected=selected, view_mode="profile"
            )
        except (LineApiError, OSError, RuntimeError, ValueError) as exc:
            return service_error(exc)

    @app.route("/chat/<path:chat_id>/members")
    def chat_members(chat_id: str):
        try:
            available = chats()
            selected = selected_chat(chat_id, available)
            if selected.kind != "group":
                abort(404)
            mids = member_mids(selected)
            names = resolve_contact_names(backend(), mids) if mids else {}
            return render_template(
                "index.html",
                chats=available,
                selected=selected,
                view_mode="members",
                member_mids=mids,
                member_names=names,
            )
        except (LineApiError, OSError, RuntimeError, ValueError) as exc:
            return service_error(exc)

    @app.route("/media/<path:chat_id>/<message_id>")
    def media_view(chat_id: str, message_id: str):
        """Serve one authorized media object; never trust client paths."""
        try:
            selected = next((chat for chat in chats() if chat.id == chat_id), None)
            if selected is None:
                abort(404)
            messages = recent_messages(backend(), selected, load_config().history_limit)
            message = next((item for item in messages if item.id == message_id), None)
            if message is None:
                abort(404)
            data, reference = download_media(backend(), message)
            mime = reference["mime"]
            if mime.endswith("/*"):
                mime = {
                    "image/*": "image/jpeg",
                    "video/*": "video/mp4",
                    "audio/*": "audio/mpeg",
                }.get(mime, "application/octet-stream")
            return Response(data, mimetype=mime, headers={"Content-Disposition": "inline"})
        except (LineApiError, OSError, RuntimeError, ValueError) as exc:
            return service_error(exc, media=True)

    @app.template_filter("message_time")
    def message_time(value: int | None) -> str:
        if value is None:
            return ""
        return datetime.fromtimestamp(value / 1000, TAIPEI).strftime("%m-%d %H:%M")

    @app.template_filter("chat_time")
    def chat_time(value: str) -> str:
        return value[5:16].replace("T", " ") if value else ""

    @app.template_filter("linkify")
    def linkify(value: str) -> Markup:
        """Turn message URLs into safe, clickable links."""
        parts: list[str] = []
        position = 0
        for start, end, url in url_matches(value):
            parts.append(str(escape(value[position:start])))
            href = str(escape(url))
            label = str(escape(url))
            parts.append(
                f'<a href="{href}" rel="noopener noreferrer" target="_blank">{label}</a>'
            )
            position = end
        parts.append(str(escape(value[position:])))
        return Markup("".join(parts))

    app.wsgi_app = ProxyFix(  # type: ignore[method-assign]
        app.wsgi_app, x_for=1, x_prefix=1, x_proto=1
    )
    return app


def run_web(
    host: str = "127.0.0.1",
    port: int | None = None,
    *,
    passwd: bool = False,
    password_file: str | Path | None = None,
    tokens_file: str | Path | None = None,
    config_file: str | Path | None = None,
    error_verbosity: int | None = None,
) -> int:
    """Run the development server or initialize web authentication."""
    if passwd:
        initialize_auth()
        return 0
    if port is None:
        port = load_config(str(config_file) if config_file else None).web_port
    create_app(
        password_file=password_file,
        tokens_file=tokens_file,
        error_verbosity=error_verbosity,
    ).run(host=host, port=port)
    return 0


app = create_app()
