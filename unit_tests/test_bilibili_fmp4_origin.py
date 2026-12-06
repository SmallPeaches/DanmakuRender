"""B站 fmp4 原画探测（DMR/LiveAPI/bilibili.py）的单元测试。

覆盖：
- 画质后缀剥离、档位解析等纯函数；
- _try_fmp4_origin 的成功/失败分支（伪造成取流响应，不访问网络）；
- 选流时优先使用“去后缀探测到的原画”；
- get_stream_url 的返回与回退。

约定：不访问网络、不落盘。
"""
import unittest

from unit_tests.support import DMRTestCase
from DMR.LiveAPI.bilibili import bilibili

PLAYLIST = "#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:1\n#EXTINF:1.00,\n128758715.m4s\n#EXTINF:1.00,\n128758716.m4s\n"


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

    def test_stream_name(self):
        self.assertEqual(
            bilibili._stream_name('https://x/live-bvc/1/live_a4k2q_Shn1pVd_5vi9c/index.m3u8?q=1'),
            'live_a4k2q_Shn1pVd_5vi9c')


class TestFmp4Bypass(DMRTestCase):
    def test_success(self):
        api = make_api()
        got = api._try_fmp4_origin(make_stream())
        self.assertIsNotNone(got)
        self.assertTrue(got['bypass'])
        self.assertEqual(got['suffix'], 'origin')
        self.assertEqual(got['quality'], 10000)
        self.assertEqual(got['stream_url'],
                         'https://cdn1.example.com/live-bvc/1/live_a4k2q_Shn1pVd_5vi9c/index.m3u8')
        # 播放列表 + 首个分片都被校验过
        self.assertEqual(len(api.sess.calls), 2)

    def test_playlist_403(self):
        api = make_api(session=FakeSession(playlist_status=403))
        self.assertIsNone(api._try_fmp4_origin(make_stream()))

    def test_playlist_without_segments(self):
        api = make_api(session=FakeSession(playlist_text='#EXTM3U\n#EXT-X-VERSION:7\n'))
        self.assertIsNone(api._try_fmp4_origin(make_stream()))

    def test_segment_403(self):
        api = make_api(session=FakeSession(segment_status=403))
        self.assertIsNone(api._try_fmp4_origin(make_stream()))

    def test_non_fmp4_is_skipped(self):
        api = make_api()
        self.assertIsNone(api._try_fmp4_origin(make_stream(fmt='flv')))

    def test_disabled_by_env_flag(self):
        api = make_api()
        old = bilibili._FMP4_BYPASS_ENABLED
        bilibili._FMP4_BYPASS_ENABLED = False
        try:
            self.assertIsNone(api._try_fmp4_origin(make_stream()))
        finally:
            bilibili._FMP4_BYPASS_ENABLED = old


class TestPickStream(DMRTestCase):
    def test_prefers_bypass_origin(self):
        api = make_api()
        urls = [
            {'stream_url': 'https://a/live_1.flv?qn=1&suffix=origin', 'quality': 10000},
            {'stream_url': 'https://b/live_a_1_2/index.m3u8', 'suffix': 'origin', 'bypass': True, 'quality': 10000},
        ]
        self.assertEqual(api._pick_stream(urls)['stream_url'], 'https://b/live_a_1_2/index.m3u8')

    def test_prefers_origin_over_pro(self):
        api = make_api()
        urls = [
            {'stream_url': 'https://a/live_1_prohevc.m3u8?qn=1&suffix=prohevc', 'quality': 10000},
            {'stream_url': 'https://b/live_1.m3u8?qn=1&suffix=origin', 'quality': 10000},
        ]
        self.assertIn('suffix=origin', api._pick_stream(urls)['stream_url'])

    def test_prefers_pro_over_bluray(self):
        api = make_api()
        urls = [
            {'stream_url': 'https://a/live_1_bluray.m3u8?qn=1&suffix=bluray', 'quality': 10000},
            {'stream_url': 'https://b/live_1_prohevc.m3u8?qn=1&suffix=prohevc', 'quality': 10000},
        ]
        self.assertIn('suffix=prohevc', api._pick_stream(urls)['stream_url'])


class TestGetStreamUrl(DMRTestCase):
    def test_returns_bypass_candidate(self):
        bypass = {'stream_url': 'https://cdn/live_a_1_2/index.m3u8', 'suffix': 'origin',
                  'bypass': True, 'quality': 10000, 'stream_cdn': 'cdn'}
        api = make_api(stream=[
            {'stream_url': 'https://cdn/live_a_1_2_bluray/index.m3u8?qn=1&suffix=bluray',
             'quality': 10000, 'stream_cdn': 'cdn', 'stream_type': 'fmp4-avc'},
            bypass,
        ])
        self.assertEqual(api.get_stream_url(), 'https://cdn/live_a_1_2/index.m3u8')

    def test_falls_back_without_bypass(self):
        api = make_api(stream=[
            {'stream_url': 'https://cdn/live_a_1_2_bluray/index.m3u8?qn=1&suffix=bluray',
             'quality': 10000, 'stream_cdn': 'cdn', 'stream_type': 'fmp4-avc'},
        ])
        self.assertEqual(api.get_stream_url(),
                         'https://cdn/live_a_1_2_bluray/index.m3u8?qn=1&suffix=bluray')

    def test_explicit_stream_type_filters_bypass(self):
        bypass = {'stream_url': 'https://cdn/live_a_1_2/index.m3u8', 'suffix': 'origin',
                  'bypass': True, 'quality': 10000, 'stream_cdn': 'cdn', 'stream_type': 'fmp4-avc'}
        api = make_api(stream=[
            {'stream_url': 'https://cdn/live_a_1_2_bluray.flv?qn=1&suffix=bluray',
             'quality': 10000, 'stream_cdn': 'cdn', 'stream_type': 'flv-avc'},
            bypass,
        ])
        self.assertEqual(api.get_stream_url(stream_type='flv'),
                         'https://cdn/live_a_1_2_bluray.flv?qn=1&suffix=bluray')


class FakeJsonSession:
    """只返回一个固定 JSON 的假 session，用于测 get_stream_urls 的异常分支。"""

    def __init__(self, payload):
        self.payload = payload

    def get(self, url, **kwargs):
        payload = self.payload

        class _Resp:
            status_code = 200

            def json(self):
                return payload

        return _Resp()


class TestStreamUrlErrors(DMRTestCase):
    def _api(self, payload):
        api = bilibili.__new__(bilibili)
        api.rid = 3770753
        api.header = {}
        api.sess = FakeJsonSession(payload)
        api._get_response = lambda: {'code': 0, 'data': {'room_id': 3770753}}
        return api

    def test_offline_room_raises_clear_error(self):
        api = self._api({'code': 0, 'message': 'ok', 'data': {'playurl_info': None}})
        with self.assertRaises(RuntimeError) as ctx:
            api.get_stream_urls(bili_watch_cookies='None')
        self.assertIn('未开播', str(ctx.exception))

    def test_api_error_code_raises_clear_error(self):
        api = self._api({'code': -352, 'message': '风控', 'data': {}})
        with self.assertRaises(RuntimeError) as ctx:
            api.get_stream_urls(bili_watch_cookies='None')
        self.assertIn('-352', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
