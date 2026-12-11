from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import zipfile


__all__ = ('check_ffmpeg', 'check_biliup', 'ToolsList')

logger = logging.getLogger(__name__)


def _is_non_interactive() -> bool:
    """是否为无交互环境（禁止自动下载或 stdin 非终端）。"""
    if os.environ.get('DMR_NO_AUTO_INSTALL'):
        return True
    try:
        return not (sys.stdin and sys.stdin.isatty())
    except Exception:
        return True


def _probe_version(cmd: list[str]) -> str | None:
    """安全探测 PATH 中的可执行工具版本，不遗留未关闭的管道。"""
    if not shutil.which(cmd[0]):
        return None
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            timeout=5,
            text=True,
            encoding='utf-8',
            errors='ignore',
        )
        return res.stdout or ''
    except Exception:
        return None


def check_ffmpeg():
    if os.path.exists('tools/ffmpeg.exe') and os.path.exists('tools/ffprobe.exe'):
        ToolsList.set('ffmpeg', 'tools/ffmpeg.exe')
        ToolsList.set('ffprobe', 'tools/ffprobe.exe')
        return True

    ffmpeg_out = _probe_version(['ffmpeg', '-version'])
    if ffmpeg_out and 'ffmpeg version' in ffmpeg_out:
        ToolsList.set('ffmpeg', 'ffmpeg')
    ffprobe_out = _probe_version(['ffprobe', '-version'])
    if ffprobe_out and 'ffprobe version' in ffprobe_out:
        ToolsList.set('ffprobe', 'ffprobe')
    if ToolsList.get('ffmpeg', auto_install=False):
        return True

    if _is_non_interactive():
        logger.error('FFmpeg 未正确安装，非交互环境下跳过自动安装，请手动安装或配置 executable_tools_path。')
        return 1

    if sys.platform == 'win32':
        try:
            input('FFmpeg 未正确安装，回车自动安装:')
        except (EOFError, KeyboardInterrupt):
            logger.error('FFmpeg 未正确安装，已取消自动安装。')
            return 1
        
        import requests
        print('正在下载FFmpeg (约80MB, 若下载速度过慢可以参考教程自行下载).')
        r = requests.get('https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip',stream=True)
        content = b''
        for i,chunk in enumerate(r.iter_content(1024*64)):
            print(f'\r已下载{i/16:.1f}MB.',end='')
            content += chunk
        print('')
        with open('./tools/ffmpeg-release-essentials.zip','wb') as f:
            f.write(content)

        # 检测 ffmpeg-release-essentials 完整性
        try:
            f = zipfile.ZipFile('./tools/ffmpeg-release-essentials.zip','r')
        except Exception as e:
            logger.error("FFmpeg 安装过程出错，请检查网络连接: %s", e)
            return 1

        for file in f.namelist():
            f.extract(file,'./tools')
        f.close()
        ffmpeg_dir_list = [f for f in os.listdir('./tools') if 'essentials_build' in f]
        ffmpeg_version = sorted(ffmpeg_dir_list)[-1]
        shutil.move(f'./tools/{ffmpeg_version}/bin/ffmpeg.exe','./tools/ffmpeg.exe')
        shutil.move(f'./tools/{ffmpeg_version}/bin/ffplay.exe','./tools/ffplay.exe')
        shutil.move(f'./tools/{ffmpeg_version}/bin/ffprobe.exe','./tools/ffprobe.exe')

        # 清理下载文件
        shutil.rmtree(f'./tools/{ffmpeg_version}')
        os.remove("./tools/ffmpeg-release-essentials.zip")
        print('FFmpeg 安装完成.')
        ToolsList.set('ffmpeg', 'tools/ffmpeg.exe')
        ToolsList.set('ffprobe', 'tools/ffprobe.exe')
        return True
    else:
        logger.error("FFmpeg 未正确安装，请参考安装文档。")
        return 1

def check_biliup():
    if os.path.exists("./tools/biliup.exe"):
        ToolsList.set('biliup', 'tools/biliup.exe')
        return True
    elif os.path.exists("./tools/biliup"):
        ToolsList.set('biliup', 'tools/biliup')
        return True

    if shutil.which('biliup'):
        try:
            res = subprocess.run(
                ['biliup', 'upload', '-help'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                timeout=5,
            )
            if res.returncode == 0:
                ToolsList.set('biliup', "biliup")
                return True
        except Exception:
            pass

    if _is_non_interactive():
        logger.error("Biliup 未正确安装，非交互环境下跳过自动安装，请手动安装或配置 executable_tools_path。")
        return 1

    if sys.platform == 'win32':
        if not os.access("./tools/biliup.exe", os.F_OK):
            try:
                input("Biliup未正确安装, 回车自动安装:")
            except (EOFError, KeyboardInterrupt):
                logger.error("Biliup 未正确安装，已取消自动安装。")
                return 1

            import requests
            r = requests.get('https://github.com/biliup/biliup/releases/download/v1.1.28/biliupR-v1.1.28-x86_64-windows.zip', stream=True)

            # 下载
            content = b''
            for i, chunk in enumerate(r.iter_content(1024*64)):
                print(f'\r已下载{i/16:.1f}MB.', end='')
                content += chunk
            print('')

            # 写入文件
            os.makedirs('.temp', exist_ok=True)
            with open('.temp/biliuprs.zip', 'wb') as f:
                f.write(content)
            
            # 检测文件完整性
            try:
                f = zipfile.ZipFile('.temp/biliuprs.zip', 'r')
            except Exception as e:
                logger.error("Biliup 安装过程出错，请检查网络连接或参考教程自行下载: %s", e)
                return 1

            # 解压
            for file in f.namelist():
                f.extract(file, '.temp')
            f.close()

            file_dir = [f for f in os.listdir('.temp') if 'biliupR-' in f]
            file_dir = sorted(file_dir)[-1]

            # 文件归位
            shutil.move(f'.temp/{file_dir}/biliup.exe', './tools/biliup.exe')

            # 删除下载文件
            shutil.rmtree(f'.temp/{file_dir}')
            os.remove('.temp/biliuprs.zip')

            print("Biliup 安装完成.")
        ToolsList.set('biliup', "tools/biliup.exe")
        return True
    
    else:
        if not os.path.exists("tools/biliup"):
            logger.error("Biliup 未正确安装，请参考安装文档。")
            return 1
        ToolsList.set('biliup', "tools/biliup")
        return True
    return 1 

class ToolsList(dict):
    _tools = {}

    @classmethod
    def get(cls, name:str, auto_install=True):
        if not cls._tools.get(name) and auto_install:
            if name == 'biliup':
                check_biliup()
            elif name == 'ffmpeg' or name == 'ffprobe':
                check_ffmpeg()

        return cls._tools.get(name)
    
    @classmethod
    def set(cls, name:str, path:str):
        cls._tools[name] = path