"""B站 fmp4 原画探测（DMR/LiveAPI/bilibili.py）的单元测试。

覆盖：
- 画质后缀锚定剥离、档位解析、onair 三态返回；
- _collect_fmp4_candidates / _probe_fmp4_origin 的成功、CRLF 与失败分支（不访问网络）；
- 用户 stream_cdn / stream_type / quality 优先策略与 stream_option.bili_origin_probe 开关；
- 已有真原画时不重复请求接口；
- 接口错误码与空 playurl_info 报错。

约定：不访问网络、不落盘。
"""
import unittest

from unit_tests.support import DMRTestCase
from DMR.LiveAPI.bilibili import bilibili

PLAYLIST = "#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:1\n#EXTINF:1.00,\n128758715.m4s\n#EXTINF:1.00,\n128758716.m4s\n"
PLAYLIST_CRLF = PLAYLIST.replace("\n", "\r\n")


class FakeResponse:
    def __init__(self, status=200, text=''):
        self.status_code = status
        self.text = text
        self.headers = {}

    def close(self):
        pass


class FakeSession:
    def __init__(self, playlist_status=200, segment_status=200, playlist_text=PLAYLIST):
        self.playlist_status = playlist_status
        self.segment_status = segment_status
        self.playlist_text = playlist_text
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        if url.endswith('.m3u8'):
            return FakeResponse(self.playlist_status, self.playlist_text)
        return FakeResponse(self.segment_status)


def make_stream(host='https://cdn1.example.com', suffix='_bluray', codec='avc', fmt='fmp4'):
    base = f'/live-bvc/1/live_a4k2q_Shn1pVd_5vi9c{suffix}/index.m3u8?'
    return [{
        'protocol_name': 'http_hls',
        'format': [{
            'format_name': fmt,
            'codec': [{
                'codec_name': codec,
                'base_url': base,
                'url_info': [{'host': host, 'extra': 'qn=10000'}],
            }],
        }],
    }]


def make_api(stream=None, session=None):
    api = bilibili.__new__(bilibili)   # 跳过 __init__，避免请求 room_init
    api.rid = 123
    api.sess = session or FakeSession()
    api.header = {'Referer': 'https://live.bilibili.com', 'User-Agent': 'test'}
    api.get_stream_urls = lambda **kwargs: list(stream or [])
    return api


class TestQualitySuffix(DMRTestCase):
    def test_strip_bluray(self):
        self.assertEqual(
            bilibili._strip_quality_suffix('/live-bvc/1/live_a_1_2_bluray/index.m3u8?'),
            '/live-bvc/1/live_a_1_2/index.m3u8')

    def test_strip_prohevc(self):
        self.assertEqual(
            bilibili._strip_quality_suffix('/live-bvc/1/live_a_1_2_prohevc/index.m3u8'),
            '/live-bvc/1/live_a_1_2/index.m3u8')

    def test_strip_numeric_suffix(self):
        self.assertEqual(
            bilibili._strip_quality_suffix('/live-bvc/1/live_a_1_2_2500.m3u8'),
            '/live-bvc/1/live_a_1_2.m3u8')

    def test_no_suffix_returns_empty(self):
        self.assertEqual(bilibili._strip_quality_suffix('/live-bvc/1/live_a_1_2/index.m3u8?'), '')

    def test_query_is_dropped(self):
        self.assertEqual(
            bilibili._strip_quality_suffix('/live-bvc/1/live_a_1_2_bluray/index.m3u8?qn=10000'),
            '/live-bvc/1/live_a_1_2/index.m3u8')

    def test_stream_id_digits_not_corrupted(self):
        self.assertEqual(
            bilibili._strip_quality_suffix('/live-bvc/1/live_2500_1_2/index.m3u8?'), '')
        self.assertEqual(
            bilibili._strip_quality_suffix('/live-bvc/1/live_2500_1_2_bluray/index.m3u8?'),
            '/live-bvc/1/live_2500_1_2/index.m3u8')


class TestHelpers(DMRTestCase):
    def test_suffix_from_url(self):
        api = make_api()
        self.assertEqual(api._suffix_of({'stream_url': 'https://x/live_1.flv?qn=1&suffix=origin'}), 'origin')

    def test_suffix_from_explicit_field(self):
        api = make_api()
        self.assertEqual(api._suffix_of({'stream_url': 'https://x/live_a_1_2/index.m3u8',
                                         'suffix': 'origin'}), 'origin')

    def test_quality_rank(self):
        self.assertEqual(bilibili._quality_rank('origin'), 3)
        self.assertEqual(bilibili._quality_rank('prohevc'), 2)
        self.assertEqual(bilibili._quality_rank('bluray'), 1)
        self.assertEqual(bilibili._quality_rank(''), 1)

    def test_onair_tristate(self):
        api = make_api()
        api._get_response = lambda: {'code': 0, 'data': {'live_status': 1}}
        self.assertIs(api.onair(), True)
        api._get_response = lambda: {'code': 0, 'data': {'live_status': 0}}
        self.assertIs(api.onair(), False)
        api._get_response = lambda: {'code': -352, 'message': '风控'}
        self.assertIsNone(api.onair())


class TestFmp4Probe(DMRTestCase):
    def test_success(self):
        api = make_api()
        candidates = api._collect_fmp4_candidates(make_stream())
        got = api._probe_fmp4_origin(candidates)
        self.assertIsNotNone(got)
        self.assertTrue(got['probed'])
        self.assertEqual(got['suffix'], 'origin')
        self.assertEqual(got['quality'], 10000)
        self.assertEqual(got['stream_url'],
                         'https://cdn1.example.com/live-bvc/1/live_a4k2q_Shn1pVd_5vi9c/index.m3u8')
        # 播放列表 + 首个分片都被校验过
        self.assertEqual(len(api.sess.calls), 2)

    def test_crlf_playlist_accepted(self):
        api = make_api(session=FakeSession(playlist_text=PLAYLIST_CRLF))
        candidates = api._collect_fmp4_candidates(make_stream())
        got = api._probe_fmp4_origin(candidates)
        self.assertIsNotNone(got)
        self.assertEqual(len(api.sess.calls), 2)

    def test_playlist_403(self):
        api = make_api(session=FakeSession(playlist_status=403))
        candidates = api._collect_fmp4_candidates(make_stream())
        self.assertIsNone(api._probe_fmp4_origin(candidates))

    def test_playlist_without_segments(self):
        api = make_api(session=FakeSession(playlist_text='#EXTM3U\n#EXT-X-VERSION:7\n'))
        candidates = api._collect_fmp4_candidates(make_stream())
        self.assertIsNone(api._probe_fmp4_origin(candidates))

    def test_segment_403(self):
        api = make_api(session=FakeSession(segment_status=403))
        candidates = api._collect_fmp4_candidates(make_stream())
        self.assertIsNone(api._probe_fmp4_origin(candidates))

    def test_non_fmp4_is_skipped(self):
        api = make_api()
        self.assertEqual(api._collect_fmp4_candidates(make_stream(fmt='flv')), [])

    def test_collect_filters_by_cdn_and_stream_type(self):
        api = make_api()
        stream = [
            {
                'protocol_name': 'http_hls',
                'format': [{
                    'format_name': 'fmp4',
                    'codec': [
                        {
                            'codec_name': 'avc',
                            'base_url': '/live-bvc/1/live_a_bluray/index.m3u8?',
                            'url_info': [
                                {'host': 'https://cdn1.example.com', 'extra': 'qn=10000'},
                                {'host': 'https://cdn2.example.com', 'extra': 'qn=10000'},
                            ],
                        },
                        {
                            'codec_name': 'hevc',
                            'base_url': '/live-bvc/1/live_a_prohevc/index.m3u8?',
                            'url_info': [
                                {'host': 'https://cdn2.example.com', 'extra': 'qn=10000'},
                            ],
                        },
                    ],
                }],
            }
        ]
        self.assertEqual(
            api._collect_fmp4_candidates(stream, stream_cdn='cdn2', stream_type='fmp4-hevc'),
            [('https://cdn2.example.com', '/live-bvc/1/live_a/index.m3u8', 'hevc')],
        )
        self.assertEqual(
            api._collect_fmp4_candidates(stream, stream_type='flv'),
            [],
        )


class TestPickStream(DMRTestCase):
    def test_prefers_avc_flv_origin_over_other_origins_and_probed(self):
        api = make_api()
        urls = [
            {'stream_url': 'https://a/live_1.flv?qn=1&suffix=origin', 'quality': 10000, 'stream_type': 'flv-avc'},
            {'stream_url': 'https://b/live_1/index.m3u8?qn=1&suffix=origin', 'quality': 10000, 'stream_type': 'fmp4-avc'},
            {'stream_url': 'https://c/live_1.m3u8?qn=1&suffix=origin', 'quality': 10000, 'stream_type': 'ts-avc'},
            {'stream_url': 'https://d/live_a_1_2/index.m3u8', 'suffix': 'origin', 'probed': True, 'quality': 10000, 'stream_type': 'fmp4-avc'},
        ]
        for _ in range(5):
            self.assertEqual(api._pick_stream(urls)['stream_url'], 'https://a/live_1.flv?qn=1&suffix=origin')

    def test_mixed_avc_flv_and_hevc_fmp4_prefers_avc_flv_origin(self):
        api = make_api()
        urls = [
            {'stream_url': 'https://a/live_1.flv?qn=1&suffix=origin', 'quality': 10000, 'stream_type': 'flv-avc'},
            {'stream_url': 'https://b/live_1/index.m3u8?qn=1&suffix=origin', 'quality': 10000, 'stream_type': 'fmp4-hevc'},
        ]
        for _ in range(5):
            self.assertEqual(api._pick_stream(urls)['stream_url'], 'https://a/live_1.flv?qn=1&suffix=origin')

    def test_prefers_fmp4_origin_over_ts_and_probed_when_no_avc_flv(self):
        api = make_api()
        urls = [
            {'stream_url': 'https://a/live_1.flv?qn=1&suffix=origin', 'quality': 10000, 'stream_type': 'flv-hevc'},
            {'stream_url': 'https://b/live_1.m3u8?qn=1&suffix=origin', 'quality': 10000, 'stream_type': 'ts-hevc'},
            {'stream_url': 'https://c/live_1/index.m3u8?qn=1&suffix=origin', 'quality': 10000, 'stream_type': 'fmp4-hevc'},
            {'stream_url': 'https://d/live_a_1_2/index.m3u8', 'suffix': 'origin', 'probed': True, 'quality': 10000, 'stream_type': 'fmp4-hevc'},
        ]
        for _ in range(5):
            self.assertEqual(api._pick_stream(urls)['stream_url'], 'https://c/live_1/index.m3u8?qn=1&suffix=origin')

    def test_uses_probed_origin_when_no_normal_origin_exists(self):
        api = make_api()
        urls = [
            {'stream_url': 'https://a/live_1_bluray.flv?qn=1&suffix=bluray', 'quality': 10000, 'stream_type': 'flv-avc'},
            {'stream_url': 'https://b/live_1_prohevc/index.m3u8?qn=1&suffix=prohevc', 'quality': 10000, 'stream_type': 'fmp4-hevc'},
            {'stream_url': 'https://c/live_a_1_2/index.m3u8', 'suffix': 'origin', 'probed': True, 'quality': 10000, 'stream_type': 'fmp4-avc'},
        ]
        self.assertEqual(api._pick_stream(urls)['stream_url'], 'https://c/live_a_1_2/index.m3u8')

    def test_prefers_pro_over_bluray(self):
        api = make_api()
        urls = [
            {'stream_url': 'https://a/live_1_bluray.m3u8?qn=1&suffix=bluray', 'quality': 10000, 'stream_type': 'fmp4-avc'},
            {'stream_url': 'https://b/live_1_prohevc.m3u8?qn=1&suffix=prohevc', 'quality': 10000, 'stream_type': 'fmp4-hevc'},
        ]
        self.assertIn('suffix=prohevc', api._pick_stream(urls)['stream_url'])

    def test_fallback_bluray_prefers_avc_flv_then_fmp4(self):
        api = make_api()
        urls = [
            {'stream_url': 'https://a/live_1_bluray.flv?qn=1&suffix=bluray', 'quality': 10000, 'stream_type': 'flv-avc'},
            {'stream_url': 'https://b/live_1_bluray/index.m3u8?qn=1&suffix=bluray', 'quality': 10000, 'stream_type': 'fmp4-avc'},
        ]
        for _ in range(5):
            self.assertIn('.flv', api._pick_stream(urls)['stream_url'])

    def test_non_origin_prefer_origin_false_keeps_selection(self):
        api = make_api()
        urls = [
            {'stream_url': 'https://a/live_1_1500.flv?qn=150&suffix=1500', 'quality': 150},
        ]
        self.assertEqual(
            api._pick_stream(urls, prefer_origin=False)['stream_url'],
            'https://a/live_1_1500.flv?qn=150&suffix=1500',
        )


class FakePlayInfoSession:
    """模拟 getRoomPlayInfo 与 CDN 探测请求，验证端到端优先级与请求次数。"""

    def __init__(self, payloads, working_hosts=None):
        self.payloads = list(payloads)
        self.working_hosts = set(working_hosts or set())
        self.playinfo_calls = 0
        self.probe_calls = []

    def get(self, url, **kwargs):
        if 'getRoomPlayInfo' in url:
            idx = min(self.playinfo_calls, len(self.payloads) - 1)
            self.playinfo_calls += 1
            payload = self.payloads[idx]

            class _JsonResp:
                status_code = 200

                def json(self):
                    return payload

            return _JsonResp()

        self.probe_calls.append(url)
        host = url.split('/')[2]
        if host in self.working_hosts:
            if url.endswith('.m3u8'):
                return FakeResponse(200, PLAYLIST)
            return FakeResponse(206)
        return FakeResponse(403)


def _make_full_api(payloads, working_hosts=None):
    api = bilibili.__new__(bilibili)
    api.rid = 3770753
    api.header = {'Referer': 'https://live.bilibili.com', 'User-Agent': 'test'}
    api.sess = FakePlayInfoSession(payloads, working_hosts=working_hosts)
    api._get_response = lambda: {'code': 0, 'data': {'room_id': 3770753}}
    return api


class TestGetStreamUrl(DMRTestCase):
    def test_returns_probed_candidate(self):
        probed = {'stream_url': 'https://cdn/live_a_1_2/index.m3u8', 'suffix': 'origin',
                  'probed': True, 'quality': 10000, 'stream_cdn': 'cdn'}
        api = make_api(stream=[
            {'stream_url': 'https://cdn/live_a_1_2_bluray/index.m3u8?qn=1&suffix=bluray',
             'quality': 10000, 'stream_cdn': 'cdn', 'stream_type': 'fmp4-avc'},
            probed,
        ])
        self.assertEqual(api.get_stream_url(), 'https://cdn/live_a_1_2/index.m3u8')

    def test_falls_back_without_probe(self):
        api = make_api(stream=[
            {'stream_url': 'https://cdn/live_a_1_2_bluray/index.m3u8?qn=1&suffix=bluray',
             'quality': 10000, 'stream_cdn': 'cdn', 'stream_type': 'fmp4-avc'},
        ])
        self.assertEqual(api.get_stream_url(),
                         'https://cdn/live_a_1_2_bluray/index.m3u8?qn=1&suffix=bluray')

    def test_explicit_stream_type_flv_skips_probe_and_respects_flv(self):
        payload = {
            'code': 0,
            'data': {
                'playurl_info': {
                    'playurl': {
                        'stream': [
                            {
                                'protocol_name': 'http_stream',
                                'format': [{
                                    'format_name': 'flv',
                                    'codec': [{
                                        'codec_name': 'avc',
                                        'current_qn': 10000,
                                        'base_url': '/live_a_bluray.flv',
                                        'url_info': [{'host': 'https://cdn1.example.com', 'extra': '?qn=10000&suffix=bluray'}],
                                    }],
                                }],
                            },
                            {
                                'protocol_name': 'http_hls',
                                'format': [{
                                    'format_name': 'fmp4',
                                    'codec': [{
                                        'codec_name': 'avc',
                                        'current_qn': 10000,
                                        'base_url': '/live_a_bluray/index.m3u8',
                                        'url_info': [{'host': 'https://cdn1.example.com', 'extra': '?qn=10000&suffix=bluray'}],
                                    }],
                                }],
                            },
                        ]
                    }
                }
            }
        }
        api = _make_full_api([payload], working_hosts={'cdn1.example.com'})
        url = api.get_stream_url(bili_watch_cookies='None', stream_type='flv')
        self.assertEqual(url, 'https://cdn1.example.com/live_a_bluray.flv?qn=10000&suffix=bluray')
        self.assertEqual(api.sess.probe_calls, [])
        self.assertEqual(api.sess.playinfo_calls, 1)

    def test_explicit_stream_cdn_only_probes_matching_cdn(self):
        payload = {
            'code': 0,
            'data': {
                'playurl_info': {
                    'playurl': {
                        'stream': [{
                            'protocol_name': 'http_hls',
                            'format': [{
                                'format_name': 'fmp4',
                                'codec': [{
                                    'codec_name': 'avc',
                                    'current_qn': 10000,
                                    'base_url': '/live_a_bluray/index.m3u8',
                                    'url_info': [
                                        {'host': 'https://cdn1.example.com', 'extra': '?qn=10000&suffix=bluray'},
                                        {'host': 'https://cdn2.example.com', 'extra': '?qn=10000&suffix=bluray'},
                                    ],
                                }],
                            }],
                        }]
                    }
                }
            }
        }
        api = _make_full_api([payload], working_hosts={'cdn1.example.com', 'cdn2.example.com'})
        url = api.get_stream_url(bili_watch_cookies='None', stream_cdn='cdn2.example.com')
        self.assertEqual(url, 'https://cdn2.example.com/live_a/index.m3u8')
        self.assertTrue(all('cdn2.example.com' in u for u in api.sess.probe_calls))

    def test_explicit_non_origin_quality_skips_probe(self):
        payload = {
            'code': 0,
            'data': {
                'playurl_info': {
                    'playurl': {
                        'stream': [{
                            'protocol_name': 'http_hls',
                            'format': [{
                                'format_name': 'fmp4',
                                'codec': [
                                    {
                                        'codec_name': 'avc',
                                        'current_qn': 10000,
                                        'base_url': '/live_a_bluray/index.m3u8',
                                        'url_info': [{'host': 'https://cdn1.example.com', 'extra': '?qn=10000&suffix=bluray'}],
                                    },
                                    {
                                        'codec_name': 'avc',
                                        'current_qn': 400,
                                        'base_url': '/live_a_4000/index.m3u8',
                                        'url_info': [{'host': 'https://cdn1.example.com', 'extra': '?qn=400&suffix=4000'}],
                                    },
                                ],
                            }],
                        }]
                    }
                }
            }
        }
        api = _make_full_api([payload], working_hosts={'cdn1.example.com'})
        url = api.get_stream_url(bili_watch_cookies='None', quality=400)
        self.assertIn('qn=400', url)
        self.assertEqual(api.sess.probe_calls, [])

    def test_disabled_by_stream_option(self):
        payload = {
            'code': 0,
            'data': {
                'playurl_info': {
                    'playurl': {
                        'stream': [{
                            'protocol_name': 'http_hls',
                            'format': [{
                                'format_name': 'fmp4',
                                'codec': [{
                                    'codec_name': 'avc',
                                    'current_qn': 10000,
                                    'base_url': '/live_a_bluray/index.m3u8',
                                    'url_info': [{'host': 'https://cdn1.example.com', 'extra': '?qn=10000&suffix=bluray'}],
                                }],
                            }],
                        }]
                    }
                }
            }
        }
        api = _make_full_api([payload], working_hosts={'cdn1.example.com'})
        url = api.get_stream_url(bili_watch_cookies='None', bili_origin_probe=False)
        self.assertIn('_bluray', url)
        self.assertEqual(api.sess.probe_calls, [])

    def test_already_origin_does_not_retry_playurl_api(self):
        payload = {
            'code': 0,
            'data': {
                'playurl_info': {
                    'playurl': {
                        'stream': [{
                            'protocol_name': 'http_hls',
                            'format': [{
                                'format_name': 'fmp4',
                                'codec': [{
                                    'codec_name': 'avc',
                                    'current_qn': 10000,
                                    'base_url': '/live_a/index.m3u8',
                                    'url_info': [{'host': 'https://cdn1.example.com', 'extra': '?qn=10000&suffix=origin'}],
                                }],
                            }],
                        }]
                    }
                }
            }
        }
        api = _make_full_api([payload], working_hosts={'cdn1.example.com'})
        url = api.get_stream_url(bili_watch_cookies='None')
        self.assertIn('suffix=origin', url)
        self.assertEqual(api.sess.playinfo_calls, 1)
        self.assertEqual(api.sess.probe_calls, [])

    def test_avc_flv_origin_skips_probe_even_when_fmp4_has_bluray(self):
        payload = {
            'code': 0,
            'data': {
                'playurl_info': {
                    'playurl': {
                        'stream': [
                            {
                                'protocol_name': 'http_stream',
                                'format': [{
                                    'format_name': 'flv',
                                    'codec': [{
                                        'codec_name': 'avc',
                                        'current_qn': 10000,
                                        'base_url': '/live_a.flv',
                                        'url_info': [{'host': 'https://cdn1.example.com', 'extra': '?qn=10000&suffix=origin'}],
                                    }],
                                }],
                            },
                            {
                                'protocol_name': 'http_hls',
                                'format': [{
                                    'format_name': 'fmp4',
                                    'codec': [{
                                        'codec_name': 'avc',
                                        'current_qn': 10000,
                                        'base_url': '/live_a_bluray/index.m3u8',
                                        'url_info': [{'host': 'https://cdn1.example.com', 'extra': '?qn=10000&suffix=bluray'}],
                                    }],
                                }],
                            },
                        ]
                    }
                }
            }
        }
        api = _make_full_api([payload], working_hosts={'cdn1.example.com'})
        url = api.get_stream_url(bili_watch_cookies='None')
        self.assertEqual(url, 'https://cdn1.example.com/live_a.flv?qn=10000&suffix=origin')
        self.assertEqual(api.sess.probe_calls, [])
        self.assertEqual(api.sess.playinfo_calls, 1)

    def test_explicit_fmp4_type_probes_even_when_flv_is_origin(self):
        payload = {
            'code': 0,
            'data': {
                'playurl_info': {
                    'playurl': {
                        'stream': [
                            {
                                'protocol_name': 'http_stream',
                                'format': [{
                                    'format_name': 'flv',
                                    'codec': [{
                                        'codec_name': 'avc',
                                        'current_qn': 10000,
                                        'base_url': '/live_a.flv',
                                        'url_info': [{'host': 'https://cdn1.example.com', 'extra': '?qn=10000&suffix=origin'}],
                                    }],
                                }],
                            },
                            {
                                'protocol_name': 'http_hls',
                                'format': [{
                                    'format_name': 'fmp4',
                                    'codec': [{
                                        'codec_name': 'avc',
                                        'current_qn': 10000,
                                        'base_url': '/live_a_bluray/index.m3u8',
                                        'url_info': [{'host': 'https://cdn1.example.com', 'extra': '?qn=10000&suffix=bluray'}],
                                    }],
                                }],
                            },
                        ]
                    }
                }
            }
        }
        api = _make_full_api([payload], working_hosts={'cdn1.example.com'})
        url = api.get_stream_url(bili_watch_cookies='None', stream_type='fmp4')
        self.assertEqual(url, 'https://cdn1.example.com/live_a/index.m3u8')
        self.assertTrue(len(api.sess.probe_calls) >= 2)


class TestStreamUrlErrors(DMRTestCase):
    def test_offline_room_raises_clear_error(self):
        api = _make_full_api([{'code': 0, 'message': 'ok', 'data': {'playurl_info': None}}])
        with self.assertRaises(RuntimeError) as ctx:
            api.get_stream_urls(bili_watch_cookies='None')
        self.assertIn('未开播', str(ctx.exception))

    def test_api_error_code_raises_clear_error(self):
        api = _make_full_api([{'code': -352, 'message': '风控', 'data': {}}])
        with self.assertRaises(RuntimeError) as ctx:
            api.get_stream_urls(bili_watch_cookies='None')
        self.assertIn('-352', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
