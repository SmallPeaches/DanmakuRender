"""``DMR.Render.dmrender`` 渲染链在“中途换分辨率”场景下的回归测试。

背景：B站 同一路直播流在二压前后可能从 2560x1440 切到 1920x1080，
录出来的文件前后帧尺寸不一致；``subtitles``(libass) 滤镜收到尺寸变化会
触发 imgutils 断言，导致渲染直接失败。

约定：不访问网络、不启动真实 ffmpeg；只检查拼出来的滤镜链。
"""
import logging
import unittest
from unittest.mock import patch

from DMR.Render import dmrender as dm_mod
from DMR.Render.dmrender import DmRender
from unit_tests.support import DMRTestCase


class _FakeRawFFmpeg:
    def __init__(self):
        self.args = None

    def call_ffmpeg(self, args):
        self.args = args
        return True, 'ok'


def _make_renderer(output_resize=None, advanced=None):
    renderer = DmRender.__new__(DmRender)   # 跳过 __init__，避免依赖工具路径
    renderer.hwaccel_args = []
    renderer.vencoder = 'h264_nvenc'
    renderer.vencoder_args = ['-b:v', '15M']
    renderer.aencoder = 'aac'
    renderer.aencoder_args = ['-b:a', '320K']
    renderer.output_resize = output_resize
    renderer.advanced_render_args = advanced or {}
    renderer.ffmpeg = 'ffmpeg'
    renderer.debug = False
    renderer.logger = logging.getLogger('test')
    renderer.raw_ffmpeg = _FakeRawFFmpeg()
    return renderer


def _vf_args(args):
    return args[args.index('-vf') + 1]


class TestDmRenderResolution(DMRTestCase):
    def test_default_filter_normalizes_to_first_frame(self):
        renderer = _make_renderer()
        with patch.object(dm_mod.FFprobe, 'get_resolution', return_value=(2560, 1440)):
            status, _ = renderer.render_helper('v.flv', 'd.ass', 'out.mp4')

        self.assertTrue(status)
        filter_str = _vf_args(renderer.raw_ffmpeg.args)
        self.assertIn('scale=2560:1440', filter_str)
        self.assertIn('pad=2560:1440', filter_str)
        self.assertIn('subtitles=', filter_str)
        # 尺寸由滤镜保证，不应再叠加 -s / -noautoscale
        self.assertNotIn('-noautoscale', renderer.raw_ffmpeg.args)
        self.assertNotIn('-s', renderer.raw_ffmpeg.args)

    def test_output_resize_factor(self):
        renderer = _make_renderer(output_resize='1.5')
        with patch.object(dm_mod.FFprobe, 'get_resolution', return_value=(2560, 1440)):
            renderer.render_helper('v.flv', 'd.ass', 'out.mp4')

        filter_str = _vf_args(renderer.raw_ffmpeg.args)
        self.assertIn('scale=3840:2160', filter_str)
        self.assertIn('pad=3840:2160', filter_str)

    def test_output_resize_explicit(self):
        renderer = _make_renderer(output_resize='1920x1080')
        with patch.object(dm_mod.FFprobe, 'get_resolution', return_value=(2560, 1440)):
            renderer.render_helper('v.flv', 'd.ass', 'out.mp4')

        filter_str = _vf_args(renderer.raw_ffmpeg.args)
        self.assertIn('scale=1920:1080', filter_str)
        self.assertIn('pad=1920:1080', filter_str)

    def test_resolution_probe_failure_falls_back(self):
        renderer = _make_renderer()
        with patch.object(dm_mod.FFprobe, 'get_resolution', return_value=(0, 0)):
            renderer.render_helper('v.flv', 'd.ass', 'out.mp4')

        filter_str = _vf_args(renderer.raw_ffmpeg.args)
        self.assertIn('scale=1920:1080', filter_str)

    def test_custom_filter_keeps_old_behavior(self):
        renderer = _make_renderer(advanced={'filter_complex': "subtitles=filename='{DANMAKU}'"})
        with patch.object(dm_mod.FFprobe, 'get_resolution', return_value=(2560, 1440)):
            renderer.render_helper('v.flv', 'd.ass', 'out.mp4')

        args = renderer.raw_ffmpeg.args
        self.assertIn('-filter_complex', args)
        self.assertIn('-noautoscale', args)


if __name__ == '__main__':
    unittest.main()
