"""``DMR.Render.dmrender`` 渲染链在“中途换分辨率”场景下的单元测试。

覆盖：
- 默认配置（``filter_complex`` 为空）在 ``subtitles`` 前插入 ``scale/pad/setsar`` 归一化；
- ``output_resize`` 按倍率缩放（含奇数尺寸偶数对齐）与显式 ``WxH``（不重复调用 ffprobe）；
- 分辨率探测失败时放弃 ``scale/pad`` 参数（不设默认 ``1920x1080``），直接回退纯 ``subtitles`` + ``-noautoscale``；
- 自定义 ``filter_complex`` 保持原有 ``-filter_complex`` 与 ``-s`` / ``-noautoscale`` 行为，且按需调用 ffprobe；
- 预设尺寸别名（如 ``hd1080``）透传 ``-s``。

约定：不访问网络、不启动真实 ffmpeg；只检查拼出来的命令参数。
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
        self.assertIn('scale=2560:1440:force_original_aspect_ratio=decrease', filter_str)
        self.assertIn('pad=2560:1440:(ow-iw)/2:(oh-ih)/2,setsar=1', filter_str)
        self.assertIn("subtitles=filename='d.ass'", filter_str)
        # 尺寸由滤镜保证，不应再叠加 -s / -noautoscale
        self.assertNotIn('-noautoscale', renderer.raw_ffmpeg.args)
        self.assertNotIn('-s', renderer.raw_ffmpeg.args)

    def test_output_resize_factor_and_even_alignment(self):
        renderer = _make_renderer(output_resize='1.5')
        with patch.object(dm_mod.FFprobe, 'get_resolution', return_value=(853, 480)):
            renderer.render_helper('v.flv', 'd.ass', 'out.mp4')

        filter_str = _vf_args(renderer.raw_ffmpeg.args)
        # 853 * 1.5 = 1279.5 -> 偶数对齐为 1278
        self.assertIn('scale=1278:720', filter_str)
        self.assertIn('pad=1278:720', filter_str)

    def test_output_resize_explicit_skips_ffprobe(self):
        renderer = _make_renderer(output_resize='1920x1080')
        with patch.object(dm_mod.FFprobe, 'get_resolution', side_effect=AssertionError('should not probe')):
            renderer.render_helper('v.flv', 'd.ass', 'out.mp4')

        filter_str = _vf_args(renderer.raw_ffmpeg.args)
        self.assertIn('scale=1920:1080', filter_str)
        self.assertIn('pad=1920:1080', filter_str)
        self.assertNotIn('-s', renderer.raw_ffmpeg.args)

    def test_resolution_probe_failure_abandons_scale(self):
        renderer = _make_renderer()
        with patch.object(dm_mod.FFprobe, 'get_resolution', return_value=(0, 0)):
            renderer.render_helper('v.flv', 'd.ass', 'out.mp4')

        args = renderer.raw_ffmpeg.args
        filter_str = _vf_args(args)
        self.assertEqual(filter_str, "subtitles=filename='d.ass'")
        self.assertNotIn('scale=', filter_str)
        self.assertNotIn('pad=', filter_str)
        self.assertNotIn('-s', args)
        self.assertIn('-noautoscale', args)

    def test_resolution_probe_failure_with_scale_factor_abandons_scale(self):
        renderer = _make_renderer(output_resize='1.5')
        with patch.object(dm_mod.FFprobe, 'get_resolution', return_value=(0, 0)):
            renderer.render_helper('v.flv', 'd.ass', 'out.mp4')

        args = renderer.raw_ffmpeg.args
        filter_str = _vf_args(args)
        self.assertEqual(filter_str, "subtitles=filename='d.ass'")
        self.assertNotIn('-s', args)
        self.assertIn('-noautoscale', args)

    def test_output_resize_preset_alias_passthrough(self):
        renderer = _make_renderer(output_resize='hd1080')
        with patch.object(dm_mod.FFprobe, 'get_resolution', side_effect=AssertionError('should not probe')):
            renderer.render_helper('v.flv', 'd.ass', 'out.mp4')

        args = renderer.raw_ffmpeg.args
        self.assertEqual(_vf_args(args), "subtitles=filename='d.ass'")
        idx = args.index('-s')
        self.assertEqual(args[idx + 1], 'hd1080')

    def test_custom_filter_keeps_old_behavior_without_unneeded_ffprobe(self):
        renderer = _make_renderer(advanced={'filter_complex': "fps=60,subtitles=filename='{DANMAKU}'"})
        with patch.object(dm_mod.FFprobe, 'get_resolution', side_effect=AssertionError('should not probe')):
            renderer.render_helper('v.flv', 'd.ass', 'out.mp4')

        args = renderer.raw_ffmpeg.args
        self.assertIn('-filter_complex', args)
        self.assertIn('-noautoscale', args)
        self.assertNotIn('-s', args)

    def test_custom_filter_probe_failure_abandons_scale_factor(self):
        renderer = _make_renderer(
            output_resize='1.5',
            advanced={'filter_complex': "subtitles=filename='{DANMAKU}'"},
        )
        with patch.object(dm_mod.FFprobe, 'get_resolution', return_value=(0, 0)):
            renderer.render_helper('v.flv', 'd.ass', 'out.mp4')

        args = renderer.raw_ffmpeg.args
        self.assertIn('-filter_complex', args)
        self.assertNotIn('-s', args)
        self.assertIn('-noautoscale', args)


if __name__ == '__main__':
    unittest.main()
