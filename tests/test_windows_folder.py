"""Offline Windows GUI -> CLI contract and folder bindings; no session required."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from telegram_download_chat.cli.arguments import parse_args
from telegram_download_chat.gui.tabs.download_tab import DownloadTab
from telegram_download_chat.gui.worker import WorkerThread
from telegram_download_chat.gui.widgets.existing_folder import check_folder, group_path


class WindowsFolderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.default = base / "默认位置"
        self.group = base / "共享目录" / "已有 群组"
        self.videos = self.group / "摄影 (42)" / "视频"
        self.videos.mkdir(parents=True)
        self.env = patch.dict(os.environ, TDC_DATA_DIR=str(base / "cfg"), TDC_DOWNLOADS_DIR=str(self.default))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.tab = self.make_tab()
        self.tab._set_selected_chat("-100234", "示例群")
        self.started = []
        self.tab.download_started.connect(lambda argv, folder: self.started.append((parse_args(argv), Path(folder))))

    def make_tab(self):
        tab = DownloadTab()
        self.addCleanup(tab.deleteLater)
        for timer in tab.findChildren(QTimer):
            self.addCleanup(timer.stop)
        return tab

    def select_existing(self):
        self.tab.existing_mode.setChecked(True)
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.group)):
            self.tab.browse_dir_btn.click()

    def test_existing_mode_emits_direct_output_and_locks_conflicting_settings(self):
        t = self.tab
        t.output_edit.setText(str(self.default / "original.json"))
        t.overwrite_chk.setChecked(True)
        t.media_chk.setChecked(False)
        t.split_combo.setCurrentIndex(t.split_combo.findData("year"))
        self.select_existing()
        self.assertFalse(t.overwrite_chk.isEnabled())
        self.assertFalse(t.split_combo.isEnabled())
        t.start_btn.click()
        t.start_download()
        self.assertEqual(len(self.started), 1)
        args, path = self.started[0]
        self.assertEqual(path, self.group)
        self.assertEqual(args.chats, ["-100234"])
        self.assertEqual(args.skip_dirs, [str(self.group)])
        self.assertEqual(args.output, str(self.group / "tgdown_messages.json"))
        self.assertTrue(args.no_attachments_dir and args.media)
        self.assertFalse(args.overwrite)
        self.assertEqual(args.split, "topics")
        self.assertFalse(t.destination_group.isEnabled())
        self.assertTrue(t.media_concurrency_spin.isEnabled())
        t.update_run_summary({"downloaded_files": 1, "cached_files": 2})
        t.update_run_summary({"downloaded_files": 3, "cached_files": 4})
        self.assertIn("跳过 6", t.run_summary.text())
        self.assertIn("新下载 4", t.run_summary.text())
        t._set_download_in_progress(False)
        t.standard_mode.setChecked(True)
        t.start_btn.click()
        args, path = self.started[-1]
        self.assertEqual(path, self.default)
        self.assertEqual(args.output, str(self.default / "original.json"))
        self.assertTrue(args.overwrite)
        self.assertFalse(args.no_attachments_dir or args.skip_dirs or args.media)
        self.assertEqual(args.split, "year")

    def test_switch_chat_and_reload_preserves_binding_and_normal_options(self):
        t = self.tab
        t.media_chk.setChecked(False)
        self.select_existing()
        t._set_selected_chat("-100333", "另一个群")
        self.assertEqual(t.group_dir_edit.text(), "")
        t.group_dir_edit.setText(str(self.group.parent / "另一个群"))
        t._set_selected_chat("-100234", "示例群")
        self.assertEqual(t.group_dir_edit.text(), str(self.group))
        t._save_settings()
        other = self.make_tab()
        self.assertTrue(other.existing_mode.isChecked())
        self.assertEqual(other._resolve_chat_target(), "-100234")
        self.assertEqual(other.group_dir_edit.text(), str(self.group))
        self.assertEqual(Path(other.download_dir_edit.text()), self.default)
        other.standard_mode.setChecked(True)
        self.assertFalse(other.media_chk.isChecked())
        other._set_selected_chat("-100333")
        self.assertEqual(other.group_dir_edit.text(), str(self.group.parent / "另一个群"))
        other.chat_edit.setText("@different")
        self.assertEqual(other.group_dir_edit.text(), "")

    def test_topic_link_and_completion_use_the_same_output(self):
        self.select_existing()
        self.tab.subchat_edit.setText("https://t.me/c/234/42")
        with patch("telegram_download_chat.core.completion.inspect_chat_completion", return_value={}) as inspect:
            self.tab.refresh_completion_status(sync=True)
        self.tab.start_btn.click()
        args, _ = self.started[0]
        self.assertEqual(args.output, str(self.group / "tgdown_messages_subchat_42.json"))
        self.assertEqual(inspect.call_args.kwargs["output_file"], args.output)
        self.assertTrue(inspect.call_args.args[2]["no_attachments_dir"])
        self.assertEqual(args.split, "topics")

    def test_no_group_fallback_on_invalid_input(self):
        t = self.tab
        self.select_existing()
        with patch.object(QMessageBox, "warning") as warn:
            for value in ("", "relative", str(self.group / "不在"), str(self.videos)):
                t.group_dir_edit.setText(value)
                t.start_download()
            t.group_dir_edit.setText(str(self.group))
            t.subchat_edit.setText("../../bad")
            t.start_download()
            t.subchat_edit.clear()
            for target in ("folder:Work", "@a,@b", "a.json"):
                t.chat_edit.setText(target)
                t.group_dir_edit.setText(str(self.group))
                t.start_download()
            self.assertEqual(warn.call_count, 8)
        self.assertFalse(self.started)
        self.assertFalse((self.group / "不在").exists())
        check_folder(group_path(f'"{self.group}"'))

    def test_offline_scan_and_generated_file_list_are_separate(self):
        (self.videos / "示例.mp4").write_bytes(b"data")
        (self.videos / "下载中.mp4.part").write_bytes(b"unfinished")
        (self.videos.parent / "messages.json").write_bytes(b"[]")
        self.select_existing()
        loop = QEventLoop()
        preview = self.tab.folder_preview
        preview.scanned.connect(loop.quit)
        preview.schedule(str(self.group), immediate=True)
        QTimer.singleShot(3000, loop.quit)
        loop.exec()
        self.assertIn("本地 1 个文件", preview.label.text())
        self.assertIn("视频 1", preview.label.text())
        export = self.videos.parent / "tgdown_messages.json"
        export.write_text(json.dumps([{"id": 234}]))
        worker = WorkerThread(["--output", str(self.group / export.name), "--no-attachments-dir"], str(self.group))
        self.assertEqual(worker._collect_exports(self.group), [str(export)])
