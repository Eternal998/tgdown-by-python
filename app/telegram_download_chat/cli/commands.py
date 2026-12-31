"""Implementation of CLI commands."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from telethon.tl.types import Channel, Chat, User

from telegram_download_chat.core import TelegramChatDownloader
from telegram_download_chat.core.citations import fetch_cited_messages
from telegram_download_chat.core.comments import (
    coerce_datetime,
    download_post_comments,
    get_linked_discussion,
)
from telegram_download_chat.core.completion import (
    _id_variants,
    _read_status_manifest,
    inspect_chat_completion,
    save_download_status,
)
from telegram_download_chat.core.media import GroupMediaIndex
from telegram_download_chat.core.stt import TranscriptCache, transcribe_messages
from telegram_download_chat.core.topics import (
    GENERAL_KEY,
    GENERAL_TITLE,
    TopicDirectories,
    fetch_forum_topics,
    group_messages_by_topic,
    slugify_topic,
)
from telegram_download_chat.core.unread import (
    UnreadError,
    UnreadState,
    count_unread_incoming,
    fetch_unread_state,
    filter_unread,
)
from telegram_download_chat.paths import get_relative_to_downloads_dir

from .arguments import CLIOptions


def _dedup_messages(messages: List[Any]) -> List[Any]:
    """Deduplicate messages by id, preserving original order.

    Comments fetched from a channel's linked discussion group keep their native
    discussion id, which lives in a separate id space from channel post ids and
    can collide with them. Such records carry a ``comment_of`` marker and are
    keyed by ``(comment_of, id)`` so a comment is never collapsed into a same-id
    post and re-fetched comments still dedupe against each other on resume.

    For non-comment ids, an unmarked real post always wins over an
    outside-window citation backfill (``cited_outside_window``) of the same id:
    when a later history walk downloads a post that an earlier run only had as a
    citation, the real record replaces the marker in place (rather than being
    shadowed by the first copy). Otherwise the stale marker would persist,
    permanently excluding that id from the ``--limit`` resume counter and making
    a widened run think one more real post is always missing.

    For comment records, a freshly-fetched copy carrying ``attachment_path``
    replaces a same-key copy that lacks one (e.g. a stale ``messages.json``
    comment saved before its media was downloaded). This mirrors the
    citation-replace precedent so resume runs finally surface the comment's
    media link in the HTML/JSON output. It never demotes: a kept comment that
    already has a path is left in place, and two comments that both have (or
    both lack) a path keep the first.
    """

    def _is_citation(m: Any) -> bool:
        return bool(
            m.get("cited_outside_window")
            if isinstance(m, dict)
            else getattr(m, "cited_outside_window", False)
        )

    def _has_attachment(m: Any) -> bool:
        return bool(
            m.get("attachment_path")
            if isinstance(m, dict)
            else getattr(m, "attachment_path", None)
        )

    seen: Dict[Any, int] = {}
    deduped: List[Any] = []
    for m in messages:
        if isinstance(m, dict):
            mid = m.get("id")
            comment_of = m.get("comment_of")
        else:
            mid = getattr(m, "id", None)
            comment_of = getattr(m, "comment_of", None)
        if mid is None:
            deduped.append(m)
            continue
        key = (comment_of, mid) if comment_of is not None else mid
        if key not in seen:
            seen[key] = len(deduped)
            deduped.append(m)
        elif _is_citation(deduped[seen[key]]) and not _is_citation(m):
            # Replace a previously kept citation marker with the real post.
            deduped[seen[key]] = m
        elif (
            comment_of is not None
            and not _has_attachment(deduped[seen[key]])
            and _has_attachment(m)
        ):
            # Resume: a re-fetched comment carrying attachment_path replaces a
            # stale same-key comment that lacks one, so its media link appears.
            deduped[seen[key]] = m
    return deduped


def _parse_date(value: Any) -> datetime | None:
    """Parse date from various formats to datetime."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def split_messages_by_date(messages: List[Any], split_by: str) -> Dict[str, List[Any]]:
    """Split messages by month or year based on message date.

    Channel comments are bucketed by their parent post's date (not their own),
    so a comment stays in the same file as the post it replies to and renders
    nested under it even when the comment was written in a later month/year.
    """

    def _comment_of(msg: Any) -> Any:
        return (
            msg.get("comment_of")
            if isinstance(msg, dict)
            else getattr(msg, "comment_of", None)
        )

    def _raw_date(msg: Any) -> Any:
        return msg.get("date") if isinstance(msg, dict) else getattr(msg, "date", None)

    def _msg_id(msg: Any) -> Any:
        return msg.get("id") if isinstance(msg, dict) else getattr(msg, "id", None)

    # Map each real channel post id -> its raw date so comments can inherit it.
    post_dates: Dict[Any, Any] = {}
    for msg in messages:
        if _comment_of(msg) is not None:
            continue
        mid = _msg_id(msg)
        if mid is not None:
            post_dates[mid] = _raw_date(msg)

    split_messages: Dict[str, List[Dict[str, Any]]] = {}
    for msg in messages:
        raw_date = _raw_date(msg)
        comment_of = _comment_of(msg)
        if comment_of is not None and comment_of in post_dates:
            raw_date = post_dates[comment_of]
        parsed_date = _parse_date(raw_date)
        if not parsed_date:
            continue

        try:
            # Convert to local timezone for consistent bucketing with render display
            local_date = parsed_date.astimezone()
            key = local_date.strftime("%Y-%m" if split_by == "month" else "%Y")
        except (ValueError, AttributeError):
            continue

        split_messages.setdefault(key, []).append(msg)
    return split_messages


def parse_subchat_id(subchat_id: str) -> int:
    """Return the thread root id from a ``--subchat`` value (id or t.me/c URL)."""
    if subchat_id.startswith("https://t.me/c/"):
        parts = subchat_id.strip("/").split("/")
        if len(parts) >= 3:
            try:
                return int(parts[-1])
            except ValueError as exc:
                raise ValueError(f"Invalid message ID in URL: {subchat_id}") from exc
        raise ValueError(f"Invalid Telegram chat URL format: {subchat_id}")
    try:
        return int(subchat_id)
    except ValueError as exc:
        raise ValueError(f"Invalid message ID format: {subchat_id}") from exc


def _reply_header(msg: Any) -> Dict[str, Any]:
    """Return a message's reply header as a dict (dict or Telethon message)."""
    if isinstance(msg, dict):
        reply_to = msg.get("reply_to")
    else:
        reply_to = getattr(msg, "reply_to", None)
        if reply_to is not None and hasattr(reply_to, "to_dict"):
            reply_to = reply_to.to_dict()
    return reply_to if isinstance(reply_to, dict) else {}


def filter_messages_by_subchat(messages: List[Any], subchat_id: str) -> List[Any]:
    """Keep a thread: its root message plus replies by reply_to_msg_id/top_id.

    Accepts JSON dicts and Telethon messages alike, since a live download mixes
    resumed partial-file dicts with freshly fetched messages.
    """
    target = str(parse_subchat_id(subchat_id))

    filtered = []
    for msg in messages:
        msg_id = msg.get("id") if isinstance(msg, dict) else getattr(msg, "id", None)
        if str(msg_id) == target:
            filtered.append(msg)
            continue
        reply_to = _reply_header(msg)
        if (
            str(reply_to.get("reply_to_msg_id")) == target
            or str(reply_to.get("reply_to_top_id")) == target
        ):
            filtered.append(msg)
    return filtered


def _message_text(msg: Any) -> str:
    """Extract plain text from a message (dict or Telethon object)."""
    if isinstance(msg, dict):
        text = msg.get("message") or msg.get("text") or ""
    else:
        d = msg.to_dict() if hasattr(msg, "to_dict") else {}
        text = d.get("message") or d.get("text") or ""
    if isinstance(text, list):
        text = "".join(
            part if isinstance(part, str) else part.get("text", "") for part in text
        )
    return str(text)


def filter_messages_by_keywords(messages: List[Any], keywords: List[str]) -> List[Any]:
    """Keep only messages whose text contains at least one keyword (case-insensitive)."""
    if not keywords:
        return messages
    kw_lower = [k.strip().lower() for k in keywords if k.strip()]
    if not kw_lower:
        return messages
    filtered = []
    for msg in messages:
        text = _message_text(msg).lower()
        if any(kw in text for kw in kw_lower):
            filtered.append(msg)
    return filtered


def analyze_keywords(
    keywords: List[str], messages: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Analyze messages for occurrences of keywords."""
    results: List[Dict[str, Any]] = []
    for kw in keywords:
        kw = kw.strip()
        if not kw:
            continue
        kw_lower = kw.lower()
        matches = []
        count = 0
        for msg in messages:
            text_str = _message_text(msg)
            if kw_lower in text_str.lower():
                count += 1
                sender = msg.get("from_id") or msg.get("sender_id") or {}
                if isinstance(sender, dict):
                    sender = (
                        sender.get("user_id")
                        or sender.get("channel_id")
                        or sender.get("chat_id")
                    )
                username = f"@{sender}" if sender else None
                peer = msg.get("peer_id") or msg.get("to_id") or {}
                if isinstance(peer, dict):
                    chat_id = (
                        peer.get("channel_id")
                        or peer.get("chat_id")
                        or peer.get("user_id")
                    )
                else:
                    chat_id = peer
                msg_id = msg.get("id")
                url = (
                    f"https://t.me/c/{chat_id}/{msg_id}" if chat_id and msg_id else None
                )
                matches.append({"username": username, "text": text_str, "url": url})
        results.append({"text": kw, "count": count, "messages": matches})
    return results


async def _run_with_status(
    task_coro: Any, logger: logging.Logger, message: str | None = None
):
    """Run a coroutine and show a status message if it takes more than 2 seconds."""
    task = asyncio.create_task(task_coro)
    try:
        done, pending = await asyncio.wait(
            [task], timeout=2.0, return_when=asyncio.FIRST_COMPLETED
        )
        if pending and not message:
            message = "Saving messages..."
            logger.info(message)
    except asyncio.CancelledError:
        task.cancel()
        raise
    return await task


async def save_messages_with_status(
    downloader: TelegramChatDownloader,
    messages: List[Any],
    output_file: str,
    sort_order: str = "asc",
    download_media: bool = False,
    export_html: bool = False,
    export_pdf: bool = False,
    chat_title: Optional[str] = None,
    media_placeholders: bool = False,
    html_media_links: bool = False,
    reactions: bool = False,
) -> None:
    """Save messages to JSON displaying a status message if slow."""
    return await _run_with_status(
        downloader.save_messages(
            messages,
            output_file,
            sort_order=sort_order,
            download_media=download_media,
            export_html=export_html,
            export_pdf=export_pdf,
            chat_title=chat_title,
            media_placeholders=media_placeholders,
            html_media_links=html_media_links,
            reactions=reactions,
        ),
        downloader.logger,
    )


async def save_txt_with_status(
    downloader: TelegramChatDownloader,
    messages: List[Any],
    txt_file: Path,
    sort_order: str = "asc",
    media_placeholders: bool = False,
    reactions: bool = False,
) -> int:
    """Save messages to a text file with progress output."""
    return await _run_with_status(
        downloader.save_messages_as_txt(
            messages,
            txt_file,
            sort_order,
            media_placeholders=media_placeholders,
            reactions=reactions,
        ),
        downloader.logger,
    )


def _earliest_post_date(messages: List[Any], post_ids: Sequence[Any]) -> Optional[Any]:
    """Return the earliest parseable ``date`` among the given in-window posts.

    Used as the date floor for the single discussion download. Returns ``None``
    when no post carries a parseable date (then the whole group is paged).
    """
    wanted = {int(pid) for pid in post_ids if pid is not None}
    dates = []
    for m in messages:
        mid = m.get("id") if isinstance(m, dict) else getattr(m, "id", None)
        if mid is None or int(mid) not in wanted:
            continue
        raw = m.get("date") if isinstance(m, dict) else getattr(m, "date", None)
        parsed = coerce_datetime(raw)
        if parsed is not None:
            dates.append(parsed)
    return min(dates) if dates else None


async def fetch_channel_comments(
    downloader: TelegramChatDownloader,
    chat_identifier: Any,
    messages: List[Any],
    args: CLIOptions,
    attachments_dir: Optional[Path] = None,
) -> List[Any]:
    """Fetch comments for downloaded channel posts when ``--comments`` is set.

    Returns a flat list of normalized comment dicts to append to ``messages``.
    Returns an empty list (with an info log) when the entity is not a broadcast
    channel or the channel has no linked discussion group.

    When ``--media`` is active, ``attachments_dir`` points at the chat's
    ``attachments/`` directory so comment attachments are downloaded there and
    each comment dict gets an ``attachment_path`` for JSON/HTML output.

    Comments are fetched in a single date-bounded pass over the linked discussion
    group (see :func:`download_post_comments`). There is no per-post checkpoint:
    an interrupted run simply re-downloads the discussion group on restart and the
    ``(comment_of, id)`` dedup (:func:`_dedup_messages`) keeps the re-mapped
    comments correct without duplicates — so resume is handled by the standard
    output-merge path, not a sidecar file.
    """
    if not getattr(args, "comments", False):
        return []

    entity = await downloader.get_entity(chat_identifier)
    if not getattr(entity, "broadcast", False):
        downloader.logger.info(
            "--comments only applies to broadcast channels; skipping comments"
        )
        return []

    linked = await get_linked_discussion(downloader, entity)
    if not linked:
        downloader.logger.info(
            "Channel has no linked discussion group; skipping comments"
        )
        return []

    # Only real, in-window channel posts get comments. Skip comment records
    # (``comment_of``) so we don't fetch "comments of comments", and skip
    # outside-window citation backfills (``cited_outside_window``): those are
    # fetched by id to populate a quote, not walked as part of the download, so
    # fetching their comment threads would push comment coverage past the posts
    # actually downloaded — matching the post-based resume cursor/count.
    # Bound post_ids and discussion floor by active date filters (--last-days / --min-date / --max-date)
    # so historical messages loaded from messages.json don't force re-scanning the entire discussion history!
    win_until_str = None
    if getattr(args, "last_days", None) is not None:
        base_str = getattr(args, "from_date", None) or datetime.utcnow().strftime("%Y-%m-%d")
        base_date = datetime.strptime(base_str, "%Y-%m-%d")
        win_until_str = (
            base_date - timedelta(days=max(0, args.last_days - 1))
        ).strftime("%Y-%m-%d")
    elif getattr(args, "until", None):
        win_until_str = args.until

    win_min_date = (
        coerce_datetime(f"{win_until_str} 00:00:00+00:00") if win_until_str else None
    )
    win_from_str = getattr(args, "from_date", None)
    win_max_date = (
        coerce_datetime(f"{win_from_str} 00:00:00+00:00") + timedelta(days=1)
        if win_from_str
        else None
    )

    post_ids = []
    for m in messages:
        if isinstance(m, dict) and (
            m.get("comment_of") is not None or m.get("cited_outside_window")
        ):
            continue
        mid = m.get("id") if isinstance(m, dict) else getattr(m, "id", None)
        if mid is None:
            continue
        if win_min_date is not None or win_max_date is not None:
            raw_dt = m.get("date") if isinstance(m, dict) else getattr(m, "date", None)
            mdt = coerce_datetime(raw_dt)
            if mdt is not None:
                if win_min_date is not None and mdt.date() < win_min_date.date():
                    continue
                if win_max_date is not None and mdt.date() >= win_max_date.date():
                    continue
        post_ids.append(mid)

    if not post_ids:
        downloader.logger.info("当前日期范围内没有需要抓评论的主贴，已跳过讨论区扫描。")
        return []

    # Date floor for the single discussion download: a comment is never older
    # than the post it replies to, so the earliest in-window post date bounds
    # the pass (optimization only — mapping still filters by post id).
    min_date = _earliest_post_date(messages, post_ids)
    if win_min_date is not None:
        min_date = max(min_date, win_min_date) if min_date is not None else win_min_date
    if min_date is not None:
        min_date = min_date - timedelta(minutes=5)

    downloader.logger.info(f"Fetching comments for {len(post_ids)} post(s)...")
    comments = await download_post_comments(
        downloader,
        linked,
        post_ids,
        min_date=min_date,
        limit=args.comments_limit,
        min_reactions=getattr(args, "comments_min_reactions", 0) or 0,
        download_media=bool(getattr(args, "media", False)),
        attachments_dir=attachments_dir,
    )
    downloader.logger.info(f"Fetched {len(comments)} comment(s)")

    return comments


async def fetch_outside_window_citations(
    downloader: TelegramChatDownloader,
    chat_identifier: Any,
    messages: List[Any],
) -> List[Any]:
    """Fetch messages cited by replies that fall outside the date window.

    Returns a flat list of fetched message objects to merge into ``messages`` so
    that citations are populated in JSON/TXT/HTML. Returns an empty list when no
    referenced message is missing (e.g. a full, unwindowed download).
    """
    entity = await downloader.get_entity(chat_identifier)
    return await fetch_cited_messages(downloader, entity, messages)


async def apply_transcriptions(
    downloader: TelegramChatDownloader,
    chat_identifier: Any,
    messages: List[Any],
    args: Any,
) -> None:
    """Transcribe voice messages and stash the results for ``save_messages``.

    Best-effort: any failure is logged and the export continues without
    transcripts. Results are keyed by media document id and read back in
    ``save_messages``, because Telethon's ``to_dict()`` drops attributes set on
    a raw message.
    """
    # Reset first: the downloader is reused across chats in multi-chat runs.
    downloader._transcripts = {}
    if not getattr(args, "stt", False) or not messages:
        return
    cache = None
    cache_path = (
        (downloader.config or {}).get("settings", {}).get("stt_cache_path")
        if getattr(downloader, "config", None)
        else None
    )
    if cache_path:
        cache = TranscriptCache(Path(cache_path))
    try:
        transcripts = await transcribe_messages(
            downloader, chat_identifier, messages, cache=cache
        )
    except Exception as exc:  # pragma: no cover - best-effort enrichment
        downloader.logger.warning(f"Failed to transcribe voice messages: {exc}")
        return
    # No summary line here: transcribe_messages already reports what it did,
    # and a count taken here cannot tell a fresh transcription from a cache hit.
    downloader._transcripts = transcripts


def _chat_type(entity: Any) -> str:
    if isinstance(entity, User):
        return "private"
    if isinstance(entity, Chat):
        return "group"
    if isinstance(entity, Channel):
        return "channel" if getattr(entity, "broadcast", False) else "supergroup"
    return "unknown"


async def _empty_result(
    downloader: TelegramChatDownloader, chat_identifier: Any, args: CLIOptions
) -> Dict[str, Any]:
    """The ``--results-json`` entry of a chat that saved no messages."""
    entity = await downloader.get_entity(chat_identifier)
    return {
        "chat_id": getattr(entity, "id", chat_identifier),
        "chat_title": await downloader.get_entity_full_name(chat_identifier),
        "chat_type": _chat_type(entity),
        "args": {"limit": args.limit} if args.limit else {},
        "messages": 0,
        "from": None,
        "to": None,
        "result_json": None,
        "result_txt": None,
        "keywords": [],
    }


async def _read_unread_state(
    downloader: TelegramChatDownloader, chat_identifier: Any, args: CLIOptions
) -> UnreadState:
    """Read where the unread part of the chat starts (``--unread``)."""
    entity = await downloader.get_entity(chat_identifier)
    if entity is None:
        raise UnreadError(f"Cannot resolve chat {chat_identifier}")
    topic_id = parse_subchat_id(args.subchat) if args.subchat else None
    state = await fetch_unread_state(downloader.client, entity, topic_id)
    where = f"topic {state.topic_id}" if state.topic_id is not None else "chat"
    if state.topics:
        where = f"{len(state.topics)} forum topic(s)"
    downloader.logger.info(
        f"Unread: {state.unread_count} message(s) in {where}, "
        f"after message {state.read_inbox_max_id}"
    )
    return state


def _drop_partial(downloader: TelegramChatDownloader, output_path: Path) -> None:
    """Remove a finished download's partial file when nothing is saved beside it."""
    partial = downloader.get_temp_file_path(output_path)
    if partial.exists() and not getattr(downloader, "_stop_requested", False):
        try:
            partial.unlink()
        except OSError:
            pass


def media_retry_output(result: Dict[str, Any]) -> Optional[Path]:
    """A free ``-o`` path beside the chat's export, to repeat a run that lost files.

    ``attachments/`` belongs to the export's folder, not to the file name, so a
    run with a new name there reuses the downloaded files and leaves the saved
    export untouched (``--overwrite`` would replace it with only what the command
    selects). ``--split topics`` is excluded: it ignores the name and rewrites
    each topic's own ``messages.json``, with its own ``attachments/``.
    """
    if result.get("result_topics"):
        return None
    saved = result.get("result_json")
    first = saved[0] if isinstance(saved, list) and saved else saved
    if not first or not isinstance(first, str):
        return None
    folder = Path(first).parent
    n = 1
    while True:
        stem = "messages_retry" if n == 1 else f"messages_retry_{n}"
        # ``<stem>_<period>`` are the files of --split month/year.
        if not (any(folder.glob(f"{stem}.*")) or any(folder.glob(f"{stem}_*"))):
            return folder / f"{stem}.json"
        n += 1


def media_failure_warning(result: Dict[str, Any]) -> str:
    """One log line for a chat whose ``--media`` files did not all download."""
    failed = result["failed_media"]
    ids = ", ".join(
        f"{f['id']} (comment)" if f.get("comment") else str(f["id"])
        for f in failed[:20]
    )
    more = f" and {len(failed) - 20} more" if len(failed) > 20 else ""
    chat = result.get("chat_title") or result.get("chat_id")
    text = (
        f"{len(failed)} media file(s) were not downloaded in {chat}; the messages "
        f"are saved. Message ids: {ids}{more}."
    )
    retry = media_retry_output(result)
    if retry is not None:
        path = f'"{retry}"' if " " in str(retry) else str(retry)
        text += (
            f" Repeat the command for this chat only with -o {path} (instead of any earlier -o): "
            "files already on disk are kept and the saved export is not changed."
        )
    return text


def _resolve_topic_dir_name(
    parent_dir: Path,
    title: str,
    key: Any,
    *,
    preserve_name: bool,
    directories: Optional[TopicDirectories] = None,
) -> str:
    """Use the existing library layout only when direct saving is enabled."""
    if not preserve_name:
        return GENERAL_KEY if key == GENERAL_KEY else slugify_topic(title, int(key))
    topic_id = 1 if key == GENERAL_KEY else int(key)
    directories = directories or TopicDirectories(parent_dir, {topic_id: title})
    return directories.resolve(title, topic_id)


async def process_chat_download(
    downloader: TelegramChatDownloader,
    chat_identifier: Any,
    args: CLIOptions,
    output_dir: Path,
) -> Dict[str, Any]:
    """Download a single chat and save messages with options."""
    safe_chat_name = await downloader.get_entity_name(chat_identifier)
    if not safe_chat_name:
        downloader.logger.error(
            f"Failed to get entity name for chat: {chat_identifier}"
        )
        return {"chat_id": chat_identifier, "error": "failed to resolve chat"}

    # Media failures are reported per chat, however many saves a chat takes.
    downloader._media_failures = {}
    downloader._skip_existing_dirs = [
        Path(p).expanduser()
        for p in (getattr(args, "skip_dirs", None) or [])
        if str(p).strip()
    ]
    downloader._external_media_index = None
    downloader._topic_media_aliases = {}
    downloader._group_media_index = None
    direct = bool(getattr(args, "no_attachments_dir", False))
    downloader._no_attachments_dir = direct
    in_place = False

    if args.output:
        output_path_user = Path(args.output).expanduser()
        in_place = direct and any(
            root.resolve() == output_path_user.parent.resolve()
            for root in downloader._skip_existing_dirs
        )
        if in_place:
            # Check the actual resolved chat before touching any existing
            # history, partial downloads or media in the selected library.
            if output_path_user.is_symlink():
                error = "接续目录中的导出文件是符号链接，请先核对目录。"
                downloader.logger.error(error)
                return {"chat_id": chat_identifier, "error": error}
            manifest = _read_status_manifest(output_path_user.parent) or {}
            previous_id = str(manifest.get("chat_id") or "")
            if previous_id:
                entity = await downloader.get_entity(chat_identifier)
                current_id = str(getattr(entity, "id", ""))
                if current_id not in _id_variants(previous_id):
                    error = "所选目录的下载记录属于其他聊天，请核对群组和目录。"
                    downloader.logger.error(error)
                    return {"chat_id": chat_identifier, "error": error}
        output_path_user = output_path_user.resolve()
        output_file = str(
            output_path_user.with_suffix(".json")
            if not output_path_user.suffix
            else output_path_user
        )
    else:
        chat_dir = output_dir / safe_chat_name
        stem = f"messages_subchat_{args.subchat}" if args.subchat else "messages"
        if args.unread:
            # Its own file: an unread snapshot replaces the output, and must
            # not overwrite the chat's full export.
            stem += "_unread"
        output_file = str(chat_dir / f"{stem}.json")
        # Ensure the chat directory exists early so partial files can be written
        chat_dir.mkdir(parents=True, exist_ok=True)

    unread_state: Optional[UnreadState] = None
    if args.unread:
        try:
            unread_state = await _read_unread_state(downloader, chat_identifier, args)
        except UnreadError as e:
            downloader.logger.error(str(e))
            return {"chat_id": chat_identifier, "error": str(e)}
        if unread_state.unread_count == 0:
            downloader.logger.info(
                f"No unread messages in {safe_chat_name}; nothing to download"
                + (
                    " (the chat is only marked as unread)"
                    if unread_state.unread_mark
                    else ""
                )
            )
            result = await _empty_result(downloader, chat_identifier, args)
            result.update(unread_state.to_result())
            result["unread_downloaded"] = 0
            return result

    # --unread's cursor comes from the dialog, so a non-None since_id also
    # keeps the existing output from being read and appended to below.
    since_id = (
        unread_state.read_inbox_max_id if unread_state is not None else args.since_id
    )
    existing_messages: List[Any] = []
    output_path = Path(output_file)
    # Serialized messages from a previous JSON / JSONL lack live media
    # references. Fetch the selected range again for in-place repairs, so
    # even old, missing files can be downloaded. Media .part files resume
    # independently in MediaMixin.
    refresh_media = in_place and args.media
    if refresh_media:
        downloader.logger.info("将重新核对所选范围的消息，跳过已有媒体并补下载缺失文件。")
    elif not args.overwrite and since_id is None and output_path.exists():
        try:
            with open(output_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    existing_messages = data
                    # Exclude comment records: their ids come from the linked
                    # discussion group, a different id space, and would poison
                    # the post-based resume cursor. Also exclude outside-window
                    # citation backfills, which are fetched by id rather than
                    # walked, so they must not move the cursor either.
                    ids = [
                        m.get("id")
                        for m in data
                        if isinstance(m, dict)
                        and "id" in m
                        and "comment_of" not in m
                        and not m.get("cited_outside_window")
                    ]
                    if ids:
                        since_id = max(ids)
                        downloader.logger.info(
                            f"Resuming: found {len(existing_messages)} existing messages "
                            f"(newest ID {since_id})"
                        )
        except Exception as e:  # pragma: no cover - just logging
            downloader.logger.warning(f"Failed to read existing file: {e}")

    if args.overwrite:
        downloader.logger.info("Overwrite mode: starting fresh download")
    elif not refresh_media and since_id is None and not existing_messages:
        downloader.logger.info("Starting new download")

    if args.overwrite:
        part_path = downloader.get_temp_file_path(output_path)
        if part_path.exists():
            part_path.unlink()

    download_kwargs = {
        "chat_id": chat_identifier,
        "request_limit": args.limit if args.limit > 0 else 100,
        "total_limit": args.limit if args.limit > 0 else 0,
        "output_file": output_file,
        "silent": False,
        "save_partial": not (args.overwrite or refresh_media),
    }
    # --last-days takes priority over --min-date; N days = base_date + (N-1) preceding days (inclusive)
    if args.last_days is not None:
        base_str = args.from_date or datetime.utcnow().strftime("%Y-%m-%d")
        base_date = datetime.strptime(base_str, "%Y-%m-%d")
        download_kwargs["until_date"] = (
            base_date - timedelta(days=max(0, args.last_days - 1))
        ).strftime("%Y-%m-%d")
    elif args.until:
        download_kwargs["until_date"] = args.until
    if args.from_date:
        download_kwargs["from_date"] = args.from_date
    # Backfill against a finite --limit counts real channel posts only: saved
    # comments live in a separate id space, and outside-window citation
    # backfills are fetched by id (not walked), so neither must make the limit
    # look already satisfied (matching the post-only resume cursor above).
    existing_post_count = sum(
        1
        for m in existing_messages
        if not (
            isinstance(m, dict)
            and (m.get("comment_of") is not None or m.get("cited_outside_window"))
        )
    )
    if since_id is not None:
        # Check whether existing messages already reach back past any active until_date cutoff:
        # if they do, there's no older history left inside the window to backfill, so keep
        # since_id to fetch strictly newer messages instead of resuming at a stale older cursor.
        existing_past_until = False
        until_str = download_kwargs.get("until_date")
        if until_str and existing_messages:
            until_dt_cut = datetime.strptime(until_str, "%Y-%m-%d").date()
            for em in existing_messages:
                if isinstance(em, dict) and (
                    em.get("comment_of") is not None or em.get("cited_outside_window")
                ):
                    continue
                edt = coerce_datetime(
                    em.get("date") if isinstance(em, dict) else getattr(em, "date", None)
                )
                if edt is not None and edt.date() < until_dt_cut:
                    existing_past_until = True
                    break

        if (
            unread_state is None
            and args.limit > 0
            and existing_post_count < args.limit
            and not existing_past_until
        ):
            downloader.logger.info(
                f"Need {args.limit - existing_post_count} more message(s), "
                f"continuing backwards"
            )
        else:
            download_kwargs["since_id"] = since_id

    if unread_state is not None and unread_state.topic_cursors:
        # Per-topic cursors drop messages after the fetch, so --limit is applied
        # once they are filtered, or the newest read topics could use it up.
        download_kwargs["total_limit"] = 0

    if args.subchat:
        # A supergroup thread (forum topic or reply thread) can be fetched
        # server-side instead of walking the whole chat. Not for broadcast
        # channels: their replies live in the linked discussion group, another
        # peer and id space. Other chats keep the full scan + filter below.
        thread_entity = await downloader.get_entity(chat_identifier)
        if isinstance(thread_entity, Channel) and getattr(
            thread_entity, "megagroup", False
        ):
            download_kwargs["reply_to"] = parse_subchat_id(args.subchat)
            downloader.logger.info(
                f"Downloading only thread {download_kwargs['reply_to']}"
            )

    messages = await downloader.download_chat(**download_kwargs)
    downloader.logger.debug(f"Downloaded {len(messages)} messages")

    if unread_state is not None:
        # min_id already bounds the fetch, but a leftover .part file, a thread
        # root added by reply_to, and (in a forum) the already-read topics
        # still bring in messages before the cursor that applies to them.
        messages = filter_unread(messages, unread_state)
        if args.limit > 0 and len(messages) > args.limit:
            messages = sorted(
                messages,
                key=lambda m: (m.get("id") if isinstance(m, dict) else m.id) or 0,
                reverse=True,
            )[: args.limit]
        downloader.logger.info(f"Kept {len(messages)} messages after the read cursor")

    if existing_messages:
        messages = _dedup_messages(existing_messages + messages)

    if args.comments and messages:
        # Under --media, download comment attachments into the same chat-level
        # attachments/ dir the post media uses (split-by-date files share one
        # parent dir, so this matches save_messages' attachments_dir too).
        comments_attachments_dir = (
            downloader.get_attachments_dir(Path(output_file)) if args.media else None
        )
        comments = await fetch_channel_comments(
            downloader,
            chat_identifier,
            messages,
            args,
            attachments_dir=comments_attachments_dir,
        )
        if comments:
            # Dedup so a resumed run doesn't accumulate comments already saved
            # in messages.json.
            messages = _dedup_messages(messages + comments)

    # Populate citations whose target falls outside the requested date window:
    # fetch any replied-to message ids that are referenced but not present.
    if messages:
        try:
            cited = await fetch_outside_window_citations(
                downloader, chat_identifier, messages
            )
        except Exception as exc:  # pragma: no cover - best-effort enrichment
            downloader.logger.warning(f"Failed to fetch cited messages: {exc}")
            cited = []
        if cited:
            # Mark backfilled citations so the --limit resume counter and the
            # post-based since_id cursor don't treat them as downloaded chat
            # posts. They are fetched by id (replies to in-window messages) and
            # would otherwise inflate ``existing_post_count`` past ``--limit`` on
            # a resumed run, stopping real backfill. Telethon's ``to_dict()``
            # drops unknown attributes, so the marker is also re-applied in
            # ``save_messages`` to survive serialization into messages.json.
            for c in cited:
                if isinstance(c, dict):
                    c["cited_outside_window"] = True
                else:
                    try:
                        c.cited_outside_window = True
                    except (AttributeError, TypeError):
                        pass
            messages = _dedup_messages(messages + cited)

    if args.subchat:
        messages = filter_messages_by_subchat(messages, args.subchat)
        downloader.logger.info(
            f"Filtered to {len(messages)} messages in subchat {args.subchat}"
        )

    # Keep third-party messages.json/.txt untouched in every topic folder.
    topic_stem = output_path.stem if direct and args.output else "messages"
    full_export_path: Optional[Path] = None
    if args.keywords:
        kw_list = [k.strip() for k in args.keywords.split(",") if k.strip()]
        if kw_list:
            messages = filter_messages_by_keywords(messages, kw_list)
            downloader.logger.info(
                f"Filtered to {len(messages)} messages matching keywords: {kw_list}"
            )
            topic_stem += "_keywords"
            if not args.output:
                # output_file is the chat's full export: the matches must not
                # replace it.
                full_export_path = output_path
                output_file = str(
                    output_path.with_name(f"{output_path.stem}_keywords.json")
                )

    await apply_transcriptions(downloader, chat_identifier, messages, args)

    msg_dates = [
        _parse_date(
            getattr(m, "date", None) if not isinstance(m, dict) else m.get("date")
        )
        for m in messages
    ]
    msg_dates = [d for d in msg_dates if d]
    first_date = min(msg_dates).strftime("%Y-%m-%d") if msg_dates else None
    last_date = max(msg_dates).strftime("%Y-%m-%d") if msg_dates else None

    keywords_data: List[Dict[str, Any]] = []
    if args.keywords:
        kw_list = [k.strip() for k in args.keywords.split(",") if k.strip()]
        serializable = [
            downloader.make_serializable(m.to_dict() if hasattr(m, "to_dict") else m)
            for m in messages
        ]
        keywords_data = analyze_keywords(kw_list, serializable)

    if not messages:
        downloader.logger.warning("No messages to save")
        if full_export_path:
            _drop_partial(downloader, full_export_path)
        result = await _empty_result(downloader, chat_identifier, args)
        if unread_state is not None:
            result.update(unread_state.to_result())
            result["unread_downloaded"] = 0
        return result

    full_chat_title = await downloader.get_entity_full_name(chat_identifier)

    # For forum supergroups, fetch topic titles up front so the HTML/PDF export
    # can name topics (and build tabs) even when their topic-create messages
    # fall outside a windowed download. Best-effort: a failure must not block
    # the export. save_messages() reads downloader._forum_topic_titles.
    downloader._forum_topic_titles = {}
    forum_entity = None
    topics_loaded = False
    try:
        forum_entity = await downloader.get_entity(chat_identifier)
        if getattr(forum_entity, "forum", False):
            downloader._forum_topic_titles = await fetch_forum_topics(
                downloader, forum_entity
            )
            topics_loaded = True
    except Exception as e:  # pragma: no cover - network/permission dependent
        downloader.logger.debug(f"Could not fetch forum topics: {e}")

    split_messages: Dict[str, List[Any]] = {}
    topic_dirs: Dict[str, Path] = {}
    try:
        if args.split == "topics":
            if args.subchat and not direct:
                raise ValueError("--split topics is incompatible with --subchat")

            entity = forum_entity or await downloader.get_entity(chat_identifier)
            if not getattr(entity, "forum", False):
                downloader.logger.warning(
                    "当前频道/群组未开启“话题(Forum)”模式，无法按话题拆分；"
                    "已自动改为标准合并保存，以保留本次下载的全部消息与媒体文件。"
                )
                await save_messages_with_status(
                    downloader,
                    messages,
                    output_file,
                    args.sort,
                    args.media,
                    export_html=args.export_html,
                    export_pdf=args.export_pdf,
                    chat_title=full_chat_title,
                    media_placeholders=args.media_placeholders,
                    html_media_links=args.html_media_links,
                    reactions=args.reactions,
                )
            else:
                topics_map = downloader._forum_topic_titles
                if not topics_loaded:
                    if direct:
                        downloader.logger.warning("未能获取话题名称，将按话题 ID 匹配目录。")
                    else:
                        topics_map = await fetch_forum_topics(downloader, entity)
                if args.subchat:
                    tid = parse_subchat_id(args.subchat)
                    title = topics_map.get(tid) or (
                        GENERAL_TITLE if tid == 1 else f"topic_{tid}"
                    )
                    grouped = {str(tid): (title, messages)}
                else:
                    grouped = group_messages_by_topic(
                        messages, topics_map, preserve_ids=direct
                    )
                output_path = Path(output_file)
                ext = output_path.suffix or ".json"
                directories = (
                    TopicDirectories(output_path.parent, topics_map) if direct else None
                )

                # Resolve every destination before writing the first topic so
                # ambiguous IDs cannot leave a partially updated library.
                for key, (title, _) in grouped.items():
                    slug = _resolve_topic_dir_name(
                        output_path.parent,
                        title,
                        key,
                        preserve_name=direct,
                        directories=directories,
                    )
                    topic_dirs[key] = output_path.parent / slug
                    if in_place and directories and (aliases := directories.aliases_for(slug)):
                        downloader._topic_media_aliases[topic_dirs[key]] = tuple(
                            output_path.parent / name for name in aliases
                        )
                        downloader.logger.info(
                            "话题 %s 的新文件保存到 %s，同时只读查重：%s",
                            key, slug, "、".join(aliases),
                        )

                if refresh_media:
                    downloader._group_media_index = GroupMediaIndex(output_path.parent)
                    if downloader._group_media_index.by_key:
                        downloader.logger.info(
                            "群根目录中有 %d 个带消息编号的文件，将核对编号、大小和扩展名。",
                            len(downloader._group_media_index.by_key),
                        )

                for key, (title, msgs) in grouped.items():
                    split_file = topic_dirs[key] / f"{topic_stem}{ext}"
                    await save_messages_with_status(
                        downloader,
                        msgs,
                        str(split_file),
                        args.sort,
                        args.media,
                        export_html=args.export_html,
                        export_pdf=args.export_pdf,
                        chat_title=f"{full_chat_title} / {title}",
                        media_placeholders=args.media_placeholders,
                        html_media_links=args.html_media_links,
                        reactions=args.reactions,
                    )
                    downloader.logger.info(
                        f"Saved {len(msgs)} messages to {split_file}"
                    )
                downloader.logger.info(
                    f"Saved {len(topic_dirs)} topic folders in {output_path.parent}"
                )
                # save_messages() cleans up only the per-topic partials; the
                # chat-level partial created during download is never paired
                # with a save_messages() call in topic mode, so clear it here.
                _drop_partial(downloader, output_path)
        elif args.split:
            split_messages = split_messages_by_date(messages, args.split)
            if not split_messages:
                downloader.logger.warning(
                    "No messages with valid dates found for splitting"
                )
                await save_messages_with_status(
                    downloader,
                    messages,
                    output_file,
                    args.sort,
                    args.media,
                    export_html=args.export_html,
                    export_pdf=args.export_pdf,
                    chat_title=full_chat_title,
                    media_placeholders=args.media_placeholders,
                    html_media_links=args.html_media_links,
                    reactions=args.reactions,
                )
            else:
                output_path = Path(output_file)
                base_name = output_path.stem
                ext = output_path.suffix
                for date_key, msgs in split_messages.items():
                    split_file = output_path.with_name(f"{base_name}_{date_key}{ext}")
                    await save_messages_with_status(
                        downloader,
                        msgs,
                        str(split_file),
                        args.sort,
                        args.media,
                        export_html=args.export_html,
                        export_pdf=args.export_pdf,
                        chat_title=full_chat_title,
                        media_placeholders=args.media_placeholders,
                        html_media_links=args.html_media_links,
                        reactions=args.reactions,
                    )
                    downloader.logger.info(
                        f"Saved {len(msgs)} messages to {split_file}"
                    )
                downloader.logger.info(
                    f"Saved {len(split_messages)} split files in {output_path.parent}"
                )
            # Only the per-period files are saved, so save_messages() never
            # clears the download's partial; a leftover would be resumed from.
            _drop_partial(downloader, Path(output_file))
        else:
            await save_messages_with_status(
                downloader,
                messages,
                output_file,
                args.sort,
                args.media,
                export_html=args.export_html,
                export_pdf=args.export_pdf,
                chat_title=full_chat_title,
                media_placeholders=args.media_placeholders,
                html_media_links=args.html_media_links,
                reactions=args.reactions,
            )
    except Exception as e:
        downloader.logger.exception(f"Failed to save messages: {e}")
        return {"chat_id": chat_identifier, "error": str(e)}

    if full_export_path:
        _drop_partial(downloader, full_export_path)

    entity = await downloader.get_entity(chat_identifier)
    chat_type = _chat_type(entity)

    # In split mode, list the actual per-period (or per-topic) files
    # instead of the unsuffixed base.
    if topic_dirs:
        output_path = Path(output_file)
        ext = output_path.suffix or ".json"
        json_paths = [str(d / f"{topic_stem}{ext}") for d in topic_dirs.values()]
        txt_paths = [str(d / f"{topic_stem}.txt") for d in topic_dirs.values()]
        result_json_value = json_paths
        result_txt_value = txt_paths
    elif args.split and split_messages:
        output_path = Path(output_file)
        base_name = output_path.stem
        ext = output_path.suffix
        json_paths = [
            str(output_path.with_name(f"{base_name}_{dk}{ext}"))
            for dk in split_messages
        ]
        txt_paths = [
            str(output_path.with_name(f"{base_name}_{dk}.txt")) for dk in split_messages
        ]
        result_json_value = json_paths
        result_txt_value = txt_paths
    else:
        result_json_value = output_file
        result_txt_value = str(Path(output_file).with_suffix(".txt"))

    result = {
        "chat_id": getattr(entity, "id", chat_identifier),
        "chat_title": full_chat_title,
        "chat_type": chat_type,
        "args": {"limit": args.limit} if args.limit else {},
        "messages": len(messages),
        "from": first_date,
        "to": last_date,
        "result_json": result_json_value,
        "result_txt": result_txt_value,
        "keywords": keywords_data,
    }
    if downloader._media_failures:
        result["failed_media"] = list(downloader._media_failures.values())
    if unread_state is not None:
        result.update(unread_state.to_result())
        result["unread_downloaded"] = count_unread_incoming(messages, unread_state)
    if topic_dirs:
        result["result_topics"] = [str(d) for d in topic_dirs.values()]
    if args.media:
        if topic_dirs:
            result["result_attachments"] = [
                str(downloader.get_attachments_dir(d / f"{topic_stem}{ext}"))
                for d in topic_dirs.values()
            ]
        else:
            attachments_dir = downloader.get_attachments_dir(Path(output_file))
            result["result_attachments"] = str(attachments_dir)
    if args.export_html:
        if topic_dirs:
            html_paths = [
                str(d / f"{topic_stem}.html")
                for d in topic_dirs.values()
                if (d / f"{topic_stem}.html").exists()
            ]
            if html_paths:
                result["result_html"] = html_paths
        elif args.split and split_messages:
            output_path = Path(output_file)
            base_name = output_path.stem
            html_paths = [
                str(output_path.with_name(f"{base_name}_{dk}.html"))
                for dk in split_messages
                if output_path.with_name(f"{base_name}_{dk}.html").exists()
            ]
            if html_paths:
                result["result_html"] = html_paths
        else:
            html_path = Path(output_file).with_suffix(".html")
            if html_path.exists():
                result["result_html"] = str(html_path)
    if args.export_pdf:
        if topic_dirs:
            pdf_paths = [
                str(d / f"{topic_stem}.pdf")
                for d in topic_dirs.values()
                if (d / f"{topic_stem}.pdf").exists()
            ]
            if pdf_paths:
                result["result_pdf"] = pdf_paths
        elif args.split and split_messages:
            output_path = Path(output_file)
            base_name = output_path.stem
            pdf_paths = [
                str(output_path.with_name(f"{base_name}_{dk}.pdf"))
                for dk in split_messages
                if output_path.with_name(f"{base_name}_{dk}.pdf").exists()
            ]
            if pdf_paths:
                result["result_pdf"] = pdf_paths
        else:
            pdf_path = Path(output_file).with_suffix(".pdf")
            if pdf_path.exists():
                result["result_pdf"] = str(pdf_path)

    # Persist local completion manifest so GUI can check whether all selected items finished.
    try:
        failures = getattr(downloader, "_media_failures", None) or {}
        comment_media_failed = sum(
            1 for key in failures if isinstance(key, tuple) and len(key) >= 2 and key[1]
        )
        post_media_failed = max(0, len(failures) - comment_media_failed)
        comments_count = sum(
            1
            for m in messages
            if isinstance(m, dict) and m.get("comment_of") is not None
        )
        posts_count = sum(
            1
            for m in messages
            if not (
                isinstance(m, dict)
                and (m.get("comment_of") is not None or m.get("cited_outside_window"))
            )
        )
        status_opts = {
            "media": bool(args.media),
            "no_attachments_dir": direct,
            "comments": bool(args.comments),
            "comments_limit": args.comments_limit,
            "html": bool(args.export_html),
            "pdf": bool(args.export_pdf),
            "limit": int(args.limit or 0),
            "last_days": int(args.last_days or 0),
            "min_date": getattr(args, "until", None) or "",
            "max_date": getattr(args, "from_date", None) or "",
            "subchat": getattr(args, "subchat", None) or "",
            "user": getattr(args, "user", None) or "",
            "split": getattr(args, "split", None) or "",
        }
        if topic_dirs:
            eff_split = "topics"
        elif args.split == "topics" and not getattr(entity, "forum", False):
            eff_split = ""
        else:
            eff_split = str(getattr(args, "split", None) or "")

        chat_dir_path = Path(output_file).parent
        if direct:
            exports = (
                result_json_value
                if isinstance(result_json_value, list)
                else [result_json_value]
            )
            status_opts["export_paths"] = [
                Path(path).relative_to(chat_dir_path).as_posix() for path in exports
            ]
        save_download_status(
            chat_dir_path,
            chat_id=getattr(entity, "id", chat_identifier),
            chat_title=full_chat_title,
            stopped=bool(getattr(downloader, "_stop_requested", False)),
            messages_total=len(messages),
            posts_count=posts_count,
            comments_count=comments_count,
            options=status_opts,
            media_failed_count=post_media_failed,
            comment_media_failed_count=comment_media_failed,
            effective_split=eff_split,
        )
        verdict = inspect_chat_completion(
            output_dir,
            str(chat_identifier),
            status_opts,
            chat_name=safe_chat_name,
            output_file=args.output or "",
        )
        downloader.logger.info(f"下载完整性核验: {verdict['headline']}")
        result["completion"] = verdict
    except Exception as exc:
        downloader.logger.debug(f"Failed to persist download status manifest: {exc}")

    return result


async def convert(
    downloader: TelegramChatDownloader, args: CLIOptions, downloads_dir: Path
) -> Dict[str, Any]:
    """Handle JSON to TXT conversion."""
    json_path = Path(args.chat)
    if not json_path.exists() and not json_path.is_absolute():
        json_path = downloads_dir / json_path
    if not json_path.exists():
        downloader.logger.error(f"File not found: {json_path}")
        return {"error": f"File not found: {json_path}"}

    downloader.logger.debug(f"Loading messages from JSON file: {json_path}")
    with open(json_path, "r", encoding="utf-8") as f:
        messages = json.load(f)

    if isinstance(messages, dict) and "about" in messages and "chats" in messages:
        messages = downloader.convert_archive_to_messages(
            messages, user_filter=args.user
        )

    txt_path = Path(json_path).with_suffix(".txt")
    if args.user:
        user_id = (
            args.user.replace("user", "") if args.user.startswith("user") else args.user
        )
        txt_path = txt_path.with_stem(f"{txt_path.stem}_user_{user_id}")

    if args.subchat:
        messages = filter_messages_by_subchat(messages, args.subchat)
        txt_path = (
            downloads_dir
            / f"{args.subchat_name or f'{txt_path.stem}_subchat_{args.subchat}'}{txt_path.suffix}"
        )
        downloader.logger.info(
            f"Filtered to {len(messages)} messages in subchat {args.subchat}"
        )

    msg_dates = [_parse_date(m.get("date")) for m in messages]
    msg_dates = [d for d in msg_dates if d]
    first_date = min(msg_dates).strftime("%Y-%m-%d") if msg_dates else None
    last_date = max(msg_dates).strftime("%Y-%m-%d") if msg_dates else None

    keywords_data: List[Dict[str, Any]] = []
    if args.keywords:
        kw_list = [k.strip() for k in args.keywords.split(",") if k.strip()]
        keywords_data = analyze_keywords(kw_list, messages)

    split_messages: Dict[str, List[Any]] = {}
    if args.split:
        split_messages = split_messages_by_date(messages, args.split)
        if not split_messages:
            downloader.logger.warning(
                "No messages with valid dates found for splitting"
            )
            saved = await save_txt_with_status(
                downloader,
                messages,
                txt_path,
                args.sort,
                media_placeholders=args.media_placeholders,
                reactions=args.reactions,
            )
            saved_relative = get_relative_to_downloads_dir(txt_path)
            downloader.logger.info(f"Saved {saved} messages to {saved_relative}")
        else:
            base_name = txt_path.stem
            ext = txt_path.suffix
            for date_key, msgs in split_messages.items():
                split_file = txt_path.with_name(f"{base_name}_{date_key}{ext}")
                saved = await save_txt_with_status(
                    downloader,
                    msgs,
                    split_file,
                    args.sort,
                    media_placeholders=args.media_placeholders,
                    reactions=args.reactions,
                )
                saved_relative = get_relative_to_downloads_dir(split_file)
                downloader.logger.info(f"Saved {saved} messages to {saved_relative}")
            downloader.logger.info(
                f"Saved {len(split_messages)} split files in {txt_path.parent}"
            )
    else:
        saved = await save_txt_with_status(
            downloader,
            messages,
            txt_path,
            args.sort,
            media_placeholders=args.media_placeholders,
            reactions=args.reactions,
        )
        saved_relative = get_relative_to_downloads_dir(txt_path)
        downloader.logger.info(f"Saved {saved} messages to {saved_relative}")

    # HTML / PDF export
    # Use parent directory name when JSON lives inside a chat folder (covers
    # messages.json, messages_2026-04.json, messages_subchat_123.json).
    # Fall back to the file stem for standalone JSON files.
    if json_path.stem == "messages" or json_path.stem.startswith("messages_"):
        chat_title = json_path.parent.name
    else:
        chat_title = json_path.stem
    # When running from inside the chat folder (e.g. `convert messages.json`),
    # parent.name is empty — fall back to the current working directory name.
    if not chat_title:
        chat_title = Path.cwd().name
    # Derive attachments_dir relative to the output HTML/PDF location,
    # not the input JSON, so media links work when --subchat redirects output.
    output_parent = txt_path.parent
    attachments_dir = output_parent / "attachments"
    if not attachments_dir.is_dir():
        # Fall back to JSON source directory if output dir has no attachments
        attachments_dir = json_path.parent / "attachments"
        if not attachments_dir.is_dir():
            attachments_dir = None
    html_ok = False
    pdf_ok = False

    # Build list of (messages, base_path) pairs for export.
    # When --split produced per-period TXT files, generate per-period HTML/PDF too.
    if args.split and split_messages:
        base_name = txt_path.stem
        export_pairs = [
            (msgs, txt_path.with_name(f"{base_name}_{date_key}.txt"))
            for date_key, msgs in split_messages.items()
        ]
    else:
        export_pairs = [(messages, txt_path)]

    for export_msgs, export_base in export_pairs:
        if args.export_html:
            html_path = export_base.with_suffix(".html")
            try:
                downloader.render_html(
                    export_msgs,
                    html_path,
                    attachments_dir,
                    chat_title,
                    media_links=args.html_media_links,
                )
                downloader.logger.info(
                    f"Saved HTML to {get_relative_to_downloads_dir(html_path)}"
                )
                html_ok = True
            except Exception as exc:
                downloader.logger.error(f"HTML export failed: {exc}")
        if args.export_pdf:
            pdf_path = export_base.with_suffix(".pdf")
            try:
                downloader.render_pdf(
                    export_msgs, pdf_path, attachments_dir, chat_title
                )
                downloader.logger.info(
                    f"Saved PDF to {get_relative_to_downloads_dir(pdf_path)}"
                )
                pdf_ok = True
            except Exception as exc:
                downloader.logger.error(f"PDF export failed: {exc}")

    downloader.logger.debug("Conversion completed successfully")
    # In split mode, list per-period TXT files instead of the unsuffixed base.
    if args.split and split_messages:
        base_name = txt_path.stem
        txt_paths = [
            str(txt_path.with_name(f"{base_name}_{dk}.txt")) for dk in split_messages
        ]
        result_txt_value = txt_paths
    else:
        result_txt_value = str(txt_path)

    result = {
        "chat_id": None,
        "chat_title": chat_title,
        "chat_type": "json",
        "args": {},
        "messages": len(messages),
        "from": first_date,
        "to": last_date,
        "result_json": str(json_path),
        "result_txt": result_txt_value,
        "keywords": keywords_data,
    }
    if html_ok:
        if args.split and split_messages:
            base_name = txt_path.stem
            html_paths = [
                str(txt_path.with_name(f"{base_name}_{dk}.html"))
                for dk in split_messages
                if txt_path.with_name(f"{base_name}_{dk}.html").exists()
            ]
            result["result_html"] = (
                html_paths if html_paths else str(txt_path.with_suffix(".html"))
            )
        else:
            result["result_html"] = str(txt_path.with_suffix(".html"))
    if pdf_ok:
        if args.split and split_messages:
            base_name = txt_path.stem
            pdf_paths = [
                str(txt_path.with_name(f"{base_name}_{dk}.pdf"))
                for dk in split_messages
                if txt_path.with_name(f"{base_name}_{dk}.pdf").exists()
            ]
            result["result_pdf"] = (
                pdf_paths if pdf_paths else str(txt_path.with_suffix(".pdf"))
            )
        else:
            result["result_pdf"] = str(txt_path.with_suffix(".pdf"))
    return result


async def folder(
    downloader: TelegramChatDownloader, args: CLIOptions, downloads_dir: Path
) -> List[Dict[str, Any]]:
    """Handle folder download mode."""
    folder_name = args.chat.split(":", 1)[1]
    folders = await downloader.list_folders()
    target = None
    for f in folders:
        title = getattr(f, "title", "")
        if hasattr(title, "text"):
            title = title.text
        if title == folder_name:
            target = f
            break
    if not target:
        downloader.logger.error(f"Folder not found: {folder_name}")
        return []

    folder_dir = downloads_dir / folder_name
    folder_dir.mkdir(parents=True, exist_ok=True)

    peers = []
    peers.extend(getattr(target, "pinned_peers", []) or [])
    peers.extend(getattr(target, "include_peers", []) or [])

    results = []
    for peer in peers:
        results.append(await process_chat_download(downloader, peer, args, folder_dir))

    return results


async def download(
    downloader: TelegramChatDownloader, args: CLIOptions, downloads_dir: Path
) -> Dict[str, Any]:
    """Handle normal chat download."""
    return await process_chat_download(downloader, args.chat, args, downloads_dir)


__all__ = [
    "_dedup_messages",
    "split_messages_by_date",
    "filter_messages_by_subchat",
    "parse_subchat_id",
    "analyze_keywords",
    "save_messages_with_status",
    "save_txt_with_status",
    "fetch_channel_comments",
    "fetch_outside_window_citations",
    "apply_transcriptions",
    "process_chat_download",
    "convert",
    "folder",
    "download",
]
