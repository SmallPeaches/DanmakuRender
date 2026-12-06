import json
import logging
import os
import random
import re
import time

import requests

from DMR.utils import match1, random_user_agent
try:
    from .BaseAPI import BaseAPI
except ImportError:
    from BaseAPI import BaseAPI

logger = logging.getLogger(__name__)


class bilibili(BaseAPI):
    """B站直播取流。

    B站 对观看人数较多的直播间会开启强制二压：开播几分钟后，取流接口的“原画”
    档（qn=10000）只返回 1080P 的蓝光转码流，URL 路径里带 `_bluray` /
    `_prohevc` 等画质后缀。

    这里在正常取流之外，会再探测一次“去掉画质后缀、不带任何参数”的 fmp4 地址：
    部分 CDN 节点不校验这类地址的签名，拿到的就是真原画，而且地址本身没有
    `expires`，不会 60 分钟断流。

    思路来自 BililiveRecorder issue #796，细节见 docs/bilibili_fmp4_origin.md。
    """

    # 画质后缀：去掉后就是原画路径
    _QUALITY_SUFFIXES = ('_bluray', '_prohevc', '_proav1', '_av1', '_2500', '_1500', '_4000', '_8000')
    # 可用环境变量 DMR_BILI_FMP4_BYPASS=0 关闭原画探测
    _FMP4_BYPASS_ENABLED = os.environ.get('DMR_BILI_FMP4_BYPASS', '1').lower() not in ('0', 'false', 'no', 'off')

    def __init__(self,rid) -> None:
        self.rid = rid
        self.sess = requests.Session()
        self.header = {
            'Referer': 'https://live.bilibili.com',
            'User-Agent': random_user_agent(),
        }

        # 获取标准房间号
        room_json = self._get_response()
        self.rid = room_json["data"]["room_id"]

    def _get_response(self):
        r_url = 'https://api.live.bilibili.com/room/v1/Room/room_init?id={}'.format(self.rid)
        res = self.sess.get(r_url, timeout=5, headers=self.header).json()
        return res

    def is_available(self) -> bool:
        code = self._get_response()['code']
        if code == 0:
            return True
        else:
            return False
        
    def onair(self) -> bool:
        resp = self._get_response()
        code = resp['code']
        if code == 0:
            live_status = resp['data']['live_status']
            if live_status == 1:
                return True
            else:
                return False

    # ---- 通用工具 --------------------------------------------------------

    @staticmethod
    def _url_param(uri: str, name: str):
        """取 URL query 里的参数，例如 suffix / origin_bitrate。"""
        m = re.search(rf'[?&]{name}=([^&]+)', uri)
        return m.group(1) if m else None

    @staticmethod
    def _stream_name(url: str) -> str:
        """从流地址里取出流名（live_xxx_xxx_xxx）。"""
        path = url.split('?')[0]
        m = re.search(r'(live_[^/]+?)(?:/index\.m3u8|\.(?:flv|m3u8|ts))$', path)
        return m.group(1) if m else path.rsplit('/', 1)[-1]

    @staticmethod
    def _quality_rank(suffix: str) -> int:
        """档位排序：origin（真原画）> prohevc/proav1（该编码下的原画）> bluray 等转码流。"""
        if suffix == 'origin':
            return 3
        if suffix and suffix.startswith('pro'):
            return 2
        return 1

    def _suffix_of(self, url_info: dict) -> str:
        """取一流传的档位后缀；去后缀拿到的原画地址没有 query，靠显式字段标记。"""
        return self._url_param(url_info.get('stream_url', ''), 'suffix') or url_info.get('suffix') or ''

    @staticmethod
    def _has_fmp4(urls: list) -> bool:
        return any('fmp4' in (u.get('stream_type') or '') for u in urls)

    # ---- fmp4 原画探测（BililiveRecorder#796 的思路） ---------------------
    # 部分 CDN 节点对 fmp4 HLS 不校验 URL 签名：把 base_url 里的画质后缀
    # （_bluray/_prohevc/_2500/_1500/_4000…）去掉、不带任何 query 访问，
    # 拿到的就是真原画，而且没有 expires，不会 60 分钟断流。

    @classmethod
    def _strip_quality_suffix(cls, base_url: str) -> str:
        path = (base_url or '').split('?')[0]
        for suffix in cls._QUALITY_SUFFIXES:
            if suffix in path:
                return path.replace(suffix, '')
        return ''

    def _try_fmp4_origin(self, stream: list):
        """收集 fmp4 的 CDN 地址，去后缀 + 无参数探测真原画；成功返回一条候选。"""
        if not self._FMP4_BYPASS_ENABLED:
            return None
        candidates, seen = [], set()
        for proto in stream or []:
            for fmt in proto.get('format', []):
                if fmt.get('format_name') != 'fmp4':
                    continue
                for codec in fmt.get('codec', []):
                    path = self._strip_quality_suffix(codec.get('base_url') or '')
                    if not path:
                        continue
                    for info in codec.get('url_info', []):
                        key = (info['host'], path, codec.get('codec_name'))
                        if key in seen:
                            continue
                        seen.add(key)
                        candidates.append(key)

        deadline = time.time() + 8      # 最多探测 8 秒，失败就走正常取流
        for host, path, codec in candidates[:12]:
            if time.time() > deadline:
                break
            url = host + path
            try:
                resp = self.sess.get(url, headers=self.header, timeout=(3, 5))
                text = resp.text or ''
                if resp.status_code != 200 or not text.startswith('#EXTM3U'):
                    continue
                segs = re.findall(r'^([0-9A-Za-z_\-]+\.(?:m4s|ts))$', text, re.M)
                if not segs:
                    continue
                # 再校验首个分片可下载，避免拿到空壳/无效播放列表
                seg_url = url.rsplit('/', 1)[0] + '/' + segs[0]
                seg = self.sess.get(seg_url, headers={**self.header, 'Range': 'bytes=0-1023'},
                                    timeout=(3, 5), stream=True)
                ok = seg.status_code in (200, 206)
                seg.close()
                if not ok:
                    continue
                logger.info(f'Bilibili {self.rid}: fmp4 原画探测成功 '
                            f'{host.split("//")[1]} {codec} -> {path.split("/")[-2:]}')
                return {
                    'quality': 10000,
                    'stream_cdn': host.split('//')[1],
                    'stream_type': f'fmp4-{codec}',
                    'stream_url': url,
                    'accept_qn': [10000],
                    'width': None,
                    'height': None,
                    'suffix': 'origin',
                    'bypass': True,
                }
            except Exception as e:
                logger.debug(f'Bilibili {self.rid}: fmp4 原画探测 {host} 失败: {e}')

        logger.debug(f'Bilibili {self.rid}: fmp4 原画探测未命中（尝试 {min(len(candidates), 12)} 个地址）')
        return None

    # ---- 档位展示 --------------------------------------------------------

    def _format_stream_table(self, urls: list) -> str:
        groups = {}
        accept_qn = set()
        for url_info in urls:
            suffix = self._suffix_of(url_info) or '-'
            key = (url_info['quality'], url_info['stream_type'],
                   url_info.get('width'), url_info.get('height'), suffix)
            accept_qn.update(url_info.get('accept_qn') or [])
            info = groups.setdefault(key, {
                'cnt': 0,
                'bitrate': self._url_param(url_info['stream_url'], 'origin_bitrate') or '-',
            })
            info['cnt'] += 1

        lines = [f'Bilibili {self.rid} 可用档位 accept_qn={sorted(accept_qn)}:']
        for key, info in sorted(groups.items(),
                                key=lambda kv: (-kv[0][0],
                                                -((kv[0][2] or 0) * (kv[0][3] or 0)),
                                                kv[0][4] != 'origin')):
            quality, stream_type, width, height, suffix = key
            mark = ' <- origin' if suffix == 'origin' else ''
            size = f'{width or "?"}x{height or "?"}'
            lines.append(f'  qn={quality} {stream_type} {size} '
                         f'suffix={suffix} origin_bitrate={info["bitrate"]} '
                         f'地址x{info["cnt"]}{mark}')
        return '\n'.join(lines)

    # ---- 取流 ------------------------------------------------------------

    def get_stream_urls(self,
                        bili_watch_cookies=None,
                        **kwargs) -> dict:
        bili_watch_cookies = bili_watch_cookies or '.login_info/.bili_watch_cookies.json'
        watch_cookies = {}
        if bili_watch_cookies.lower() != 'none':
            try:
                if not os.path.exists(bili_watch_cookies) and os.path.exists('.login_info/bilibili.json'):
                    bili_watch_cookies = '.login_info/bilibili.json'
                elif not os.path.exists(bili_watch_cookies):
                    from DMR.Uploader.biliuprs import biliuprs
                    logger.info(f'即将登录用于B站获取直播流的账号，如果不想登录请设置bili_watch_cookies为空.')
                    biliuprs(cookies=bili_watch_cookies)
                with open(bili_watch_cookies, 'r') as f:
                    cookies = json.load(f)
                watch_cookies = {c['name']: c['value'] for c in cookies['cookie_info']['cookies']}
                logger.info(f'正在使用 {bili_watch_cookies} 的cookies登录B站.')
            except Exception as e:
                logger.warning(f'B站观看cookies设置错误:{e}，即将使用无登录模式.')

        res = self._get_response()
        room_id = res['data']['room_id']
        f_url = 'https://api.live.bilibili.com/xlive/web-room/v2/index/getRoomPlayInfo'
        params = {
            'room_id': room_id,
            'platform': 'html5',
            'protocol': '0,1',
            'format': '0,1,2',
            'codec': '0,1,2',   # 0:avc, 1:hevc, 2:av1
            'qn': 25000,
            'ptype': 8,
            'dolby': 5,
            'panorama': 1
        }
        resp = self.sess.get(f_url, params=params, headers=self.header, cookies=watch_cookies, timeout=5).json()
        if resp.get('code') != 0:
            raise RuntimeError(f'bilibili {self.rid} 直播流获取失败: '
                               f'code={resp.get("code")} message={resp.get("message")}')
        playurl_info = (resp.get('data') or {}).get('playurl_info')
        if not playurl_info:
            # 未开播 / 轮播 / 特殊房间 / 接口风控时都会是 null，这里给出明确原因，
            # 避免抛 "'NoneType' object is not subscriptable" 这种难以排查的报错
            raise RuntimeError(f'bilibili {self.rid} 直播间未开播或暂无可用直播流')
        real_urls = []
        try:
            stream = playurl_info['playurl']['stream']
            for protocol_info in stream:
                for format_info in protocol_info['format']:
                    format_name = format_info['format_name']
                    for http_info in format_info['codec']:
                        base_url = http_info['base_url']
                        codec_name = http_info['codec_name']
                        media_info = http_info.get('media_info') or {}
                        for info in http_info['url_info']:
                            host = info['host']
                            extra = info['extra']
                            url = host + base_url + extra
                            real_urls.append({
                                'quality': http_info['current_qn'],
                                'stream_cdn': host.split('//')[1],
                                'stream_type': f'{format_name}-{codec_name}',
                                'stream_url': url,
                                'accept_qn': list(http_info.get('accept_qn') or []),
                                'width': media_info.get('width'),
                                'height': media_info.get('height'),
                            })
        except Exception as e:
            raise RuntimeError(f'bilibili {self.rid} 直播流获取错误: {e}')

        # 尝试用 fmp4 去后缀的方式拿真原画（部分 CDN 节点不校验签名，且地址无 expires）
        bypass = self._try_fmp4_origin(stream)
        if bypass:
            real_urls.append(bypass)
        elif self._has_fmp4(real_urls):
            # 第一次没命中就再取一次接口，换一批 CDN 节点（host 是轮换的）
            try:
                resp = self.sess.get(f_url, params=params, headers=self.header,
                                     cookies=watch_cookies, timeout=5).json()
                stream = resp['data']['playurl_info']['playurl']['stream']
                bypass = self._try_fmp4_origin(stream)
                if bypass:
                    real_urls.append(bypass)
            except Exception as e:
                logger.debug(f'Bilibili {self.rid}: 二次 fmp4 原画探测失败: {e}')

        if max(real_urls, key=lambda x: x['quality'])['quality'] < 10000:
            logger.warning('未登录B站账号，无法录制原画，将录制最低画质直播.')

        logger.debug(self._format_stream_table(real_urls))
        return real_urls

    def _pick_stream(self, urls: list) -> dict:
        """同档位里优先真原画（suffix=origin），其次该编码下的原画（prohevc/proav1）。"""
        origins = [u for u in urls if self._suffix_of(u) == 'origin']
        if origins:
            # 去后缀探测到的 fmp4 原画没有 expires，不会 60 分钟断流，优先用它
            bypass = [u for u in origins if u.get('bypass')]
            return random.choice(bypass or origins)
        pros = [u for u in urls if self._suffix_of(u).startswith('pro')]
        if pros:
            return random.choice(pros)
        return random.choice(urls)

    def get_stream_url(self,
                       stream_cdn=None, 
                       stream_type=None,
                       quality=None,
                       **kwargs) -> str:
        avail_urls = self.get_stream_urls(**kwargs)

        # 先按用户要求筛掉不符合的流，再做画质选择。
        #
        # 注意：这里必须先过滤再选画质，否则"指定流类型"会被静默忽略 ——
        # 原实现虽然算了 selected_urls，但随后又被一行"只按 quality 选"的赋值
        # 整个覆盖，导致无论传什么 stream_type（hls/fmp4/ts-avc…）都会走到
        # ``random.choice(avail_urls)``，随机返回任意一路（通常是 flv）。
        if stream_type == 'hls':
            # 兼容旧配置：hls 在所有 B站实现里都对应 fmp4 分片
            stream_type = 'fmp4'

        filtered_urls = avail_urls
        if stream_cdn:
            filtered_urls = [
                url_info for url_info in filtered_urls
                if url_info['stream_cdn'] == stream_cdn
                or re.search(stream_cdn, url_info['stream_cdn']) is not None
            ]
        if stream_type:
            filtered_urls = [
                url_info for url_info in filtered_urls
                if stream_type in url_info['stream_type']
            ]

        if not filtered_urls:
            logger.warning(f'Bilibili{self.rid}没有满足 {stream_cdn},{stream_type},{quality} 的流，将使用默认选项.')
            return self._pick_stream(avail_urls)['stream_url']

        if quality:
            selected_quality = quality
        else:
            selected_quality = max(filtered_urls, key=lambda x: x['quality'])['quality']

        selected = [url_info for url_info in filtered_urls
                    if url_info['quality'] == selected_quality]

        if not selected:
            # 指定画质在筛选结果里不存在时，退回该筛选条件下的最高画质
            best_quality = max(filtered_urls, key=lambda x: x['quality'])['quality']
            selected = [url_info for url_info in filtered_urls
                        if url_info['quality'] == best_quality]

        picked = self._pick_stream(selected)

        suffix = self._suffix_of(picked) or '-'
        if self._quality_rank(suffix) < 2:
            logger.warning(
                f'Bilibili {self.rid} 未取到原画（suffix={suffix}），可能是开播窗口已过'
                f'（B站 二压）或账号无原画权限。当前可用档位:\n'
                f'{self._format_stream_table(avail_urls)}')
        return picked['stream_url']

    def get_info(self) -> tuple:
        try:
            resp = self.sess.get(f'https://api.live.bilibili.com/xlive/web-room/v1/index/getInfoByRoom?room_id={self.rid}', headers=self.header, timeout=5).json()
            data = resp['data']
            
            title = data['room_info']['title']
            uname = data['anchor_info']['base_info']['uname']
            face_url = data['anchor_info']['base_info']['face']
            cover_url = data['room_info']['cover']
        
        # 海外服务器可能报错就用下面的方法
        except Exception as e:
            resp = self.sess.get(f'https://api.live.bilibili.com/room/v1/Room/get_info?room_id={self.rid}', headers=self.header, timeout=5).json()
            title = resp['data']['title']
            cover_url = resp['data']['user_cover']

            resp = self.sess.get(f'https://api.live.bilibili.com/live_user/v1/UserInfo/get_anchor_in_room?roomid={self.rid}', headers=self.header, timeout=5).json()
            info = resp['data']['info']
            uname = info['uname']
            face_url = info['face']

        return title, uname, face_url, cover_url
    
    def get_stream_header(self) -> dict:
        return self.header
