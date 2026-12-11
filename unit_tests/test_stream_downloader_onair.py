"""``DMR.Downloader.stream_downloader`` 的 Onair 三态处理与用户配置优先测试。

覆盖：
- ``Onair()`` 返回 ``None``（接口异常）时不立即发送 ``liveend``，也不累计 ``stop_waited``；
- ``Onair()`` 返回 ``False``（确定下播）才触发下播等待与 ``liveend``；
- 异常捕获分支中 ``Onair() is None`` 继续按重试处理；
- 空 ``stream_url`` 不做拦截（兼容 ``streamlink`` 直接传房间 URL 录制）；
- 用户显式指定 ``engine`` 时不被改写或拦截。

约定：不访问网络、不启动真实子进程、不长等待。
"""
from __future__ import annotations

import logging
import queue
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from DMR.Downloader import stream_downloader as sd_mod
from DMR.Downloader.stream_downloader import StreamDownloadTask
from unit_tests.support import DMRTestCase


class _FakeLiveAPI:
    def __init__(self, onair_seq, stream_url=None):
        self._onair_seq = list(onair_seq)
        self._stream_url = stream_url

    def Onair(self):
        if self._onair_seq:
            return self._onair_seq.pop(0)
        return False

    def GetRoomInfo(self):
        return {'title': '测试直播间'}

    def GetStreamerInfo(self):
        return types.SimpleNamespace(name='主播', uid='1')

    def GetStreamURL(self, **kwargs):
        return self._stream_url

    def GetStreamHeader(self):
        return {'User-Agent': 'test'}


class TestStreamDownloaderOnair(DMRTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _make_task(self, onair_seq, *, engine='ffmpeg', stream_url=None, stop_wait_time=0):
        task = StreamDownloadTask.__new__(StreamDownloadTask)
        task.taskname = 'task1'
        task.url = 'https://www.twitch.tv/demo'
        task.plat, task.rid = 'twitch', 'demo'
        task.output_dir = self._tmp.name
        task.output_format = 'flv'
        task.output_name = '{STREAMER.NAME}'
        task.send_queue = queue.Queue()
        task.logger = logging.getLogger('test')
        task.kwargs = {}
        task.debug = False
        task.state_repo = None
        task.room_info = None
        task.streamer_info = None
        task.segment = 3600
        task.danmaku = False
        task.video = True
        task.stream_option = {}
        task.stop_wait_time = stop_wait_time
        task.engine = engine
        task.advanced_video_args = {
            'start_check_interval': 1,
            'stop_check_interval': 1,
            'restart_interval': 0,
        }
        task.stoped = True
        task.liveapi = _FakeLiveAPI(onair_seq, stream_url=stream_url)
        return task

    @staticmethod
    def _drain(q: queue.Queue) -> list:
        items = []
        while not q.empty():
            items.append(q.get_nowait())
        return items

    def test_onair_none_does_not_emit_liveend_or_advance_stop_waited(self):
        # 启动时 None -> 循环第1次 None -> 循环第2次 True 开播 -> 录制中返回后 False 停止循环
        task = self._make_task([None, None, True, False], stop_wait_time=0)
        start_once_calls = []

        def fake_start_once():
            start_once_calls.append(1)
            task.loop = False

        task.start_once = fake_start_once
        with patch.object(sd_mod.time, 'sleep', return_value=None):
            task.start_helper()

        events = [m.event for m in self._drain(task.send_queue)]
        self.assertEqual(start_once_calls, [1])
        self.assertEqual(events, ['livestart'])

    def test_onair_false_at_start_emits_liveend(self):
        task = self._make_task([False], stop_wait_time=0)

        def stop_sleep(_):
            task.loop = False

        with patch.object(sd_mod.time, 'sleep', side_effect=stop_sleep):
            task.start_helper()

        events = [m.event for m in self._drain(task.send_queue)]
        self.assertEqual(events, ['liveend'])

    def test_exception_retries_when_onair_is_none(self):
        # 启动 True -> 循环 True -> start_once 抛错 -> except 检查 Onair 为 None（继续重试）
        # -> 下轮 Onair 为 True -> 第2次 start_once 停止循环
        task = self._make_task([True, True, None, True, False], stop_wait_time=0)
        attempts = []

        def flaky_start_once():
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError('boom')
            task.loop = False

        task.start_once = flaky_start_once
        with patch.object(sd_mod.time, 'sleep', return_value=None):
            task.start_helper()

        events = [m.event for m in self._drain(task.send_queue)]
        self.assertEqual(len(attempts), 2)
        self.assertIn('liveerror', events)

    def test_empty_stream_url_allowed_for_streamlink_and_user_engine_preserved(self):
        task = self._make_task([True], engine='streamlink', stream_url=None)
        task.plat, task.rid = 'bilibili', '123'
        task.sess_id = 'sess-1'
        task.segment_id = 1
        captured = {}

        class FakeStreamlinkDownloader:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            def start(self):
                captured['started'] = True

        fake_mod = types.SimpleNamespace(StreamlinkDownloader=FakeStreamlinkDownloader)
        with patch.dict(sys.modules, {'DMR.Downloader.streamlink': fake_mod}):
            task.start_once()

        self.assertTrue(captured.get('started'))
        self.assertIsNone(captured['stream_url'])
        self.assertEqual(captured['url'], task.url)

    def test_explicit_engine_not_overridden_by_m3u8(self):
        task = self._make_task([True], engine='streamgears',
                               stream_url='https://cdn.example.com/live_a/index.m3u8')
        task.plat, task.rid = 'bilibili', '123'
        task.sess_id = 'sess-1'
        task.segment_id = 1
        used = []

        class FakeStreamgearsDownloader:
            def __init__(self, **kwargs):
                used.append(kwargs['stream_url'])

            def start(self):
                used.append('started')

        fake_mod = types.SimpleNamespace(StreamgearsDownloader=FakeStreamgearsDownloader)
        with patch.dict(sys.modules, {'DMR.Downloader.streamgears': fake_mod}), \
             patch.object(sd_mod.FFprobe, 'get_resolution', return_value=(1920, 1080)):
            task.start_once()

        self.assertEqual(used, ['https://cdn.example.com/live_a/index.m3u8', 'started'])


if __name__ == '__main__':
    unittest.main()
