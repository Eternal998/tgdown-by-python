"""Forum topic enumeration and per-topic message grouping."""

from __future__ import annotations

import os
import re
from collections import defaultdict
from pathlib import Path, PureWindowsPath
from typing import Any, Dict, List, Tuple

GENERAL_KEY = "general"
GENERAL_TITLE = "General"


def slugify_topic(title: str, topic_id: int) -> str:
    """Sanitize a forum-topic title into a filesystem-safe directory name.

    Mirrors the chat-name sanitization in core/entities.py. Falls back to
    ``topic_<id>`` when the title slugifies to an empty string.
    """
    base = (title or "").strip().lower()
    base = re.sub(r"[^\w\-.]+", "_", base)
    base = re.sub(r"_+", "_", base).strip("_")
    base = base[:80].rstrip("_.")
    if not base or base == GENERAL_KEY:
        return f"topic_{topic_id}"
    return base


def _folder_title(title: str, topic_id: int) -> str:
    """Keep spaces and emoji while avoiding invalid Windows path components."""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", (title or "").strip()).strip(". ")
    name = name[:100].rstrip(". ") or slugify_topic(title, topic_id)
    return f"_{name}" if PureWindowsPath(name).is_reserved() else name


class TopicDirectories:
    """Resolve a whole forum in one directory scan, without mixing topic IDs."""

    _id_suffix = re.compile(r"[（(](\d+)[）)]$")

    def __init__(self, parent: Path, topics: Dict[int, str]) -> None:
        self.by_id: dict[int, list[str]] = defaultdict(list)
        self.by_name: dict[str, str] = {}
        self.occupied: set[str] = set()
        self.owners: dict[str, set[int]] = defaultdict(set)
        for topic_id, title in topics.items():
            self.owners[_folder_title(title, topic_id).casefold()].add(topic_id)
        self.owners[GENERAL_TITLE.casefold()].add(1)
        if not parent.is_dir():
            return
        with os.scandir(parent) as entries:
            for entry in entries:
                name = entry.name
                self.occupied.add(name.casefold())
                if not entry.is_dir(follow_symlinks=False) or (
                    hasattr(entry, "is_junction") and entry.is_junction()
                ):
                    continue
                match = self._id_suffix.search(name)
                if match:
                    self.by_id[int(match[1])].append(name)
                else:
                    self.by_name[name.casefold()] = name

    def aliases_for(self, name: str) -> tuple[str, ...]:
        """Only scanned, non-link siblings of an existing numbered topic qualify."""
        suffix = self._id_suffix.search(name)
        if not suffix:
            return ()
        matches = self.by_id.get(int(suffix[1]), ())
        if name not in matches:
            return ()
        return tuple(sorted(other for other in matches if other != name))

    def resolve(self, title: str, topic_id: int) -> str:
        cleaned = _folder_title(title, topic_id)
        numbered = f"{cleaned} ({topic_id})"
        matches = self.by_id.get(topic_id, [])
        if len(matches) == 1:
            return matches[0]
        if matches:
            # Other clients can write to "Topic (id)" before learning the
            # title, then start a second folder. Keep both, write to one.
            titles = {name: self._id_suffix.sub("", name).strip().casefold() for name in matches}
            placeholders = {"", "topic", f"topic_{topic_id}"}
            named = [name for name, base in titles.items() if base not in placeholders]
            if len(named) == 1:
                return named[0]
            candidates = named or matches
            exact = [name for name in candidates if titles[name] == cleaned.casefold()]
            if len(exact) == 1:
                return exact[0]
            if numbered in exact:
                return numbered
            raise ValueError(f"同一话题 ID {topic_id} 对应多个文件夹，请先核对目录：{sorted(matches)}")

        candidates = [cleaned, slugify_topic(title, topic_id), f"topic_{topic_id}"]
        if topic_id == 1:
            candidates.append(GENERAL_TITLE)
        for candidate in candidates:
            key = candidate.casefold()
            if key in self.by_name and not (self.owners[key] - {topic_id}):
                self.owners[key].add(topic_id)
                return self.by_name[key]

        # Distinct titles may collapse to the same Windows name. Use the ID
        # for both when ambiguous, even on runs that only fetch one topic.
        key = cleaned.casefold()
        if (
            self.by_id
            or key in self.occupied
            or self.owners[key] - {topic_id}
            or self._id_suffix.search(cleaned)
        ):
            if numbered.casefold() in self.occupied:
                raise ValueError(f"话题目录不可用，请检查同名文件或链接：{numbered}")
            cleaned = numbered
        self.occupied.add(cleaned.casefold())
        return cleaned


async def fetch_forum_topics(downloader: Any, entity: Any) -> Dict[int, str]:
    """Return ``{topic_id: title}`` for a forum supergroup.

    Raises ``ValueError`` if the entity is not a forum.
    """
    from telethon.tl.functions.messages import GetForumTopicsRequest

    if not getattr(entity, "forum", False):
        raise ValueError("Chat is not a forum supergroup")

    client = getattr(downloader, "client", None)
    if client is None:
        raise RuntimeError("Telegram client is not connected")

    topics: Dict[int, str] = {}
    offset_topic = 0
    offset_id = 0
    offset_date = None
    page_limit = 100

    while True:
        result = await client(
            GetForumTopicsRequest(
                peer=entity,
                offset_date=offset_date,
                offset_id=offset_id,
                offset_topic=offset_topic,
                limit=page_limit,
            )
        )
        page = getattr(result, "topics", []) or []
        # ForumTopics carries a mix of ForumTopic and ForumTopicDeleted entries;
        # skip deleted ones (they have no .title).
        for topic in page:
            tid = getattr(topic, "id", None)
            title = getattr(topic, "title", None)
            if tid is None or title is None:
                continue
            topics[int(tid)] = title

        if not page or len(page) < page_limit:
            break
        last = page[-1]
        next_offset_topic = getattr(last, "id", None)
        next_offset_id = getattr(last, "top_message", 0) or 0
        next_offset_date = getattr(last, "date", None)
        if next_offset_topic is None or next_offset_topic == offset_topic:
            break
        offset_topic = int(next_offset_topic)
        offset_id = int(next_offset_id)
        offset_date = next_offset_date

    return topics


def _extract_topic_id(msg: Any) -> int | None:
    """Read a message's parent topic id from its reply_to header.

    Mirrors the field handling in ``filter_messages_by_subchat``:
    prefers ``reply_to_top_id``; falls back to ``reply_to_msg_id`` when
    the reply header is marked as ``forum_topic``.
    """
    if isinstance(msg, dict):
        reply_to = msg.get("reply_to")
    else:
        reply_to = getattr(msg, "reply_to", None)
        if reply_to is not None and hasattr(reply_to, "to_dict"):
            reply_to = reply_to.to_dict()

    if not reply_to:
        return None
    if not isinstance(reply_to, dict):
        return None

    top_id = reply_to.get("reply_to_top_id")
    if top_id is not None:
        try:
            return int(top_id)
        except (TypeError, ValueError):
            return None

    if reply_to.get("forum_topic"):
        msg_id = reply_to.get("reply_to_msg_id")
        if msg_id is not None:
            try:
                return int(msg_id)
            except (TypeError, ValueError):
                return None

    return None


def group_messages_by_topic(
    messages: List[Any], topics_map: Dict[int, str], *, preserve_ids: bool = False
) -> Dict[str, Tuple[str, List[Any]]]:
    """Bucket messages by parent forum topic.

    Returns a mapping ``{key: (title, [messages])}``. The key is the
    stringified topic id for known topics, or ``"general"`` for messages
    with no topic link or with a topic id missing from ``topics_map``.
    In an existing library an unavailable/deleted topic can still be matched
    to its numbered folder. Keep its ID when the forum header is explicit.
    """
    buckets: Dict[str, Tuple[str, List[Any]]] = {}
    for msg in messages:
        topic_id = _extract_topic_id(msg)
        if preserve_ids:
            mid = msg.get("id") if isinstance(msg, dict) else getattr(msg, "id", None)
            reply = (
                msg.get("reply_to") if isinstance(msg, dict) else getattr(msg, "reply_to", None)
            )
            forum = (
                reply.get("forum_topic")
                if isinstance(reply, dict)
                else getattr(reply, "forum_topic", None)
            )
            if mid in topics_map:
                topic_id = mid  # The topic-creation message has no reply header.
            elif forum is False or (not forum and topic_id not in topics_map):
                topic_id = None  # Ordinary reply threads belong to General.
            topic_id = topic_id or 1
            key = str(topic_id)
            title = topics_map.get(topic_id) or (
                GENERAL_TITLE if topic_id == 1 else f"topic_{topic_id}"
            )
        elif topic_id is not None and topic_id in topics_map:
            key = str(topic_id)
            title = topics_map[topic_id]
        else:
            key = GENERAL_KEY
            title = GENERAL_TITLE
        if key not in buckets:
            buckets[key] = (title, [])
        buckets[key][1].append(msg)
    return buckets


def annotate_forum_topic_titles(
    messages: List[Any], topics_map: Dict[int, str]
) -> None:
    """Stamp ``forum_topic_title`` onto each message that belongs to a known
    topic, in place.

    This lets the HTML/PDF export name a topic (and build its tab) even when the
    topic-create message falls outside a windowed download — the title is no
    longer derivable from the message stream alone. Only operates on dict
    messages (the serialized form).
    """
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        topic_id = _extract_topic_id(msg)
        if topic_id is None:
            action = msg.get("action")
            if (
                isinstance(action, dict)
                and action.get("_") == "MessageActionTopicCreate"
            ):
                topic_id = msg.get("id")
        if topic_id is not None and topic_id in topics_map:
            msg["forum_topic_title"] = topics_map[topic_id]


__all__ = [
    "GENERAL_KEY",
    "GENERAL_TITLE",
    "TopicDirectories",
    "annotate_forum_topic_titles",
    "fetch_forum_topics",
    "group_messages_by_topic",
    "slugify_topic",
]
