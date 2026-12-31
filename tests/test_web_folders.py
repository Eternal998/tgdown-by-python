"""Offline checks for the fnOS WebUI and its download CLI contract."""

import os
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from telegram_download_chat import __version__
from telegram_download_chat.cli.arguments import parse_args
from telegram_download_chat.web import server


class FolderFixture:
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.root = base / "downloads"
        self.group = self.root / "归档" / "示例群 1"
        self.videos = self.group / "摄影 (101)" / "videos"
        self.videos.mkdir(parents=True)
        self.clip = self.videos / "old.mp4"
        self.clip.write_bytes(b"original")
        self.enterContext(patch.dict(os.environ, TDC_DATA_DIR=str(base / "data"), TDC_DOWNLOADS_DIR=str(self.root)))
        self.form = {"chat": "-100234", "skip_dir": "归档/示例群 1", "existing_mode": True}


class WebFolderTests(FolderFixture, unittest.TestCase):
    def test_existing_mode_overrides_conflicting_options_and_retains_filters(self):
        form = dict(self.form, output="messages.json", split="year", overwrite=True,
                    media=False, no_attachments_dir=False, user="7", limit=130, html=True)
        args = parse_args(server._build_cmd_args(form))
        self.assertEqual(args.chats, [form["chat"]])
        self.assertEqual(args.skip_dirs, [str(self.group)])
        self.assertEqual(args.output, str(self.group / "tgdown_messages.json"))
        self.assertEqual(args.split, "topics")
        self.assertTrue(args.no_attachments_dir and args.media)
        self.assertFalse(args.overwrite)
        self.assertEqual((args.limit, args.user, args.export_html), (130, "7", True))
        self.assertEqual(form["split"], "year")
        self.assertTrue(form["overwrite"])

    def test_subchat_link_and_completion_use_same_export(self):
        subchat = "https://t.me/c/234/101/"
        args = parse_args(server._build_cmd_args(dict(self.form, subchat=subchat)))
        self.assertEqual(args.subchat, "101")
        self.assertEqual(args.output, str(self.group / "tgdown_messages_subchat_101.json"))
        with patch.object(server, "inspect_chat_completion") as inspect:
            server._check_completion({**self.form, "options": {"subchat": subchat, "media": False}})
        self.assertEqual(inspect.call_args.kwargs["output_file"], args.output)
        opts = inspect.call_args.args[2]
        self.assertEqual(opts["subchat"], args.subchat)
        self.assertTrue(opts["media"] and opts["no_attachments_dir"])
        self.assertEqual(opts["split"], "topics")

    def test_existing_mode_requires_a_single_chat_and_group_folder(self):
        for field, invalid_values in {
            "chat": ["", "folder:all", "-1001,-1002", "data.json"],
            "skip_dir": ["", ".", "/", str(self.root), "..", "missing", str(self.videos), str(self.clip)],
            "subchat": ["0", "-2", "../../123", "https://t.me/c/234/../101", "https://t.me/c/234/abc"],
        }.items():
            for value in invalid_values:
                with self.subTest(field=field, value=value), self.assertRaises((ValueError, FileNotFoundError)):
                    server._build_cmd_args({**self.form, field: value})

    def test_legacy_direct_save_keeps_filter_and_protects_other_exports(self):
        form = {"chat": "-100234", "skip_dir": str(self.group), "save_to_skip_dir": True,
                "no_attachments_dir": True, "split": "month", "overwrite": True}
        for legacy in (form, dict(form, existing_mode=False)):
            args = parse_args(server._build_cmd_args(legacy))
            self.assertEqual(args.output, str(self.group / "tgdown_messages.json"))
            self.assertEqual(args.split, "month")
            self.assertFalse(args.overwrite)
            self.assertFalse(args.media)

    def test_standard_reference_file_and_regular_output_are_unchanged(self):
        args = parse_args(server._build_cmd_args({"chat": "example", "skip_dir": str(self.clip), "overwrite": True}))
        self.assertEqual(args.skip_dirs, [str(self.videos)])
        self.assertFalse(args.output)
        self.assertTrue(args.overwrite)
        standard = dict(self.form, existing_mode=False, save_to_skip_dir=True, no_attachments_dir=False)
        args = parse_args(server._build_cmd_args(standard))
        self.assertEqual(args.output, str(self.group / "messages.json"))
        self.assertFalse(args.no_attachments_dir)
        self.assertFalse(parse_args(server._build_cmd_args(dict(standard, skip_dir="."))).output)

    def test_media_summary_is_cumulative_and_previous_event_is_unchanged(self):
        ctrl = server.WebController()
        event = {"type": "media_summary", "downloaded_files": 2, "cached_files": 9, "failed_files": 1}
        with patch.object(ctrl, "broadcast") as emit:
            ctrl._handle_progress_event(event)
            previous = emit.call_args.args[1]
            ctrl._handle_progress_event(event)
        self.assertEqual(previous["media_summary"]["cached_files"], 9)
        self.assertEqual(ctrl.runtime_snapshot()["media_summary"],
                         {"downloaded_files": 4, "cached_files": 18, "failed_files": 2})


@unittest.skipUnless(find_spec("aiohttp"), "aiohttp is only required for WebUI HTTP tests")
class WebFolderHttpTests(FolderFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from aiohttp.test_utils import TestClient, TestServer

        self.client = TestClient(TestServer(server.create_app()))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()

    async def test_version_category_names_and_counters(self):
        health = await (await self.client.get("/api/health")).json()
        self.assertEqual(health, {"ok": True, "version": __version__})
        state = await (await self.client.get("/api/state")).json()
        self.assertEqual(state["version"], __version__)
        self.assertIn("视频", state["media_category_names"])
        self.assertEqual(state["runtime"]["media_summary"]["cached_files"], 0)

    async def test_scan_depth_and_completion_ignore_other_clients_exports(self):
        nested = self.videos / "extra"
        nested.mkdir()
        (nested / "extra.mp4").write_bytes(b"nested")
        (self.group / "messages.json").write_text('[{"id": 15}]', encoding="utf-8")
        for existing, count in ((True, 1), (False, 2)):
            res = await self.client.post("/api/skip-dir/scan", json={
                "path": self.form["skip_dir"], "existing_mode": existing,
            })
            data = await res.json()
            self.assertEqual(res.status, 200, data)
            self.assertEqual(data["total_files"], count)
            self.assertEqual(data["rel_path"], self.form["skip_dir"])
        res = await self.client.post("/api/completion", json={**self.form, "options": {"media": True}})
        self.assertEqual((await res.json())["state"], "not_started")
        self.assertFalse((self.group / "tgdown_messages.json").exists())

    async def test_reject_root_for_scan_completion_and_download(self):
        with patch.object(server.asyncio, "create_subprocess_exec") as spawn:
            for route in ("/api/skip-dir/scan", "/api/completion", "/api/download/start"):
                res = await self.client.post(route, json=dict(self.form, path=".", skip_dir="."))
                self.assertEqual(res.status, 400, route)
                self.assertIn("群组文件夹", (await res.json())["error"])
            spawn.assert_not_awaited()
