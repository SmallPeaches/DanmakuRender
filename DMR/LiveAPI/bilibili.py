import json
import logging
import os
import random
import re
import time
from typing import Optional

import requests

from DMR.utils import match1, random_user_agent
try:
    from .BaseAPI import BaseAPI
except ImportError:
    from BaseAPI import BaseAPI

logger = logging.getLogger(__name__)


class bilibili(BaseAPI):
    """B站直播取流。

    B站对观看人数较多的直播间会开启强制二压：开播几分钟后，取流接口的“原画”
    档（qn=10000）只返回 1080P 的蓝光转码流，URL 路径里带 `_bluray` /
    `_prohevc` 等画质后缀。

    开启 `stream_option.bili_origin_probe`（默认 True）时，在需要原画且用户
    未指定非 fmp4 流类型的前提下，会额外探测一次“去掉画质后缀、不带参数”
    的 fmp4 地址：部分 CDN 节点不校验这类地址的签名，拿到的就是真原画，且
    地址本身没有 `expires`，不会 60 分钟断流。

    思路来自 BililiveRecorder issue #796，细节见 docs/bilibili_fmp4_origin.md。
    """

    # 画质后缀（锚定在 /index.m3u8 或 .m3u8 前，避免误伤流名中恰好包含的数字）
    _QUALITY_SUFFIX_RE = re.compile(
        r'(?:_bluray|_prohevc|_proav1|_av1|_2500|_1500|_4000|_8000)(?=(?:/index)?\.m3u8$)'
    )
    _FMP4_PROBE_LIMIT = 12
    _FMP4_PROBE_TIMEOUT_SEC = 8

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
        
    def onair(self) -> Optional[bool]:
        resp = self._get_response()
        code = resp['code']
        if code == 0:
            live_status = resp['data']['live_status']
            if live_status == 1:
                return True
            else:
                return False
        return None

    # ---- 通用工具 --------------------------------------------------------

    @staticmethod
    def _url_param(uri: str, name: str):
        """取 URL query 里的参数，例如 suffix / origin_bitrate。"""
        m = re.search(rf'[?&]{name}=([^&]+)', uri)
        return m.group(1) if m else None

    @staticmethod
    def _quality_rank(suffix: str) -> int:
        """档位排序：origin（真原画）> prohevc/proav1（该编码下的原画）> bluray 等转码流。"""
        if suffix == 'origin':
            return 3
        if suffix and suffix.startswith('pro'):
            return 2
        return 1

    def _suffix_of(self, url_info: dict) -> str:
        """取流地址的档位后缀；探测到的无 query 原画地址靠显式字段标记。"""
        return self._url_param(url_info.get('stream_url', ''), 'suffix') or url_info.get('suffix') or ''

    @staticmethod
    def _normalize_stream_type(stream_type: Optional[str]) -> Optional[str]:
        """兼容旧配置：hls 在所有 B站实现里都对应 fmp4 分片。"""
        if stream_type == 'hls':
            return 'fmp4'
        return stream_type

    @staticmethod
    def _match_stream_cdn(stream_cdn: str, target_cdn: Optional[str]) -> bool:
        if not target_cdn:
            return True
        return stream_cdn == target_cdn or re.search(target_cdn, stream_cdn) is not None

    @classmethod
    def _match_stream_type(cls, stream_type: str, target_type: Optional[str]) -> bool:
        target_type = cls._normalize_stream_type(target_type)
        if not target_type:
            return True
        return target_type in stream_type

    @classmethod
    def _strip_quality_suffix(cls, base_url: str) -> str:
        path = (base_url or '').split('?')[0]
        new_path, count = cls._QUALITY_SUFFIX_RE.subn('', path, count=1)
        return new_path if count else ''

    # ---- fmp4 原画探测（BililiveRecorder#796 的思路） ---------------------

    def _collect_fmp4_candidates(self,
                                 stream: list,
                                 stream_cdn: Optional[str] = None,
                                 stream_type: Optional[str] = None) -> list:
        """收集满足用户 CDN / 流类型要求的去后缀 fmp4 候选。"""
        candidates, seen = [], set()
        for proto in stream or []:
            for fmt in proto.get('format', []):
                if fmt.get('format_name') != 'fmp4':
                    continue
                for codec in fmt.get('codec', []):
                    codec_name = codec.get('codec_name')
                    if not self._match_stream_type(f'fmp4-{codec_name}', stream_type):
                        continue
                    path = self._strip_quality_suffix(codec.get('base_url') or '')
                    if not path:
                        continue
                    for info in codec.get('url_info', []):
                        host = info['host']
                        cdn = host.split('//', 1)[-1]
                        if not self._match_stream_cdn(cdn, stream_cdn):
                            continue
                        key = (host, path, codec_name)
                        if key in seen:
                            continue
                        seen.add(key)
                        candidates.append(key)
        return candidates

    def _probe_fmp4_origin(self, candidates: list) -> Optional[dict]:
        """对去后缀的 fmp4 地址无参数探测真原画，校验播放列表与首个分片。"""
        deadline = time.time() + self._FMP4_PROBE_TIMEOUT_SEC
        tried = 0
        for host, path, codec in candidates[:self._FMP4_PROBE_LIMIT]:
            if time.time() > deadline:
                break
            tried += 1
            url = host + path
            cdn = host.split('//', 1)[-1]
            try:
                resp = self.sess.get(url, headers=self.header, timeout=(3, 5))
                text = resp.text or ''
                if resp.status_code != 200 or not text.startswith('#EXTM3U'):
                    continue
                segs = re.findall(r'^([0-9A-Za-z_\-]+\.(?:m4s|ts))\r?$', text, re.M)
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
                            f'{cdn} {codec} -> {path.split("/")[-2:]}')
                return {
                    'quality': 10000,
                    'stream_cdn': cdn,
                    'stream_type': f'fmp4-{codec}',
                    'stream_url': url,
                    'accept_qn': [10000],
                    'width': None,
                    'height': None,
                    'suffix': 'origin',
                    'probed': True,
                }
            except Exception as e:
                logger.debug(f'Bilibili {self.rid}: fmp4 原画探测 {host} 失败: {e}')

        logger.debug(f'Bilibili {self.rid}: fmp4 原画探测未命中（尝试 {tried} 个地址）')
        return None

    def _has_matching_origin(self,
                             urls: list,
                             stream_cdn: Optional[str] = None,
                             stream_type: Optional[str] = None) -> bool:
        return any(
            self._suffix_of(u) == 'origin'
            and self._match_stream_cdn(u.get('stream_cdn', ''), stream_cdn)
            and self._match_stream_type(u.get('stream_type', ''), stream_type)
            for u in urls
        )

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

    # ---- 取流与全流程筛选逻辑 --------------------------------------------
    #
    # 1. 接口取流（get_stream_urls）：
    #    - 请求 room_init + getRoomPlayInfo 解析全部协议/格式/编码/CDN 流列表；
    #    - 仅当 bili_origin_probe=True、需要原画（quality 为 None 或 10000）、
    #      stream_type 与 fmp4 兼容，且当前尚无满足用户条件的普通原画时，
    #      才收集符合 stream_cdn/stream_type 的去后缀 fmp4 候选探测真原画
    #      （单轮最多 12 个节点 / 8 秒上限；首轮有候选但未命中时再调一次接口重试）。
    # 2. 用户条件筛选（get_stream_url）：
    #    - 先按 stream_cdn（精确/正则）和 stream_type（hls 映射为 fmp4）过滤，
    #      确保用户配置优先；过滤为空时告警并回退至全部流；
    #    - 再按 quality 选定档位（未指定或不存在时取筛选结果中的最高画质）；
    #      若显式指定了非原画 quality（!= 10000），直接随机选流，不干预优先级。
    # 3. 同档位选流（_pick_stream）：
    #    - 需要原画时按以下优先级选择：
    #      (1) 普通原画（suffix=origin 且非 probed）：AVC FLV > fmp4 > 其他；
    #      (2) 探测原画（probed=True，仅普通原画不存在时使用）；
    #      (3) 原画均不存在：保留 pro*（prohevc/proav1）优先于 bluray 等转码流，
    #          同级内同样优先 AVC FLV > fmp4 > 其他。

    def get_stream_urls(self,
                        bili_watch_cookies=None,
                        bili_origin_probe: bool = True,
                        stream_cdn: Optional[str] = None,
                        stream_type: Optional[str] = None,
                        quality: Optional[int] = None,
                        **kwargs) -> list:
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
                                'stream_cdn': host.split('//', 1)[-1],
                                'stream_type': f'{format_name}-{codec_name}',
                                'stream_url': url,
                                'accept_qn': list(http_info.get('accept_qn') or []),
                                'width': media_info.get('width'),
                                'height': media_info.get('height'),
                            })
        except Exception as e:
            raise RuntimeError(f'bilibili {self.rid} 直播流获取错误: {e}')

        if not real_urls:
            raise RuntimeError(f'bilibili {self.rid} 直播间未开播或暂无可用直播流')

        # 仅在开启探测、用户需要原画，且接口尚未返回匹配的普通原画时才探测 fmp4 原画
        wants_origin = quality in (None, 10000)
        if (
            bili_origin_probe
            and wants_origin
            and not self._has_matching_origin(
                real_urls, stream_cdn=stream_cdn, stream_type=stream_type
            )
        ):
            candidates = self._collect_fmp4_candidates(
                stream, stream_cdn=stream_cdn, stream_type=stream_type)
            if candidates:
                probed = self._probe_fmp4_origin(candidates)
                if probed:
                    real_urls.append(probed)
                else:
                    # 第一次没命中时，再取一次接口换一批 CDN 节点重试
                    try:
                        resp = self.sess.get(f_url, params=params, headers=self.header,
                                             cookies=watch_cookies, timeout=5).json()
                        retry_info = (resp.get('data') or {}).get('playurl_info') or {}
                        retry_stream = (retry_info.get('playurl') or {}).get('stream') or []
                        retry_candidates = self._collect_fmp4_candidates(
                            retry_stream, stream_cdn=stream_cdn, stream_type=stream_type)
                        if retry_candidates:
                            probed = self._probe_fmp4_origin(retry_candidates)
                            if probed:
                                real_urls.append(probed)
                    except Exception as e:
                        logger.debug(f'Bilibili {self.rid}: 二次 fmp4 原画探测失败: {e}')

        if max(real_urls, key=lambda x: x['quality'])['quality'] < 10000:
            logger.warning('未登录B站账号，无法录制原画，将录制最低画质直播.')

        logger.debug(self._format_stream_table(real_urls))
        return real_urls

    @staticmethod
    def _choose_by_container(urls: list) -> dict:
        """同级候选内优先 AVC FLV（单连接防 HLS 丢分片），否则优先 fmp4。"""
        avc_flv = [u for u in urls if u.get('stream_type') == 'flv-avc']
        if avc_flv:
            return random.choice(avc_flv)
        fmp4_urls = [u for u in urls if 'fmp4' in (u.get('stream_type') or '')]
        return random.choice(fmp4_urls or urls)

    def _pick_stream(self, urls: list, prefer_origin: bool = True) -> dict:
        """同档位内选流：普通原画（AVC FLV > fmp4 > 其他）> 探测原画 > pro* > 常规流。"""
        if not prefer_origin:
            return random.choice(urls)

        normal_origins = [
            u for u in urls
            if self._suffix_of(u) == 'origin' and not u.get('probed')
        ]
        if normal_origins:
            return self._choose_by_container(normal_origins)

        probed_origins = [
            u for u in urls
            if self._suffix_of(u) == 'origin' and u.get('probed')
        ]
        if probed_origins:
            return random.choice(probed_origins)

        pros = [u for u in urls if self._suffix_of(u).startswith('pro')]
        return self._choose_by_container(pros or urls)

    def get_stream_url(self,
                       stream_cdn=None, 
                       stream_type=None,
                       quality=None,
                       **kwargs) -> str:
        avail_urls = self.get_stream_urls(
            stream_cdn=stream_cdn,
            stream_type=stream_type,
            quality=quality,
            **kwargs,
        )

        # 先按用户要求筛掉不符合的流，再做画质选择（用户配置优先，无论是否为原画）。
        filtered_urls = avail_urls
        if stream_cdn:
            filtered_urls = [
                url_info for url_info in filtered_urls
                if self._match_stream_cdn(url_info['stream_cdn'], stream_cdn)
            ]
        if stream_type:
            filtered_urls = [
                url_info for url_info in filtered_urls
                if self._match_stream_type(url_info['stream_type'], stream_type)
            ]

        wants_origin = quality in (None, 10000)
        if not filtered_urls:
            logger.warning(f'Bilibili{self.rid}没有满足 {stream_cdn},{stream_type},{quality} 的流，将使用默认选项.')
            return self._pick_stream(avail_urls, prefer_origin=wants_origin)['stream_url']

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

        picked = self._pick_stream(selected, prefer_origin=wants_origin)

        if wants_origin:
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
