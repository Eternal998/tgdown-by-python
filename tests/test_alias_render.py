"""Both HTML and PDF use the same validated media references."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import quote

from telegram_download_chat.core.media import ExternalMediaIndex, GroupMediaIndex
from telegram_download_chat.core.render import RenderMixin


class TopicAliasRenderTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.topic = Path(temp.name) / "测试 (101)"
        self.topic.mkdir()
        alias = self.topic.parent / "Topic (101)"
        self.video = alias / "视频" / "old.mp4"
        self.video.parent.mkdir(parents=True)
        self.video.write_bytes(b"old video")
        self.renderer = RenderMixin()
        self.index = ExternalMediaIndex([self.topic], in_place=True, topic_aliases=(alias,))
        self.renderer._external_media_index = self.index
        self.ref = self.index.attachment_ref(self.video)

    def preprocess(self, ref):
        items = self.renderer._preprocess_messages([{"id": 1, "attachment_path": ref}], self.topic)
        return items[0]["messages"][0]

    def test_alias_video_in_pdf_preprocessing_and_html(self):
        message = self.preprocess(self.ref)
        self.assertEqual(message["attachment_path"], self.ref)
        self.assertEqual(message["media_category"], "videos")
        self.assertEqual(message["attachment_filename"], "old.mp4")
        output = self.topic / "export.html"
        self.renderer.render_html([{"id": 1, "attachment_path": self.ref}], output, self.topic)
        html = output.read_text(encoding="utf-8")
        self.assertIn('<video class="media-vid', html)
        self.assertIn(f'src="./{quote(self.ref)}"', html)

    def test_require_this_run_and_this_topic(self):
        for ref in ("../Topic (101)/视频/new.mp4", "../Other (102)/a.jpg", "../../a.jpg",
                    "../Topic (101)/../a.jpg", str(self.video), self.ref.replace("/", "\\")):
            self.assertIsNone(self.preprocess(ref)["attachment_path"])
        self.index.roots = [self.topic.parent]
        self.assertIsNone(self.preprocess(self.ref)["attachment_path"])
        self.renderer._external_media_index = None
        self.assertIsNone(self.preprocess(self.ref)["attachment_path"])
        self.assertEqual(self.preprocess(r"images\a.jpg")["attachment_path"], "images/a.jpg")

    def test_removed_or_mismatched_file_is_rejected(self):
        self.index.matched_aliases[self.ref] = self.topic / "different.mp4"
        self.assertIsNone(self.preprocess(self.ref)["attachment_path"])
        self.index.matched_aliases[self.ref] = self.video
        self.video.unlink()
        self.assertIsNone(self.preprocess(self.ref)["attachment_path"])

    def test_group_category_is_preserved_for_verified_media(self):
        flat = self.topic.parent / "videos" / ("clip_42_" + "ab" * 16 + ".mp4")
        flat.parent.mkdir()
        flat.write_bytes(b"video")
        self.index.group_index = GroupMediaIndex(self.topic.parent)
        ref = self.index.attachment_ref(flat)
        self.assertEqual(self.preprocess(ref)["media_category"], "videos")
        self.assertIsNone(self.preprocess("../videos/other.mp4")["attachment_path"])
