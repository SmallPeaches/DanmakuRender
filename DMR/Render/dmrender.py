import copy
import logging
import os
import platform
import tempfile

from .baserender import BaseRender
from .ffmpeg import RawFFmpegRender
from os.path import exists, splitext
from DMR.utils import *

class DmRender(BaseRender):
    def __init__(self,
                 hwaccel_args: list,
                 vencoder: str,
                 vencoder_args: list,
                 aencoder: str,
                 aencoder_args: list,
                 output_resize: str,
                 advanced_render_args: dict=None,
                 dmconvert: dict=None,
                 ffmpeg: str = None,
                 debug=False,
                 **kwargs
                 ):
        self.hwaccel_args = hwaccel_args if hwaccel_args is not None else []
        self.vencoder = vencoder
        self.vencoder_args = vencoder_args
        self.aencoder = aencoder
        self.aencoder_args = aencoder_args
        self.output_resize = output_resize
        self.advanced_render_args = advanced_render_args if isinstance(advanced_render_args, dict) else {}
        # XML 弹幕转换参数（见 DMR/Config/default.yml 的 render_args.dmrender.dmconvert）
        self.dmconvert = dmconvert if isinstance(dmconvert, dict) else {}
        self.ffmpeg = ffmpeg if ffmpeg else ToolsList.get('ffmpeg')
        self.debug = debug

        self.logger = logging.getLogger(__name__)
        self.raw_ffmpeg = RawFFmpegRender(debug=self.debug)

    def _video_resolution(self, video: str) -> tuple:
        """探测视频分辨率，供 XML→ASS 转换使用（ASS 的坐标基准）。"""
        w, h = FFprobe.get_resolution(video)
        if not (w and h):
            self.logger.warning(f'获取视频 {video} 分辨率失败, XML 弹幕转换将使用默认分辨率 1920x1080.')
            w, h = 1920, 1080
        return w, h

    def _prepare_danmaku(self, video: str, danmaku: str) -> tuple:
        """把弹幕准备成 ffmpeg ``subtitles`` 滤镜能吃的格式。

        本程序自己录制的弹幕已经是 ``.ass``，直接返回；外部来源的 ``.xml``
        （B站录播最常见的格式）先转换成 ``.ass``。

        :returns: ``(可渲染的弹幕路径, 需要清理的临时文件路径或 None)``
        """
        if not is_danmaku_xml(danmaku):
            return danmaku, None

        resolution_x, resolution_y = self._video_resolution(video)
        # 配置项与上游库参数名一致（font_name/font_size/displayarea/...），
        # 只把分辨率换成探测到的真实值；未在配置里写的键用 xml2ass 的默认值。
        args = dict(self.dmconvert)
        args['resolution_x'] = args.get('resolution_x') or resolution_x
        args['resolution_y'] = args.get('resolution_y') or resolution_y

        # 写进临时文件而不是 XML 旁边：渲染可能对源目录只读，且避免污染用户文件。
        # 放在输出目录同级优先，便于与产物同盘；失败则退回系统临时目录。
        fd, ass_file = tempfile.mkstemp(
            prefix=f'.{os.path.basename(splitext(danmaku)[0])}.',
            suffix=f'.{DEFAULT_ASS_SUFFIX}',
            dir=self._temp_dir_for(video),
        )
        os.close(fd)          # 只要名字，交给 dmconvert 写入

        self.logger.info(f'检测到 XML 弹幕，正在转换为 ASS: {danmaku}')
        try:
            xml_to_ass(danmaku, ass_file, args=args)
        except Exception:
            self._remove_quietly(ass_file)
            raise
        return ass_file, ass_file

    def _temp_dir_for(self, video: str) -> str:
        """选一个可写的临时目录：优先与视频同目录（同盘、便于排查），否则系统临时目录。"""
        for candidate in (os.path.dirname(os.path.abspath(video)), None):
            try:
                if candidate is None:
                    return tempfile.gettempdir()
                if os.access(candidate, os.W_OK):
                    return candidate
            except OSError:
                continue
        return tempfile.gettempdir()

    def _remove_quietly(self, path: str) -> None:
        if not path:
            return
        try:
            os.remove(path)
        except OSError as e:
            self.logger.debug(f'清理临时弹幕文件 {path} 失败: {e}')

    @staticmethod
    def _align_even(value: float) -> int:
        """向下对齐到不小于 2 的偶数，避免 yuv420p 编码器因奇数尺寸失败。"""
        return max(2, int(value) & ~1)

    def _resolve_norm_size(self, video: str):
        """解析目标输出尺寸 ``(w, h)`` 或透传尺寸名；探测失败返回 ``None`` 放弃缩放。

        - 显式 ``WxH``（或预设别名）不触发 ``FFprobe.get_resolution``；
        - 未设置或缩放倍率时才探测首帧分辨率，失败时不设默认值，保证原视频正常输出。
        """
        if self.output_resize:
            raw = str(self.output_resize).strip()
            if 'x' in raw.lower():
                try:
                    w_s, h_s = raw.lower().split('x', 1)
                    w, h = int(w_s), int(h_s)
                    if w > 0 and h > 0:
                        return (self._align_even(w), self._align_even(h)), None
                except ValueError:
                    pass
                return None, raw
            try:
                scale = float(raw)
            except ValueError:
                return None, raw
            src_w, src_h = FFprobe.get_resolution(video)
            if not (src_w and src_h):
                self.logger.warning(f'获取视频 {video} 分辨率失败, 将跳过缩放参数并按原分辨率渲染.')
                return None, None
            return (self._align_even(src_w * scale), self._align_even(src_h * scale)), None

        src_w, src_h = FFprobe.get_resolution(video)
        if not (src_w and src_h):
            self.logger.warning(f'获取视频 {video} 分辨率失败, 将跳过尺寸归一化并按原视频直接渲染.')
            return None, None
        return (self._align_even(src_w), self._align_even(src_h)), None

    def render_helper(self, video: str, danmaku: str, output: str, to_stdout: bool = False, logfile=None):
        ffmpeg_args = [self.ffmpeg, '-y']
        ffmpeg_args += self.hwaccel_args

        if platform.system().lower() == 'windows':
            danmaku = danmaku.replace("\\", "/").replace(":/", "\\:/")
        
        # 自定义video filter
        if self.advanced_render_args.get('filter_complex'):
            filter_name = '-filter_complex'
            filter_str = self.advanced_render_args.get('filter_complex')
            filter_str = replace_keywords(filter_str, {'danmaku': danmaku})
            # 自定义滤镜保持原有行为：尺寸交给 ffmpeg 的 -s / -noautoscale 处理
            if self.output_resize:
                norm_size, passthrough = self._resolve_norm_size(video)
                if norm_size:
                    scale_args = ['-s', f'{norm_size[0]}x{norm_size[1]}']
                elif passthrough:
                    scale_args = ['-s', passthrough]
                else:
                    scale_args = ['-noautoscale']
            else:
                scale_args = ['-noautoscale']
        else:
            filter_name = '-vf'
            # 统一输出尺寸：B站同一路流在二压前后可能切换分辨率（如 2560x1440 -> 1920x1080），
            # subtitles(libass) 遇到尺寸变化会触发 imgutils 断言失败；在滤镜前规整为固定尺寸，
            # 若分辨率探测失败则放弃 scale/pad 参数，确保原视频正常渲染。
            norm_size, passthrough = self._resolve_norm_size(video)
            if norm_size:
                norm_w, norm_h = norm_size
                filter_str = (
                    f'scale={norm_w}:{norm_h}:force_original_aspect_ratio=decrease,'
                    f'pad={norm_w}:{norm_h}:(ow-iw)/2:(oh-ih)/2,setsar=1,'
                    f"subtitles=filename='{danmaku}'"
                )
                scale_args = []
            elif passthrough:
                filter_str = f"subtitles=filename='{danmaku}'"
                scale_args = ['-s', passthrough]
            else:
                filter_str = f"subtitles=filename='{danmaku}'"
                scale_args = ['-noautoscale']
        
        ffmpeg_args += [
            '-fflags', '+discardcorrupt+genpts',
            '-analyzeduration', '2147483647', '-probesize', '2147483647',
            '-i', video,
            filter_name, filter_str,

            '-c:v', self.vencoder,
            *self.vencoder_args,
            '-c:a', self.aencoder,
            *self.aencoder_args,
            *scale_args,
            output,
        ]

        return self.raw_ffmpeg.call_ffmpeg(ffmpeg_args)

    def render_one(self, video: VideoInfo, output: str, **kwargs):
        if not exists(video.path):
            raise RuntimeError(f'不存在视频文件 {video.path}，跳过渲染.')
        danmaku = kwargs.get('danmaku') or video.dm_file_id
        if not danmaku or not exists(danmaku):
            raise RuntimeError(f'不存在弹幕文件 {danmaku}，跳过渲染.')

        valid_output = safe_filename(output)
        if valid_output != output:
            self.logger.warning(f'输出文件名 {output} 不合法或已存在，已更改为 {valid_output}.')
            output = valid_output   

        # XML 弹幕先转成 ASS（本程序自录的 .ass 会原样返回，临时文件为 None）
        danmaku, temp_danmaku = self._prepare_danmaku(video.path, danmaku)
        start_time = datetime.now()
        try:
            status, info = self.render_helper(video.path, danmaku, output, **kwargs)
        finally:
            # 必须等 ffmpeg 渲染结束才能删：subtitles 滤镜是在渲染期间读这个文件的
            self._remove_quietly(temp_danmaku)
        if status:
            output_info:VideoInfo = copy.deepcopy(video)
            output_info.dtype = 'dm_video'
            output_info.path = output
            output_info.file_id = uuid()
            output_info.size = os.path.getsize(output)
            output_info.ctime = start_time
            output_info.dm_file_id = None
            output_info.src_video_id = video.file_id
            return status, output_info
        else:
            return status, info

    def stop(self):
        self.logger.debug('ffmpeg render stop.')
        self.raw_ffmpeg.stop()
