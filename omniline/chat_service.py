"""Shared OkLine-backed operations for the three OmniLine frontends."""

from __future__ import annotations

import json
import mimetypes
import re
from typing import Any

from okline.entities import Contact, Group

from .ufl import uflChat, uflContact, uflGroup, uflMessage

MESSAGE_BOX_BATCH_SIZE = 100
MEDIA_TYPES = {1: "image", 2: "video", 3: "audio", 14: "file"}
REACTION_TYPES = {"NICE": 2, "LOVE": 3, "FUN": 4, "AMAZING": 5, "SAD": 6, "OMG": 7}
REACTION_SYMBOLS = {
    "NICE": "👍",
    "LOVE": "❤️",
    "FUN": "😆",
    "AMAZING": "😮",
    "SAD": "😢",
    "OMG": "🙏",
}
URL_PATTERN = re.compile(r"https?://[^\s<>()]+")


def first_url(text: str) -> str | None:
    """Return the first URL in text, without sentence punctuation."""
    match = URL_PATTERN.search(text)
    if not match:
        return None
    return match.group(0).rstrip(".,;:!?]}")


def url_matches(text: str) -> list[tuple[int, int, str]]:
    """Return URL spans and cleaned URLs for frontend-specific rendering."""
    matches = []
    for match in URL_PATTERN.finditer(text):
        url = match.group(0).rstrip(".,;:!?]}")
        matches.append((match.start(), match.start() + len(url), url))
    return matches


def sticker_reference(message: uflMessage) -> dict[str, str] | None:
    """Return the public LINE sticker CDN URL and accessible label."""
    if message.content_type != 7:
        return None
    metadata = message.raw.get("contentMetadata", {})
    package_id = metadata.get("STKPKGID") if isinstance(metadata, dict) else None
    sticker_id = metadata.get("STKID") if isinstance(metadata, dict) else None
    if not package_id or not sticker_id:
        return None
    return {
        "package_id": str(package_id),
        "sticker_id": str(sticker_id),
        "url": f"https://stickershop.line-scdn.net/stickershop/v1/sticker/{sticker_id}/ANDROID/sticker.png",
        "alt": str(metadata.get("STKTXT") or "Sticker"),
    }


def _chat_event_text(message: uflMessage, names: dict[str, str] | None = None) -> str:
    """Decode common LINE group-event metadata into readable text."""
    metadata = message.raw.get("contentMetadata", {})
    if not isinstance(metadata, dict):
        return "[chat activity]"
    raw_args = metadata.get("LOC_ARGS", "")
    args: list[str] = []
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, list):
                args = [str(value) for value in parsed]
            elif isinstance(parsed, dict):
                args = [str(value) for value in parsed.values()]
        except json.JSONDecodeError:
            args = [part for part in re.split(r"[\x1e\x1f,]", raw_args) if part]
    for key in ("MEMBER_MID", "TARGET_MID"):
        value = metadata.get(key)
        if isinstance(value, str) and value and value not in args:
            args.append(value)
    key = str(metadata.get("LOC_KEY", "")).upper()
    notification = str(metadata.get("NOTIFICATION_TYPE", ""))
    subject = names or {}
    person = subject.get(args[0], args[0] if args else "Someone")
    if key in {"C_ML", "A_ML"} or notification == "15":
        return f"{person} left the group"
    if key in {"C_MJ", "A_MJ", "C_MI", "A_MI"} or notification == "17":
        return f"{person} joined the group"
    if key in {"C_MR", "A_MR"} or notification == "19":
        return f"{person} was removed from the group"
    if key in {"C_GI", "A_GI"}:
        inviter = subject.get(args[0], args[0] if args else "Someone")
        invitee = subject.get(args[1], args[1] if len(args) > 1 else "someone")
        return f"{inviter} invited {invitee} to the group"
    if key:
        return f"[chat activity: {key}]"
    if notification:
        return f"[chat activity: notification {notification}]"
    return "[chat activity]"


def chat_event_mids(message: uflMessage) -> list[str]:
    """Return member MIDs referenced by a chat-event message."""
    metadata = message.raw.get("contentMetadata", {})
    if not isinstance(metadata, dict):
        return []
    values = [metadata.get(key) for key in ("MEMBER_MID", "TARGET_MID")]
    raw_args = metadata.get("LOC_ARGS")
    if isinstance(raw_args, str):
        values.extend(re.split(r"[\x1e\x1f,]", raw_args))
    return [value for value in values if isinstance(value, str) and value.startswith("u")]


def message_display_text(message: uflMessage, names: dict[str, str] | None = None) -> str:
    """Return an informative fallback for non-text messages."""
    metadata = message.raw.get("contentMetadata", {})
    if isinstance(metadata, dict):
        if message.content_type == 7:
            return f"[sticker: {metadata.get('STKTXT') or 'Sticker'}]"
        if message.content_type == 22:
            return str(metadata.get("ALT_TEXT") or "[interactive message]")
        if message.content_type == 18:
            return _chat_event_text(message, names)
        if message.content_type == 15:
            location = message.raw.get("location") or {}
            if isinstance(location, dict):
                return "📍 " + " — ".join(
                    value
                    for value in (location.get("title"), location.get("address"))
                    if value
                )
            return "[location]"
        if message.content_type == 14:
            return f"[file: {metadata.get('FILE_NAME') or 'file'}]"
    return message.text or f"[{message.availability}]"


def send_message(
    api: Any, chat: uflChat, text: str, related_message_id: str | None = None
) -> Any:
    """Send text or a reply after applying shared input validation."""
    text = text.strip()
    if not text:
        raise ValueError("message text cannot be empty")
    if len(text) > 5000:
        raise ValueError("message text is too long")
    if related_message_id:
        return api.reply_text(chat.id, text, related_message_id=related_message_id)
    return api.send_text(chat.id, text)


def upload_file(api: Any, chat: uflChat, name: str, data: bytes) -> Any:
    """Share raw file bytes: images as image messages, everything else as files."""
    if not data:
        raise ValueError("file is empty")
    if (mimetypes.guess_type(name)[0] or "").startswith("image/"):
        return api.send_image(chat.id, data, name=name)
    return api.send_file(chat.id, data, name=name)


def reaction_summary(message: uflMessage) -> list[dict[str, Any]]:
    """Return counted, display-safe reactions from a message."""
    counts: dict[str, int] = {}
    for reaction in reaction_details(message):
        name = reaction["name"]
        if name:
            counts[name] = counts.get(name, 0) + 1
    return [
        {"name": name, "symbol": REACTION_SYMBOLS[name], "count": count}
        for name, count in counts.items()
    ]


def reaction_details(message: uflMessage) -> list[dict[str, Any]]:
    """Return each known reaction with its reacting user's MID."""
    details = []
    for reaction in message.raw.get("reactions", []) or []:
        if not isinstance(reaction, dict):
            continue
        kind = reaction.get("reactionType", reaction)
        if not isinstance(kind, dict):
            continue
        value = kind.get("predefinedReactionType")
        if isinstance(value, str) and value.isdigit():
            value = int(value)
        name = next((name for name, number in REACTION_TYPES.items() if number == value), None)
        if name is None and isinstance(value, str) and value.upper() in REACTION_TYPES:
            name = value.upper()
        if name:
            details.append(
                {
                    "name": name,
                    "symbol": REACTION_SYMBOLS[name],
                    "from_mid": reaction.get("fromUserMid"),
                }
            )
    return details


def react_message(api: Any, message_id: str, reaction: str) -> Any:
    """Apply one predefined reaction to a message."""
    name = reaction.upper()
    if name not in REACTION_TYPES:
        raise ValueError("unknown reaction")
    return api.react(message_id, REACTION_TYPES[name])


def cancel_reaction(api: Any, message_id: str) -> Any:
    """Remove the current user's reaction from a message."""
    return api.cancel_reaction(message_id)


def unsend_message(api: Any, message_id: str) -> Any:
    """Unsend one message through OkLine."""
    if not message_id:
        raise ValueError("message ID is required")
    return api.unsend_message(message_id)


def media_reference(message: uflMessage) -> dict[str, str] | None:
    """Return the safe OBS reference for a media message, when available."""
    kind = MEDIA_TYPES.get(message.content_type)
    raw = message.raw
    metadata = raw.get("contentMetadata", {}) if isinstance(raw, dict) else {}
    if not kind or not isinstance(metadata, dict):
        return None
    sid = metadata.get("SID") or metadata.get("sid") or "m"
    oid = metadata.get("OID") or metadata.get("oid") or message.id
    if not isinstance(sid, str) or not isinstance(oid, str) or not sid or not oid:
        return None
    media_info: dict[str, Any] = {}
    encoded_info = metadata.get("MEDIA_CONTENT_INFO")
    if isinstance(encoded_info, str):
        try:
            parsed = json.loads(encoded_info)
            if isinstance(parsed, dict):
                media_info = parsed
        except json.JSONDecodeError:
            pass
    name = metadata.get("FILE_NAME") or metadata.get("fileName") or f"{kind}-{message.id}"
    extension = str(media_info.get("extension") or "").lower()
    mime = (
        metadata.get("MIME_TYPE")
        or metadata.get("mimeType")
        or {
            "jpeg": "image/jpeg",
            "jpg": "image/jpeg",
            "png": "image/png",
            "gif": "image/gif",
            "webp": "image/webp",
        }.get(extension)
        or {
            "image": "image/*",
            "video": "video/*",
            "audio": "audio/*",
            "file": "application/octet-stream",
        }[kind]
    )
    return {"kind": kind, "sid": sid, "oid": oid, "name": str(name), "mime": str(mime)}


def download_media(api: Any, message: uflMessage) -> tuple[bytes, dict[str, str]]:
    """Download one media message through OkLine's authenticated media path."""
    reference = media_reference(message)
    if reference is None:
        raise ValueError("message has no downloadable media reference")
    if (
        message.raw.get("chunks") or (message.raw.get("contentMetadata") or {}).get("ENC_KM")
    ) and hasattr(api.e2ee, "download_sealed_media"):
        result = api.e2ee.download_sealed_media(message.raw, info=True)
        data, info = result if isinstance(result, tuple) else (result, {})
        if isinstance(info, dict):
            reference["name"] = str(info.get("name") or reference["name"])
            reference["mime"] = str(info.get("mime") or reference["mime"])
        return data, reference
    return api.obs.download_object("talk", reference["sid"], reference["oid"]), reference


def message_boxes_by_id(api: Any, ids: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch listing metadata in bounded batches."""
    boxes: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), MESSAGE_BOX_BATCH_SIZE):
        result = api.get_message_boxes_by_ids(
            ids[start : start + MESSAGE_BOX_BATCH_SIZE],
            with_unread_count=True,
            last_messages_count=1,
        )
        if not isinstance(result, dict):
            raise RuntimeError("LINE returned invalid message-box data")
        batch = result.get("messageBoxesByIds", result.get("messageBoxes", {})) or {}
        if isinstance(batch, dict):
            boxes.update(
                {str(mid): box for mid, box in batch.items() if isinstance(box, dict)}
            )
        else:
            boxes.update(
                {
                    str(box["id"]): box
                    for box in batch
                    if isinstance(box, dict) and box.get("id")
                }
            )
    return boxes


def list_chats(api: Any) -> list[uflChat]:
    """Return all contacts and groups as one polymorphic list."""
    contact_ids = api.get_all_contact_ids() or []
    contacts_result = api.get_contacts(contact_ids) if contact_ids else {"contacts": {}}
    if not isinstance(contacts_result, dict):
        raise RuntimeError("LINE returned invalid contact data")
    contact_data = contacts_result.get("contacts", {})
    if not isinstance(contact_data, dict):
        raise RuntimeError("LINE returned invalid contact data")
    contact_ids = list(contact_data)

    all_chats = api.get_all_chat_mids() or {}
    group_ids = list(
        dict.fromkeys(
            (all_chats.get("memberChatMids", []) or [])
            + (all_chats.get("invitedChatMids", []) or [])
        )
    )
    group_result = api.get_chats(group_ids) if group_ids else {"chats": []}
    if not isinstance(group_result, dict):
        raise RuntimeError("LINE returned invalid group data")
    group_data = group_result.get("chats", [])
    if not isinstance(group_data, list):
        raise RuntimeError("LINE returned invalid group data")

    boxes = message_boxes_by_id(api, contact_ids + group_ids)
    chats: list[uflChat] = []
    for mid, data in contact_data.items():
        if not isinstance(data, dict):
            raise RuntimeError("LINE returned invalid contact data")
        chats.append(uflContact.from_okline(Contact.from_dict(data), boxes.get(mid, {})))
    for data in group_data:
        if not isinstance(data, dict):
            raise RuntimeError("LINE returned invalid group data")
        group = Group.from_dict(data)
        chats.append(uflGroup.from_okline(group, boxes.get(group.chat_mid, {})))
    return chats


def find_chats(chats: list[uflChat], needle: str) -> list[uflChat]:
    """Match a substring against the exact MID or display name."""
    return [chat for chat in chats if needle in chat.id or needle in chat.name]


def resolve_contact_names(api: Any, mids: list[str]) -> dict[str, str]:
    """Resolve sender MIDs through ``getContactsV2`` display-name fields."""
    if not mids:
        return {}
    result = api.get_contacts(mids)
    if not isinstance(result, dict):
        raise RuntimeError("LINE returned invalid contact data")
    contacts = result.get("contacts", {})
    if not isinstance(contacts, dict):
        raise RuntimeError("LINE returned invalid contact data")
    names: dict[str, str] = {}
    for mid, data in contacts.items():
        if not isinstance(data, dict):
            raise RuntimeError("LINE returned invalid contact data")
        name = Contact.from_dict(data).name
        if name:
            names[str(mid)] = name
    return names


def refresh_unread_counts(api: Any, chats: list[uflChat]) -> None:
    """Refresh unread counts and latest timestamps without rebuilding chats."""
    boxes = message_boxes_by_id(api, [chat.id for chat in chats])
    for chat in chats:
        box = boxes.get(chat.id, {})
        chat.unread_count = chat.unread_from_box(box)
        chat.last_message_time = chat.last_time_from_box(box)


def mark_chat_read(api: Any, chat: uflChat, messages: list[uflMessage]) -> None:
    """Mark the selected chat read through its newest retrieved message."""
    readable = [message for message in messages if message.id]
    if not readable:
        return
    latest = max(readable, key=lambda message: message.created_time or -1)
    api.send_chat_checked(chat.id, last_message_id=latest.id)
    chat.unread_count = 0


def recent_messages(api: Any, chat: uflChat, count: int) -> list[uflMessage]:
    """Fetch one recent page and decrypt sealed messages when possible."""
    raw_messages = api.get_recent_messages(chat.id, count=count) or []
    messages: list[uflMessage] = []
    self_mid = getattr(getattr(api, "tokens", None), "mid", None)
    for raw in raw_messages:
        if not isinstance(raw, dict):
            raise RuntimeError("LINE returned invalid message data")
        decoded = raw
        if raw.get("chunks"):
            try:
                decoded = api.decrypt_message(raw)
            except Exception:
                decoded = dict(raw)
                decoded["text"] = (
                    "[encrypted outgoing message; plaintext unavailable]"
                    if self_mid and raw.get("from") == self_mid
                    else "[encrypted]"
                )
        message = uflMessage.from_okline(decoded)
        if (
            decoded is not raw
            and (
                (decoded.get("contentMetadata") or {}).get("ENC_KM")
                or decoded.get("contentType") in MEDIA_TYPES
            )
            and raw.get("chunks")
        ):
            # Keep the original ciphertext alongside decrypted media metadata.
            # OkLine's sealed-media downloader must decrypt the original chunks
            # again to recover ENC_KM and decrypt the OBS blob.
            message.raw["chunks"] = raw["chunks"]
        if (
            decoded is not raw
            and decoded.get("text") != "[encrypted]"
            and not (decoded.get("contentMetadata") or {}).get("ENC_KM")
            and decoded.get("contentType") not in MEDIA_TYPES
        ):
            message.raw.pop("chunks", None)
        messages.append(message)
    messages.sort(key=lambda message: message.created_time or -1)
    return messages
