"""第 4 批单点运行时 Bug 修复的回归测试。"""
from __future__ import annotations

import os
import queue
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

from unit_tests.support import DMRTestCase


class TestDanmakuFilterInit(DMRTestCase):
    """DanmakuDownloader.__init__ 对空值/缺键/非法过滤词的容错。"""

    def test_none_and_partial_filter_do_not_crash(self):
        from DMR.Downloader.Danmaku.danmaku import DanmakuDownloader

        with patch("DMR.Downloader.Danmaku.asswriter.AssWriter"):
            dl = DanmakuDownloader(
                url="https://example.com/1",
                output="out-%03d.ass",
                segment=60,
                dm_format="ass",
                dm_filter=None,
            )
            self.assertEqual(dl.dm_filter["keywords"], [])
            self.assertEqual(dl.dm_filter["username"], [])

            dl2 = DanmakuDownloader(
                url="https://example.com/1",
                output="out-%03d.ass",
                segment=60,
                dm_format="ass",
                dm_filter={"keywords": "spam"},
            )
            self.assertEqual(len(dl2.dm_filter["keywords"]), 1)
            self.assertEqual(dl2.dm_filter["username"], [])

            dl3 = DanmakuDownloader(
                url="https://example.com/1",
                output="out-%03d.ass",
                segment=60,
                dm_format="ass",
                dm_filter={"keywords": 123, "username": "[invalid-regex"},
            )
            self.assertEqual(dl3.dm_filter["keywords"], [])
            self.assertEqual(dl3.dm_filter["username"], [])


class TestFFmpegDownloaderTimeParse(DMRTestCase):
    """FFmpegDownloader._handle_line 正确解析小时与分钟（[1] 而非 [0]）。"""

    def test_handle_line_parses_minutes_correctly(self):
        from DMR.Downloader.ffmpeg import FFmpegDownloader

        recorded_errors = []
        dl = FFmpegDownloader(
            stream_url="https://example.com/live.flv",
            output_dir=".",
            output_format="flv",
            taskname="t1",
            ffmpeg="ffmpeg",
            stable_callback=recorded_errors.append,
        )
        dl.download_stable = False
        fixed_ts = 1700000000.0
        dl.start_time = 1699995000.0

        fake_now = datetime.fromtimestamp(fixed_ts)
        line = "frame= 120 fps=30.0 q=-1.0 size= 1024kB time=01:23:45.50 bitrate=1000.0kbits/s speed=1.00x"
        with patch("DMR.Downloader.ffmpeg.datetime") as mock_dt:
            mock_dt.now.return_value = fake_now
            dl._handle_line(line, 0)

        self.assertTrue(dl.download_stable)
        self.assertEqual(len(recorded_errors), 1)
        expected_duration = 1 * 3600 + 23 * 60 + 45.50
        expected_error = expected_duration - fixed_ts + dl.start_time + (1.0 - 1.0)
        self.assertAlmostEqual(recorded_errors[0], expected_error, places=4)

    def test_handle_line_without_bitrate_does_not_raise(self):
        from DMR.Downloader.ffmpeg import FFmpegDownloader

        dl = FFmpegDownloader(
            stream_url="https://example.com/live.flv",
            output_dir=".",
            output_format="flv",
            taskname="t1",
            ffmpeg="ffmpeg",
            stable_callback=lambda _e: None,
        )
        dl.download_stable = False
        dl._handle_line("size= 100kB time=00:01:00.00 speed=1.00x", 0)
        self.assertFalse(dl.download_stable)


class TestStreamDownloaderRestartInterval(DMRTestCase):
    """StreamDownloadTask._parse_restart_interval 支持列表/元组配置。"""

    def test_parse_restart_interval(self):
        from DMR.Downloader.stream_downloader import StreamDownloadTask

        self.assertEqual(StreamDownloadTask._parse_restart_interval(15), (15, 15, 15))
        self.assertEqual(StreamDownloadTask._parse_restart_interval([5, 15, 120]), (5, 15, 120))
        self.assertEqual(StreamDownloadTask._parse_restart_interval((2, 4, 8)), (2, 4, 8))
        self.assertEqual(StreamDownloadTask._parse_restart_interval([1, 2]), (0, 10, 60))


class TestCleanerDestTemplatePreserved(DMRTestCase):
    """Cleaner._clean_subprocess 多文件清理不得覆写外层 dest 模板。"""

    def test_multiple_files_keep_per_file_dest_keywords(self):
        from DMR.Cleaner import Cleaner
        from DMR.utils import FileInfo

        with tempfile.TemporaryDirectory() as tmpdir:
            src_a = os.path.join(tmpdir, "a.mp4")
            src_b = os.path.join(tmpdir, "b.mp4")
            with open(src_a, "wb") as f:
                f.write(b"aaa")
            with open(src_b, "wb") as f:
                f.write(b"bbb")

            send_q: queue.Queue = queue.Queue()
            recv_q: queue.Queue = queue.Queue()
            cleaner = Cleaner((send_q, recv_q))
            self.addCleanup(cleaner.clean_executors.shutdown, wait=True)

            file_a = FileInfo(path=src_a, title="PartA")
            file_b = FileInfo(path=src_b, title="PartB")
            task = {
                "uuid": "u1",
                "source": "t1",
                "request_id": "req-1",
                "method": "copy",
                "args": {"dest": os.path.join(tmpdir, "dest", "{TITLE}")},
                "files": [file_a, file_b],
                "config": {},
            }
            cleaner._clean_subprocess(task)

            self.assertTrue(os.path.exists(os.path.join(tmpdir, "dest", "PartA", "a.mp4")))
            self.assertTrue(os.path.exists(os.path.join(tmpdir, "dest", "PartB", "b.mp4")))
            self.assertFalse(os.path.exists(os.path.join(tmpdir, "dest", "PartA", "b.mp4")))
            msg = send_q.get(timeout=1)
            self.assertEqual(msg.event, "end")


class TestToolsMgrNonInteractive(DMRTestCase):
    """非交互环境下缺失工具不阻塞 input()、不 exit(0)，返回 1 并记录错误。"""

    def test_missing_tools_return_one_in_non_interactive_mode(self):
        from DMR.utils import toolsmgr

        old_tools = dict(toolsmgr.ToolsList._tools)
        self.addCleanup(lambda: (toolsmgr.ToolsList._tools.clear(),
                                 toolsmgr.ToolsList._tools.update(old_tools)))
        toolsmgr.ToolsList._tools.clear()

        with patch.object(toolsmgr.os.path, "exists", return_value=False), \
             patch.object(toolsmgr.shutil, "which", return_value=None), \
             patch("builtins.input", side_effect=AssertionError("不得在非交互模式调 input()")), \
             self.assertLogs(toolsmgr.logger, level="ERROR") as cm:
            rc_ffmpeg = toolsmgr.check_ffmpeg()
            rc_biliup = toolsmgr.check_biliup()

        self.assertEqual(rc_ffmpeg, 1)
        self.assertEqual(rc_biliup, 1)
        self.assertTrue(any("FFmpeg" in msg for msg in cm.output))
        self.assertTrue(any("Biliup" in msg for msg in cm.output))


if __name__ == "__main__":
    unittest.main()
