"""Offline coverage for exporting into a library created by another app."""

import json
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon.tl.types import (
    Document, DocumentAttributeFilename, Message, MessageMediaDocument,
    MessageReplyHeader, PeerChannel,
)
from telegram_download_chat.cli import commands
from telegram_download_chat.cli.arguments import CLIOptions
from telegram_download_chat.core import media
from telegram_download_chat.core.messages import MessagesMixin
from telegram_download_chat.core.topics import TopicDirectories, group_messages_by_topic


class OfflineChat(MessagesMixin, media.MediaMixin):
    _fetched_usernames_count = _fetched_chatnames_count = 0
    _stop_requested = False
    _premium_checked = True
    config = {"settings": {"fast_download": False}}
    client = None
    logger = logging.getLogger(__name__)

    def __init__(self):
        self.entity = SimpleNamespace(id=234, forum=True)
        self.get_entity = AsyncMock(return_value=self.entity)
        self.get_entity_name = AsyncMock(return_value="自动群名")
        self.get_entity_full_name = AsyncMock(return_value="自动群名")
        self._resolve_sender_display_name = AsyncMock(return_value="作者")
        self.download_chat = AsyncMock(return_value=[
            {"id": 25, "message": "新消息", "reply_to": {"forum_topic": True, "reply_to_top_id": 21}},
            {"id": 21, "message": "话题创建"},
        ])
        self.download_all_media = AsyncMock(return_value={})

    def get_temp_file_path(self, path):
        return path.with_suffix(".part.jsonl")

    def _get_recipient_id(self, msg):
        return None

    def _reload_hot_settings(self, force=False):
        pass


class ExistingTopicsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "别人软件的群组"
        self.folder.mkdir()
        self.downloader = OfflineChat()
        self.enterContext(patch.object(commands, "fetch_outside_window_citations", return_value=[]))
        self.enterContext(patch("telegram_download_chat.paths.get_downloads_dir", return_value=self.folder))
        self.args = CLIOptions(
            output=str(self.folder / "tgdown_messages.json"),
            media=True, no_attachments_dir=True, skip_dirs=[str(self.folder)], split="topics",
        )

    async def run_chat(self):
        with patch.object(commands, "fetch_forum_topics", return_value={21: "话题新名"}) as fetch:
            result = await commands.process_chat_download(
                self.downloader, "-100234", self.args, self.folder.parent
            )
        self.assertLessEqual(fetch.await_count, 1)
        return result

    async def test_reuse_renamed_topic_and_preserve_existing_exports(self):
        topic = self.folder / "旧话题 (21)"
        (topic / "videos").mkdir(parents=True)
        old = [topic / f"messages.{ext}" for ext in ("json", "txt", "html", "pdf", "part.jsonl")]
        old.append(self.folder / "messages.part.jsonl")
        for path in old:
            path.write_bytes(b"keep")
        result = await self.run_chat()
        self.assertEqual(result["result_json"], [str(topic / "tgdown_messages.json")])
        self.assertEqual(result["result_attachments"], [str(topic)])
        self.assertEqual(self.downloader.download_all_media.await_args.args[1], topic)
        self.assertFalse((topic / "attachments").exists())
        self.assertFalse((self.folder / "自动群名").exists())
        self.assertTrue((topic / "tgdown_messages.txt").is_file())
        self.assertTrue(all(p.read_bytes() == b"keep" for p in old))
        status = json.loads((self.folder / ".download_status.json").read_text("utf-8"))
        self.assertEqual(status["options"]["export_paths"], ["旧话题 (21)/tgdown_messages.json"])
        self.assertTrue(status["options"]["no_attachments_dir"])

    async def test_subchat_and_plain_topic_name(self):
        self.args.subchat = "https://t.me/c/234/21"
        self.args.output = str(self.folder / "tgdown_messages_subchat_21.json")
        topic = self.folder / "话题新名"
        topic.mkdir()
        result = await self.run_chat()
        self.assertEqual(result["result_json"], [str(topic / "tgdown_messages_subchat_21.json")])
        self.assertEqual(result["messages"], 2)

    async def test_full_media_repair_rechecks_old_messages_and_downloads_only_missing(self):
        # Exercise the real grouping, skip index, downloader and JSON/TXT writers.
        # Only the Telegram history and the actual file transfer are simulated.
        del self.downloader.download_all_media
        videos = self.folder / "旧标题 (21)" / "videos"
        videos.mkdir(parents=True)
        original = videos / "old.mp4"
        original.write_bytes(b"original")
        output = Path(self.args.output)
        output.write_text('[{"id": 100, "media": {}}]', encoding="utf-8")
        transfers = []

        async def transfer(client, doc, fh, **kwargs):
            transfers.append(doc.id)
            fh.write(b"new file")

        def message(mid, filename):
            doc = Document(
                id=mid, access_hash=0, file_reference=b"", date=None, dc_id=1,
                mime_type="video/mp4", size=8, attributes=[DocumentAttributeFilename(filename)],
            )
            return Message(
                id=mid, peer_id=PeerChannel(234), message=filename,
                reply_to=MessageReplyHeader(forum_topic=True, reply_to_top_id=21),
                media=MessageMediaDocument(document=doc),
            )

        self.downloader.download_chat.return_value = [message(26, "old.mp4"), message(28, "new.mp4")]
        with patch.object(media, "fast_download_file", transfer):
            result = await self.run_chat()
            kwargs = self.downloader.download_chat.await_args.kwargs
            self.assertIsNone(kwargs.get("since_id"))
            self.assertFalse(kwargs["save_partial"])
            self.assertEqual(result["completion"]["state"], "complete", result)
            self.assertEqual(transfers, [28])
            self.assertEqual(original.read_bytes(), b"original")
            repaired = videos / "28_new.mp4"
            self.assertEqual(repaired.read_bytes(), b"new file")
            await self.run_chat()
            self.assertEqual(transfers, [28])
            repaired.unlink()
            await self.run_chat()
            self.assertEqual(transfers, [28, 28])
            self.assertEqual(repaired.read_bytes(), b"new file")

    async def test_default_download_retains_cursor_and_attachments(self):
        self.downloader.entity.forum = False
        self.args = CLIOptions(output=str(self.folder / "messages.json"), media=True)
        Path(self.args.output).write_text('[{"id": 10}]', encoding="utf-8")
        result = await self.run_chat()
        kwargs = self.downloader.download_chat.await_args.kwargs
        self.assertEqual(kwargs["since_id"], 10)
        self.assertTrue(kwargs["save_partial"])
        self.assertEqual(result["result_attachments"], str(self.folder / "attachments"))

    async def test_non_forum_saves_directly_under_group(self):
        self.downloader.entity.forum = False
        Path(self.args.output).write_text('[{"id": 60}]', encoding="utf-8")
        result = await self.run_chat()
        self.assertEqual(result["result_json"], self.args.output)
        self.assertEqual(result["result_attachments"], str(self.folder))
        self.assertEqual(self.downloader.download_all_media.await_args.args[1], self.folder)
        self.assertNotIn("since_id", self.downloader.download_chat.await_args.kwargs)

    async def test_ambiguous_ids_stop_before_any_topic_is_updated(self):
        (self.folder / "第一版 (21)").mkdir()
        (self.folder / "第二版 (21)").mkdir()
        self.downloader.download_chat.return_value.insert(0, {"id": 30, "message": "General"})
        with self.assertLogs(__name__, level="ERROR"):
            result = await self.run_chat()
        self.assertIn("多个文件夹", result["error"])
        self.assertEqual(list(self.folder.rglob("*.json")), [])
        self.downloader.download_all_media.assert_not_awaited()

    async def test_placeholder_and_named_folder_share_media_but_write_only_to_named(self):
        del self.downloader.download_all_media
        topic = self.folder / "作品 (101)"
        placeholder = self.folder / "Topic (101)"
        other = self.folder / "作品 (102)"
        for directory in (topic, placeholder, other):
            (directory / "videos").mkdir(parents=True)
        first = placeholder / "videos" / ("Clip (1)_51001_" + "ab" * 16 + ".mp4")
        second = topic / "videos" / "51002_test.mp4"
        third = other / "videos" / "51003_test.mp4"
        flat = self.folder / "videos" / ("旧名_51004_" + "ba" * 16 + ".mp4")
        flat.parent.mkdir()
        for file in (first, second, third, flat):
            file.write_bytes(b"original")

        def message(mid):
            doc = Document(
                id=mid, access_hash=0, file_reference=b"", date=None, dc_id=1,
                mime_type="video/mp4", size=8, attributes=[DocumentAttributeFilename("test.mp4")],
            )
            return Message(
                id=mid, peer_id=PeerChannel(234), message="test",
                reply_to=MessageReplyHeader(forum_topic=True, reply_to_top_id=101),
                media=MessageMediaDocument(document=doc),
            )

        transfers = []

        async def transfer(client, doc, fh, **kwargs):
            transfers.append(doc.id)
            fh.write(b"new file")

        self.downloader.download_chat.return_value = [message(n) for n in (51001, 51002, 51003, 51004)]
        with patch.object(media, "fast_download_file", transfer):
            for _ in range(2):
                result = await self.run_chat()  # Topic 101 is missing from the remote title map.
                self.assertEqual(result["completion"]["state"], "complete", result)
                self.assertEqual(result["completion"]["stats"]["media_ok"], 4)
                self.assertEqual(transfers, [51003])
        export = topic / "tgdown_messages.json"
        self.assertEqual(result["result_json"], [str(export)])
        refs = {msg["id"]: msg["attachment_path"] for msg in json.loads(export.read_text("utf-8"))}
        self.assertEqual(refs[51001], f"../Topic (101)/videos/{first.name}")
        self.assertEqual(refs[51002], "videos/51002_test.mp4")
        self.assertEqual(refs[51004], f"../videos/{flat.name}")
        self.assertEqual((topic / refs[51003]).read_bytes(), b"new file")
        self.assertEqual([p for p in placeholder.rglob("*") if p.is_file()], [first])
        self.assertTrue(all(f.read_bytes() == b"original" for f in (first, second, third, flat)))

    def test_matching_titles_prefer_named_folder_and_keep_numbered_siblings_isolated(self):
        for name in ("Topic (101)", "旧名（101）", "Topic (102)", "新名 (102)", "Topic (103)"):
            (self.folder / name).mkdir()
        dirs = TopicDirectories(self.folder, {})
        self.assertEqual(dirs.resolve("改名后", 101), "旧名（101）")
        self.assertEqual(dirs.resolve("topic_102", 102), "新名 (102)")
        self.assertEqual(dirs.resolve("改名后", 103), "Topic (103)")
        self.assertEqual(dirs.aliases_for("旧名（101）"), ("Topic (101)",))
        self.assertEqual(dirs.aliases_for("不存在 (101)"), ())
        (self.folder / "New（101）").mkdir()
        dirs = TopicDirectories(self.folder, {})
        self.assertEqual(dirs.resolve("new", 101), "New（101）")
        with self.assertRaisesRegex(ValueError, "多个文件夹"):
            dirs.resolve("topic_101", 101)

    async def test_never_mix_chat_histories(self):
        manifest = self.folder / ".download_status.json"
        manifest.write_text('{"chat_id":"999"}', encoding="utf-8")
        with self.assertLogs(__name__, level="ERROR"):
            result = await self.run_chat()
        self.assertIn("其他聊天", result["error"])
        self.downloader.download_chat.assert_not_awaited()
        self.assertEqual(list(self.folder.iterdir()), [manifest])

    def test_sanitized_names_and_numbered_siblings(self):
        (self.folder / "项目_A").mkdir()
        (self.folder / "旧标题（8）").mkdir()
        (self.folder / "综合 (1)").mkdir()
        directories = TopicDirectories(self.folder, {7: "项目/A", 8: "新标题"})
        self.assertEqual(directories.resolve("项目/A", 7), "项目_A")
        self.assertEqual(directories.resolve("新标题", 8), "旧标题（8）")
        self.assertEqual(directories.resolve("General", 1), "综合 (1)")
        self.assertEqual(directories.resolve("测试", 9), "测试 (9)")

    def test_duplicate_names_get_separate_directories(self):
        (self.folder / "A_B").mkdir()
        topics = {2: "a/b", 3: "A:B", 4: "CON", 5: ".."}
        directories = TopicDirectories(self.folder, topics)
        self.assertEqual(directories.resolve(topics[2], 2), "a_b (2)")
        self.assertEqual(directories.resolve(topics[3], 3), "A_B (3)")
        self.assertEqual(directories.resolve(topics[4], 4), "_CON")
        self.assertEqual(directories.resolve(topics[5], 5), "topic_5")

    def test_missing_topic_title_and_general_reply(self):
        messages = [
            {"id": 99, "reply_to": {"forum_topic": True, "reply_to_top_id": 77}},
            {"id": 102, "reply_to": {"forum_topic": False, "reply_to_top_id": 82}},
        ]
        grouped = group_messages_by_topic(messages, {}, preserve_ids=True)
        self.assertEqual(set(grouped), {"77", "1"})
        self.assertEqual(set(group_messages_by_topic(messages, {})), {"general"})
