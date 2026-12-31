"""Local completion checks for downloads merged into an existing group folder."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from telegram_download_chat.core import completion
from telegram_download_chat.core.completion import inspect_chat_completion, save_download_status


class ExistingFolderCompletionTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.group = Path(tmp.name) / "测试群"
        self.group.mkdir()
        self.out = self.group / "tgdown_messages.json"
        self.options = {"no_attachments_dir": True, "media": True, "split": "topics"}

    def save_status(self, *exports, split="topics"):
        save_download_status(
            self.group, chat_id=123, chat_title="测试群", stopped=False,
            messages_total=len(exports), posts_count=len(exports), comments_count=0,
            options={**self.options, "export_paths": list(exports)}, effective_split=split,
        )

    def inspect(self, target="-100123"):
        return inspect_chat_completion(self.group.parent, target, self.options, output_file=str(self.out))

    def write_export(self, folder, ref):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / self.out.name).write_text(json.dumps([{"id": 42, "attachment_path": ref}]), encoding="utf8")

    def test_unrelated_files_are_not_a_completed_download(self):
        (self.group / "messages.json").write_text("[]", encoding="utf8")
        (self.group / "messages.part.jsonl").touch()
        self.assertEqual(self.inspect()["state"], "not_started")

    def test_checks_only_current_topics_and_actual_reference(self):
        topic = self.group / "测试 (12)"
        self.write_export(topic, "视频/外部命名.mp4")
        self.write_export(self.group / "其他话题", "videos/不存在.mp4")
        self.write_export(self.group, "videos/旧文件.mp4")
        (topic / "tgdown_messages_subchat_17.json").write_text("[{}]", encoding="utf8")
        (topic / "attachments").mkdir()
        (topic / "视频").mkdir()
        video = topic / "视频" / "外部命名.mp4"
        video.write_bytes(b"abc")
        (topic / "视频" / "foreign.part").write_bytes(b"old")
        self.save_status(f"测试 (12)/{self.out.name}")
        result = self.inspect()
        self.assertEqual(result["state"], "complete", result)
        self.assertEqual(result["stats"]["posts"], 1)
        self.assertEqual(result["stats"]["media_ok"], 1)
        video.write_bytes(b"")
        self.assertEqual(self.inspect()["stats"]["media_missing"], 1)
        video.unlink()
        self.assertEqual(self.inspect()["state"], "incomplete")

    def test_regular_group_and_unfinished_native_download(self):
        self.write_export(self.group, "clip.mp4")
        (self.group / "clip.mp4").write_bytes(b"old")
        (self.group / "videos").mkdir()
        (self.group / "videos/5_clip.mp4.part").write_bytes(b"abc")
        (self.group / "videos/5_clip.mp4.part.meta").write_text('{"id": 5, "size": 10}', encoding="utf8")
        # A stopped process can leave JSON without a completion manifest.
        self.assertEqual(self.inspect()["state"], "incomplete")
        self.save_status(self.out.name, split="")
        result = self.inspect()
        self.assertEqual(result["stats"]["part_files"], 1)
        self.assertEqual(result["state"], "incomplete")
        (self.group / "videos/5_clip.mp4.part").unlink()
        self.assertEqual(self.inspect()["state"], "complete")
        self.assertEqual(self.inspect("-100456")["state"], "incomplete")

    def test_same_id_sibling_is_read_only_and_requires_a_complete_file(self):
        topic = self.group / "测试 (101)"
        topic.mkdir()
        export = topic / self.out.name
        export.write_text(json.dumps([{
            "id": 42, "attachment_path": "../Topic (101)/videos/a.mp4",
            "media": {"document": {"size": 6}},
        }]), encoding="utf8")
        self.save_status(f"{topic.name}/{self.out.name}")
        videos = self.group / "Topic (101)" / "videos"
        videos.mkdir(parents=True)
        (videos / "b.mp4.part").write_bytes(b"ab")
        (videos / "b.mp4.part.meta").write_text('{"id": 5, "size": 10}', encoding="utf8")
        video = videos / "a.mp4"
        video.write_bytes(b"abcdef")
        result = self.inspect()
        self.assertEqual(result["state"], "complete", result)
        self.assertEqual(result["stats"]["part_files"], 0)
        self.assertEqual(result["stats"]["media_ok"], 1)
        video.write_bytes(b"abc")
        self.assertEqual(self.inspect()["stats"]["media_missing"], 1)
        video.unlink()
        self.assertEqual(self.inspect()["state"], "incomplete")

    def test_alias_references_cannot_cross_topics_or_leave_group(self):
        topic = self.group / "测试 (101)"
        topic.mkdir()
        (self.group / "Topic (101)").mkdir()
        (self.group / "其他 (102)").mkdir()
        (self.group / "其他 (102)/a.mp4").write_bytes(b"ok")
        (self.group.parent / "a.mp4").write_bytes(b"ok")
        refs = ["../其他 (102)/a.mp4", "../../a.mp4", "../Topic (101)/../../a.mp4"]
        (topic / self.out.name).write_text(json.dumps([
            {"id": i, "attachment_path": ref} for i, ref in enumerate(refs)
        ]), encoding="utf8")
        self.save_status(f"{topic.name}/{self.out.name}")
        result = self.inspect()
        self.assertEqual(result["state"], "incomplete")
        self.assertEqual(result["stats"]["media_missing"], len(refs))

    def test_multiple_topics_share_one_sibling_scan(self):
        exports = []
        for tid in (21, 101):
            topic = self.group / f"测试 ({tid})"
            sibling = self.group / f"Topic ({tid})"
            sibling.mkdir()
            (sibling / "a.mp4").write_bytes(b"ok")
            self.write_export(topic, f"../{sibling.name}/a.mp4")
            exports.append(f"{topic.name}/{self.out.name}")
        self.save_status(*exports)
        with patch.object(completion, "TopicDirectories", wraps=completion.TopicDirectories) as scan:
            result = self.inspect()
        self.assertEqual(result["state"], "complete", result)
        self.assertEqual(result["stats"]["media_ok"], 2)
        scan.assert_called_once_with(self.group, {})

    def test_flat_group_cannot_reference_a_sibling_even_with_matching_id(self):
        self.group = self.group.rename(self.group.with_name("测试群 (101)"))
        self.out = self.group / self.out.name
        sibling = self.group.parent / "Topic (101)"
        sibling.mkdir()
        (sibling / "a.mp4").write_bytes(b"ok")
        self.write_export(self.group, "../Topic (101)/a.mp4")
        self.save_status(self.out.name, split="")
        self.assertEqual(self.inspect()["stats"]["media_missing"], 1)

    def test_flat_tag_matches_only_the_referenced_message_in_a_forum(self):
        videos = self.group / "videos"
        videos.mkdir()
        paths = [videos / (f"clip_{mid}_" + "a1" * 16 + ".mp4") for mid in (42, 43)]
        for path in paths:
            path.write_bytes(b"video")
        topic = self.group / "作品 (101)"
        self.save_status(f"{topic.name}/{self.out.name}")
        self.write_export(topic, f"../videos/{paths[0].name}")
        self.assertEqual(self.inspect()["state"], "complete")
        paths[0].unlink()
        self.assertEqual(self.inspect()["stats"]["media_missing"], 1)
        self.write_export(topic, f"../videos/{paths[1].name}")
        self.assertEqual(self.inspect()["stats"]["media_missing"], 1)

    def test_truncated_document_and_derived_date_filter(self):
        self.options.update(last_days=7, min_date="2026-12-25")
        self.save_status(self.out.name, split="")
        self.options["min_date"] = ""
        self.out.write_text(json.dumps([{
            "id": 42, "attachment_path": "videos/a.mp4", "media": {"document": {"size": 6}},
        }]), encoding="utf8")
        video = self.group / "videos/a.mp4"
        video.parent.mkdir()
        video.write_bytes(b"abc")
        self.assertEqual(self.inspect()["stats"]["media_missing"], 1)
        video.write_bytes(b"abcdef")
        self.assertEqual(self.inspect()["state"], "complete")

    def test_missing_or_invalid_exports_cannot_report_success(self):
        self.save_status("A/tgdown_messages.json", "B/tgdown_messages.json")
        self.write_export(self.group / "A", "a.jpg")
        (self.group / "A/a.jpg").write_bytes(b"ok")
        self.assertEqual(self.inspect()["state"], "incomplete")
        (self.group / "B").mkdir()
        (self.group / "B/tgdown_messages.json").write_text("{", encoding="utf8")
        self.assertEqual(self.inspect()["state"], "incomplete")

    def test_all_selected_topics_need_the_requested_exports(self):
        self.options["html"] = True
        self.save_status("A/tgdown_messages.json", "B/tgdown_messages.json")
        for topic in ("A", "B"):
            self.write_export(self.group / topic, "file.jpg")
            (self.group / topic / "file.jpg").write_bytes(b"ok")
        (self.group / "A/tgdown_messages.html").touch()
        self.assertEqual(self.inspect()["state"], "incomplete")
        (self.group / "B/tgdown_messages.html").touch()
        self.assertEqual(self.inspect()["state"], "complete")

    def test_standard_layout_still_checks_attachments(self):
        self.options = {"media": True}
        self.out = self.group / "messages.json"
        self.write_export(self.group, "videos/1_clip.mp4")
        (self.group / "attachments/videos").mkdir(parents=True)
        (self.group / "attachments/videos/1_clip.mp4").write_bytes(b"ok")
        self.assertEqual(self.inspect()["state"], "complete")


if __name__ == "__main__":
    unittest.main()
