"""Offline coverage for resuming downloads inside another exporter's folder."""

import ctypes
import errno
import json
import logging
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from telethon.tl.types import Document, DocumentAttributeFilename, MessageMediaDocument
from telegram_download_chat.core import media


class OfflineMedia(media.MediaMixin):
    logger = logging.getLogger(__name__)
    client = None
    config = {"settings": {"fast_download": False}}
    _premium_checked = True
    _stop_requested = False
    _no_attachments_dir = True

    def _reload_hot_settings(self, force=False):
        pass  # Do not load the user's live settings.


def message(mid, name, size=8, mime="video/mp4"):
    doc = Document(
        id=mid * 100, access_hash=0, file_reference=b"", date=None,
        mime_type=mime, size=size, dc_id=1, attributes=[DocumentAttributeFilename(name)],
    )
    return SimpleNamespace(id=mid, media=MessageMediaDocument(document=doc))


class ExistingMediaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.group = Path(temp.name) / "测试群"
        self.topic = self.group / "话题 (123)"
        self.videos = self.topic / "视频"
        self.videos.mkdir(parents=True)
        self.downloader = OfflineMedia()
        self.downloader._skip_existing_dirs = [self.group]
        self.transfers = []

        async def transfer(client, doc, fh, *, file_size, start_offset, **kwargs):
            self.transfers.append((doc.id, start_offset))
            fh.write(b"x" * (file_size - start_offset))

        fake = patch.object(media, "fast_download_file", transfer)
        fake.start()
        self.addCleanup(fake.stop)

    async def test_reuse_original_names_and_preserve_category_spelling(self):
        (self.videos / "已有.MP4").write_bytes(b"12345678")
        (self.videos / "12 - 本地名.m4v").write_bytes(b"abcdefgh")
        (self.topic / "Photos").mkdir()
        (self.topic / "文档").mkdir()
        (self.topic / "音频").mkdir()
        results = await self.downloader.download_all_media([
            message(11, "已有.mp4"), message(12, "改名.mp4"), message(13, "新增.mp4"),
            message(14, "新图.jpg", mime="image/jpeg"),
            message(15, "记录.pdf", mime="application/pdf"),
            message(16, "声音.mp3", mime="audio/mpeg"),
        ], self.topic)
        self.assertEqual(results, {
            "11": "视频/已有.MP4", "12": "视频/12 - 本地名.m4v", "13": "视频/13_新增.mp4",
            "14": "Photos/14_新图.jpg", "15": "文档/15_记录.pdf", "16": "音频/16_声音.mp3",
        })
        self.assertEqual(self.downloader._media_stats.cached_files, 2)
        self.assertEqual(len(self.transfers), 4)
        self.assertTrue(all((self.topic / rel).is_file() for rel in results.values()))
        self.assertFalse((self.topic / "videos").exists())

    async def test_third_party_media_identifiers_require_size_and_type(self):
        (self.videos / "[72] 旧名.mp4").write_bytes(b"12345678")
        (self.videos / "video_5912345678901234567.mp4").write_bytes(b"12345678")
        renamed = message(73, "新名.mp4")
        renamed.media.document.id = 5912345678901234567
        results = await self.downloader.download_all_media([message(72, "a.mp4"), renamed], self.topic)
        self.assertEqual(results["72"], "视频/[72] 旧名.mp4")
        self.assertEqual(results["73"], "视频/video_5912345678901234567.mp4")
        self.assertFalse(self.transfers)
        index = self.downloader._external_media_index
        self.assertIsNone(index.match("73", "a.mp4", 9, media_id=renamed.media.document.id))
        self.assertIsNone(index.match("73", "a.jpg", 8, media_id=renamed.media.document.id))

    async def test_no_size_only_match_or_cross_topic_skip(self):
        size = 65536
        (self.videos / "unrelated.mp4").write_bytes(b"a" * size)
        other = self.group / "别的话题" / "videos"
        other.mkdir(parents=True)
        (other / "5_a.mp4").write_bytes(b"b" * size)
        result = await self.downloader.download_all_media([message(5, "a.mp4", size)], self.topic)
        self.assertEqual(result, {"5": "视频/5_a.mp4"})
        self.assertEqual(self.transfers, [(500, 0)])
        self.assertEqual((other / "5_a.mp4").read_bytes(), b"b" * size)

    def test_third_party_id_before_hex_suffix_takes_priority_over_numeric_title(self):
        file = self.videos / ("2024_旅行_51001_" + "a1B2" * 8 + ".MP4")
        file.write_bytes(b"12345678")
        (self.videos / ("test_51002_" + "a1" * 16 + ".mp4.part")).write_bytes(b"12345678")
        (self.videos / "test_51003_ab12.mp4").write_bytes(b"12345678")
        index = media.ExternalMediaIndex([self.topic], in_place=True)
        self.assertEqual(index.match("51001", "other.mp4", 8)[0], file)
        self.assertIsNone(index.match("51001", "other.mp4", 7))
        self.assertIsNone(index.match("51001", "other.mp4", 0))
        self.assertIsNone(index.match("51001", "other.jpg", 8))
        for mid in ("2024", "51002", "51003"):
            self.assertIsNone(index.match(mid, "other.mp4", 8))

    async def test_group_root_requires_tagged_message_id_size_and_extension(self):
        docs = self.group / "documents"
        docs.mkdir()
        flat = docs / ("test_123_" + "c0" * 16 + ".rar")
        flat.write_bytes(b"original")
        (docs / "unrelated.mp4").write_bytes(b"original")
        self.downloader._group_media_index = media.GroupMediaIndex(self.group)
        result = await self.downloader.download_all_media([
            message(123, "a.rar", mime="application/x-rar-compressed"),
            message(124, "b.rar", mime="application/octet-stream"),
            message(125, "unrelated.mp4"),
        ], self.topic)
        self.assertEqual(result["123"], f"../documents/{flat.name}")
        self.assertEqual(result["124"], "documents/124_b.rar")
        self.assertEqual(result["125"], "视频/125_unrelated.mp4")
        index = self.downloader._external_media_index
        self.assertIsNone(index.match("123", "a.rar", 7))
        self.assertIsNone(index.match("123", "a.mp4", 8))
        self.assertIsNone(index.match("126", "a.rar", 8))
        self.assertEqual(flat.read_bytes(), b"original")

    async def test_incomplete_final_and_foreign_part_are_not_overwritten(self):
        original = {
            "1_clip.mp4": b"short", "2_clip.mp4": b"", "3_clip.mp4.part": b"temp",
            "4_clip.mp4.part": b"temp", "4_clip.mp4.part.meta": b'{"id":1,"size":8}',
            "5_clip.mp4": b"12345678", "5_clip.mp4.aria2": b"",
        }
        for name, data in original.items():
            (self.videos / name).write_bytes(data)
        messages = [message(n, "clip.mp4") for n in range(1, 6)]
        results = await self.downloader.download_all_media(messages, self.topic)
        self.assertEqual(len(results), 5)
        self.assertEqual(len(self.transfers), 5)
        for name, data in original.items():
            self.assertEqual((self.videos / name).read_bytes(), data)
        for rel in results.values():
            self.assertEqual((self.topic / rel).read_bytes(), b"xxxxxxxx")
        self.downloader._external_media_index = None  # Fresh process, repeat the request.
        self.assertEqual(await self.downloader.download_all_media(messages, self.topic), results)
        self.assertEqual(len(self.transfers), 5)

    async def test_valid_partial_still_resumes(self):
        size = 2 * 1024 * 1024
        offset = media.ParallelTransferrer.get_part_size(size)
        part = self.videos / "7_clip.mp4.part"
        part.write_bytes(b"a" * offset)
        meta = part.with_name(part.name + ".meta")
        meta.write_text(json.dumps({"id": 700, "size": size}), encoding="utf8")
        results = await self.downloader.download_all_media([message(7, "clip.mp4", size)], self.topic)
        self.assertEqual(self.transfers, [(700, offset)])
        self.assertEqual((self.topic / results["7"]).read_bytes(), b"a" * offset + b"x" * (size - offset))
        self.assertFalse(part.exists())
        self.assertFalse(meta.exists())

    async def test_another_program_wins_race_without_being_overwritten(self):
        final = self.videos / "8_movie.mp4"

        async def transfer(client, doc, fh, **kwargs):
            final.write_bytes(b"other")
            fh.write(b"xxxxxxxx")

        with patch.object(media, "fast_download_file", transfer), self.assertLogs(level="WARNING"):
            results = await self.downloader.download_all_media([message(8, "movie.mp4")], self.topic)
        self.assertFalse(results)
        self.assertEqual(self.downloader._media_stats.failed_files, 1)
        self.assertEqual(final.read_bytes(), b"other")
        self.assertEqual((self.videos / "8_movie.mp4.part").read_bytes(), b"xxxxxxxx")

    @unittest.skipUnless(sys.platform == "linux", "Linux renameat2")
    def test_linux_publish_never_replaces_concurrent_file(self):
        part = self.videos / "影片.mp4.part"
        final = self.videos / "影片.mp4"
        part.write_bytes(b"new")
        final.write_bytes(b"other")
        with self.assertRaises(FileExistsError):
            media._publish_posix(part, final)
        self.assertEqual(final.read_bytes(), b"other")
        self.assertEqual(part.read_bytes(), b"new")
        final.unlink()
        media._publish_posix(part, final)
        self.assertFalse(part.exists())
        self.assertEqual(final.read_bytes(), b"new")

    def test_hard_link_fallback_is_also_exclusive(self):
        def unsupported(*args):
            ctypes.set_errno(errno.EINVAL)
            return -1

        part = self.videos / "clip.mp4.part"
        final = self.videos / "clip.mp4"
        part.write_bytes(b"new")
        final.write_bytes(b"other")
        with patch.object(media, "_linux_renameat2", return_value=unsupported):
            with self.assertRaises(FileExistsError):
                media._publish_posix(part, final)
            self.assertEqual(final.read_bytes(), b"other")
            self.assertEqual(part.read_bytes(), b"new")
            final.unlink()
            media._publish_posix(part, final)
            self.assertEqual(final.read_bytes(), b"new")
            self.assertFalse(part.exists())

    @unittest.skipUnless(os.name == "posix", "POSIX shared downloads")
    async def test_unsupported_mount_preserves_part_and_metadata_without_redownload(self):
        part = self.videos / "9_movie.mp4.part"
        meta = part.with_name(part.name + ".meta")
        with (
            patch.object(media, "_linux_renameat2", return_value=None),
            patch.object(os, "link", side_effect=OSError(errno.EOPNOTSUPP, "unsupported")),
            self.assertLogs(level="WARNING") as warnings,
        ):
            results = await self.downloader.download_all_media([message(9, "movie.mp4")], self.topic)
        self.assertFalse(results)
        self.assertIn("已保留断点", "".join(warnings.output))
        self.assertEqual(self.transfers, [(900, 0)])
        self.assertEqual(part.read_bytes(), b"xxxxxxxx")
        self.assertEqual(json.loads(meta.read_text(encoding="utf8"))["id"], 900)
        self.assertFalse((self.videos / "9_movie.mp4").exists())
        results = await self.downloader.download_all_media([message(9, "movie.mp4")], self.topic)
        self.assertEqual(results, {"9": "视频/9_movie.mp4"})
        self.assertEqual(self.transfers, [(900, 0)])
        self.assertFalse(meta.exists())

    async def test_synthetic_media_does_not_replace_another_clients_file(self):
        original = self.downloader._serialize_synthetic_media
        target = self.topic / "other" / "10_dice_1f3b2_3.json"

        def simultaneous_writer(obj, path, **kwargs):
            path.write_bytes(b"other")
            return original(obj, path, **kwargs)

        msg = SimpleNamespace(id=10, media=media.MessageMediaDice(value=3, emoticon="🎲"))
        with patch.object(self.downloader, "_serialize_synthetic_media", simultaneous_writer), self.assertLogs(level="WARNING"):
            results = await self.downloader.download_all_media([msg], self.topic)
        self.assertFalse(results)
        self.assertEqual(target.read_bytes(), b"other")
        self.assertEqual(self.downloader._media_stats.failed_files, 1)

    async def test_windows_invalid_characters_match_sanitized_filename(self):
        (self.videos / "one_two.mp4").write_bytes(b"12345678")
        results = await self.downloader.download_all_media(
            [message(1, "one:two.mp4"), message(2, "three?four.mp4")], self.topic
        )
        self.assertEqual(results, {"1": "视频/one_two.mp4", "2": "视频/2_three_four.mp4"})
        self.assertEqual(self.transfers, [(200, 0)])

    def test_summary_ignores_partials_and_metadata(self):
        for name in ("a.part", "b.part.meta", "c.crdownload", "messages.json", "a.part.jsonl",
                     "d.tmp", "tgdown_messages.json", "new.mp4", "new.mp4.aria2", "old.mp4"):
            (self.videos / name).write_bytes(b"data")
        summary = media.scan_folder_summary(self.group)
        self.assertEqual((summary["total_files"], summary["total_bytes"], summary["videos"]), (1, 4, 1))

    def test_normal_reference_mode_retains_renamed_file_heuristic(self):
        (self.videos / "renamed.mp4").write_bytes(b"a" * 65536)
        (self.videos / "42_clip.mp4").write_bytes(b"short")
        index = media.ExternalMediaIndex([self.group])
        self.assertEqual(index.match("7", "original.mp4", 65536)[2], "size_ext")
        self.assertIsNone(index.match("42", "clip.mp4", 8))
