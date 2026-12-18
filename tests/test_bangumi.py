import json
import os
import socket
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import StreamRequestHandler, ThreadingTCPServer
from threading import Event, Thread
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from bangumi import (
    API_URL, BangumiClient, Subject, book_language, choose_file_languages, display_rows,
    fallback_book_query, find_subjects, parse_proxy, search_books, volume_number,
)


def subject(n, title, chinese='', series=False, platform='小说', **fields):
    return {'id': n, 'name': title, 'name_cn': chinese, 'series': series,
            'platform': platform, 'nsfw': False, 'type': 1} | fields


def related(item, relation):
    return {key: item[key] for key in ('id', 'name', 'name_cn', 'type')} | {'relation': relation}


class BangumiSearchTest(unittest.TestCase):
    def setUp(self):
        novel = subject(328731, '義妹生活', '义妹生活', True)
        manga = subject(342552, '義妹生活', '义妹生活', True, '漫画')
        first = subject(318474, '義妹生活')
        novel_two = subject(328734, '義妹生活 (2)')
        manga_two = subject(408476, '義妹生活 (2)', platform='漫画')
        extra = subject(497085, '義妹生活 アートワークス')
        restricted = subject(900000, '義妹生活 (3)', nsfw=True)
        silent_witch = subject(341376, 'サイレント・ウィッチ 沈黙の魔女の隠しごと', 'Silent Witch 沉默魔女的秘密', True)
        silent_witch_first = subject(338043, silent_witch['name'])
        silent_witch_two = subject(348566, 'サイレント・ウィッチ II 沈黙の魔女の隠しごと')
        self.data = {item['id']: item for item in (
            novel, manga, first, novel_two, manga_two, extra, restricted,
            silent_witch, silent_witch_first, silent_witch_two,
        )}
        self.links = {
            328731: [related(first, '单行本'), related(novel_two, '单行本'), related(manga, '书籍'),
                     related(extra, '画集'), related(restricted, '单行本')],
            342552: [related(manga_two, '单行本')],
            318474: [related(novel, '系列')], 328734: [related(novel, '系列')],
            408476: [related(manga, '系列')], 900000: [related(novel, '系列')],
            341376: [related(silent_witch_first, '单行本'), related(silent_witch_two, '单行本')],
            338043: [related(silent_witch, '系列')], 348566: [related(silent_witch, '系列')],
        }
        self.client = BangumiClient(Mock(), Event(), 3)
        self.client._request = Mock(side_effect=self.request)

    def request(self, url, payload, authenticated):
        if url.startswith(API_URL + '/search'):
            nsfw = payload['filter'].get('nsfw')
            if nsfw is True:
                ids = (900000,)
            elif payload['keyword'] == self.data[348566]['name']:
                ids = (341376, 348566)
            else:
                ids = (328731, 342552, 328734, 408476)
            if nsfw is None and authenticated:
                ids = (*ids, 900000)
            items = [self.data[n] for n in ids]
            return json.dumps({'data': items}).encode()
        path = url.removeprefix(API_URL + '/subjects/').split('/')
        item = int(path[0])
        result = self.links.get(item, []) if len(path) > 1 else self.data.get(item)
        if result is None:
            raise HTTPError(url, 404, 'not found', {}, None)
        return json.dumps(result).encode()

    def test_volume_ranking_and_language_alias(self):
        results = find_subjects(self.client, '义妹生活 2')
        self.assertEqual({item.id for item in results[:2]}, {328734, 408476})
        self.assertEqual([item.volume for item in results[:2]], [2, 2])
        self.assertEqual({item.parent.id for item in results[:2]}, {328731, 342552})
        self.assertEqual(len({item.id for item in results}), len(results))
        self.assertNotIn(497085, {item.id for item in results})
        first, = find_subjects(self.client, '义妹生活', scope='books', result_limit=1)
        self.assertEqual(first.id, 318474)

    def test_scopes_and_exact_id(self):
        self.assertEqual({item.id for item in find_subjects(self.client, '义妹生活', scope='series')}, {328731, 342552})
        self.assertTrue(all(not item.is_series for item in find_subjects(self.client, '义妹生活', scope='books')))
        result, = find_subjects(self.client, '不相关的书名', subject_id='328734', scope='series')
        self.assertEqual((result.id, result.parent.id, result.volume), (328734, 328731, 2))
        self.assertEqual(find_subjects(self.client, subject_id='https://example.com'), [])

    def test_series_id_expands_to_related_books(self):
        results = find_subjects(
            self.client, '义妹生活 2', subject_id='328731', scope='books',
            expand_series_id=True,
        )
        by_id = {item.id: item for item in results}
        self.assertEqual(set(by_id), {318474, 328734, 497085})
        self.assertTrue(all(not item.is_series for item in results))
        self.assertEqual(by_id[328734].parent.id, 328731)
        self.assertEqual(by_id[328734].volume, 2)
        self.assertIsNone(by_id[497085].parent)

        native_result, = find_subjects(self.client, subject_id='328731')
        self.assertTrue(native_result.is_series)

    def test_unknown_volume_or_ambiguous_parent(self):
        first, = find_subjects(self.client, subject_id=318474)
        self.assertTrue(first.related_volume)
        self.assertIsNone(first.volume)
        self.links[328734].append(related(self.data[342552], '系列'))
        result, = find_subjects(self.client, subject_id=328734)
        self.assertIsNone(result.parent)

    def test_roman_volume_in_series_title(self):
        result, = find_subjects(self.client, subject_id=348566)
        self.assertEqual((result.parent.id, result.volume), (341376, 2))
        results = find_subjects(self.client, result.title, scope='books')
        self.assertEqual((results[0].id, results[0].volume), (348566, 2))
        results = find_subjects(self.client, subject_id=341376, expand_series_id=True)
        self.assertEqual({item.id: item.volume for item in results}, {338043: None, 348566: 2})

    def test_book_search_returns_only_book_previews_from_one_request(self):
        results = search_books(self.client, '义妹生活 2')
        self.assertEqual({item.id for item in results}, {328734, 408476})
        self.assertTrue(all(not item.related_volume and item.parent is None for item in results))
        self.client._request.assert_called_once_with(API_URL + '/search/subjects?limit=5', {
            'keyword': '义妹生活 2', 'filter': {'type': [1], 'nsfw': False},
        }, False)

    def test_book_search_removes_ebook_labels_before_the_first_request(self):
        volume = subject(552820, '私の怪談師はポンコツ可愛い (1) 怪談収集はデートに含まれますか?')
        self.client._request.side_effect = [json.dumps({'data': [volume]}).encode()]
        results = search_books(self.client, '【電子版限定特典付き】私の怪談師はポンコツ可愛い1 (HJ文庫)')
        self.assertEqual([item.id for item in results], [552820])
        self.client._request.assert_called_once_with(API_URL + '/search/subjects?limit=5', {
            'keyword': '私の怪談師はポンコツ可愛い1', 'filter': {'type': [1], 'nsfw': False},
        }, False)

    def test_book_search_preserves_title_brackets_and_volume(self):
        title = '【推しの子】 (2)'
        search_books(self.client, title)
        self.client._request.assert_called_once_with(API_URL + '/search/subjects?limit=5', {
            'keyword': title, 'filter': {'type': [1], 'nsfw': False},
        }, False)

    def test_book_search_falls_back_once_when_the_page_only_has_series(self):
        self.client._request.side_effect = [
            json.dumps({'data': [self.data[328731], self.data[342552]]}).encode(),
            json.dumps({'data': [self.data[328734]]}).encode(),
        ]
        results = search_books(self.client, '義妹生活 ／ 附录 第２卷')
        self.assertEqual([item.id for item in results], [328734])
        self.assertEqual(
            [(call.args[0], call.args[1]['keyword']) for call in self.client._request.call_args_list],
            [(API_URL + '/search/subjects?limit=5', '義妹生活 ／ 附录 第２卷'),
             (API_URL + '/search/subjects?limit=5', '義妹生活')],
        )

    def test_book_search_skips_repeating_the_same_keyword(self):
        self.client._request.side_effect = None
        self.client._request.return_value = b'{"data":[]}'
        self.assertEqual(search_books(self.client, 'Ｂｏｏｋ'), [])
        self.assertEqual(self.client._request.call_count, 1)

    def test_book_search_does_not_retry_a_rate_limited_search(self):
        self.client._request.side_effect = HTTPError(API_URL, 429, 'Too Many Requests', {}, None)
        self.assertIsNone(search_books(self.client, '義妹生活 2'))
        self.assertEqual(self.client._request.call_count, 1)
        self.client.log.warning.assert_called_once_with('Bangumi 请求失败（HTTP 429）。')

    def test_book_search_fetches_restricted_and_regular_books_in_the_same_page(self):
        self.client.token = 'example-token'
        self.client.include_nsfw = True
        results = search_books(self.client, '义妹生活 2')
        self.assertEqual({item.id for item in results}, {328734, 408476, 900000})
        self.client._request.assert_called_once_with(API_URL + '/search/subjects?limit=5', {
            'keyword': '义妹生活 2', 'filter': {'type': [1]},
        }, True)

    def test_partial_timeout_preserves_other_results(self):
        def request(url, payload, authenticated):
            if url.endswith('/328731/subjects') or url.endswith('/328734'):
                raise TimeoutError
            return self.request(url, payload, authenticated)

        self.client._request.side_effect = request
        self.assertIn(408476, {item.id for item in find_subjects(self.client, '义妹生活 2')})
        self.client.abort.set()
        self.assertEqual(find_subjects(self.client, '义妹生活'), [])

    def test_nsfw_applies_to_both_relationships_and_id(self):
        self.assertNotIn(900000, {item.id for item in find_subjects(self.client, '义妹生活')})
        self.assertEqual(find_subjects(self.client, subject_id=900000), [])
        self.client.token = 'example-token'
        self.client.include_nsfw = True
        results = find_subjects(self.client, '义妹生活')
        self.assertTrue({328731, 900000} <= {item.id for item in results})
        calls = [call.args[1]['filter']['nsfw'] for call in self.client._request.call_args_list if '/search' in call.args[0]]
        self.assertEqual(calls, [False, False, True])

    def test_invalid_token_retries_anonymous_without_leaking(self):
        def request(url, payload, authenticated):
            if authenticated:
                raise HTTPError(url, 401, 'example-token', {}, None)
            return self.request(url, payload, authenticated)

        self.client._request.side_effect = request
        self.client.token = 'example-token'
        self.client.include_nsfw = True
        results = find_subjects(self.client, '义妹生活')
        self.assertIn(328731, {item.id for item in results})
        self.assertNotIn(900000, {item.id for item in results})
        self.assertNotIn('example-token', str(self.client.log.warning.call_args_list))


class VolumeTest(unittest.TestCase):
    def test_fallback_book_query_chooses_the_longest_meaningful_fragment(self):
        for title, expected in (
            ('短篇—故事长篇 第２卷', '故事长篇'), ('AB·CD', 'AB'),
            ('12345 / 短篇', '短篇'), ('1―１９８４', '1984'), ('＿/?', ''),
        ):
            with self.subTest(title=title):
                self.assertEqual(fallback_book_query(title), expected)

    def test_roman_volume_requires_a_matching_series_title(self):
        parent = Subject(subject(1, 'Book Subtitle', series=True, infobox=[
            {'key': '别名', 'value': 'Series Alias'},
        ]))
        for title, expected in (
            ('Book Ⅻ Subtitle', 12), ('Book Subtitle IV', 4), ('Series Alias VI', 6),
            ('Book Subtitle IIV', None), ('Book Subtitle Mix', None), ('Book II Subtitle Extra', None),
            ('Book Subtitle 第0卷', 0), ('Book Subtitle (4.5)', 4.5),
        ):
            with self.subTest(title=title):
                entry = Subject(subject(2, title), parent=parent, related_volume=True)
                self.assertEqual(entry.volume, expected)

        unconfirmed = Subject(subject(2, 'Book Subtitle II'), related_volume=True)
        self.assertIsNone(unconfirmed.volume)

    def test_conflicting_roman_volume_aliases_are_ambiguous(self):
        parent = Subject(subject(1, 'Book Subtitle', series=True))
        entry = Subject(subject(2, 'Book II Subtitle', infobox=[
            {'key': '别名', 'value': 'Book III Subtitle'},
        ]), parent=parent, related_volume=True)
        self.assertIsNone(entry.volume)


class LanguageTest(unittest.TestCase):
    def test_title_classification(self):
        for text, language in (('凡人修仙传', 'zh'), ('龍が如く', 'ja'), ('나 혼자만 레벨업', 'ko'),
                               ('The Sound of Waves', 'en'), ('１９８４', None), ('あ 한', None), ('!!!', None)):
            with self.subTest(text=text):
                self.assertEqual(book_language(text), language)

    def test_explicit_alias_and_summary(self):
        entry = Subject(subject(1, '羅生門', '罗生门', summary='ある日のことである。', infobox=[
            {'key': '别名', 'value': [{'k': '日文名', 'v': '羅生門'}, {'k': '英文名', 'v': 'Rashomon'}]},
            {'key': '中文简介', 'value': '中文內容'},
        ]))
        self.assertEqual(book_language('羅生門', entry), 'ja')
        self.assertEqual(entry.matched_title('en'), 'Rashomon')
        self.assertEqual(entry.localized_summary('zh'), '中文內容')
        self.assertEqual(entry.localized_summary('ja'), 'ある日のことである。')
        self.assertIsNone(entry.localized_summary('ko'))

    def test_file_language_conflict_resolution(self):
        self.assertEqual(choose_file_languages([['jpn'], ['eng']], ['eng']), ['eng'])
        self.assertEqual(choose_file_languages([['jpn'], ['eng']], ['kor']), ['jpn'])
        self.assertEqual(choose_file_languages([[]], ['kor']), ['kor'])
        self.assertEqual(choose_file_languages([['jpn']], ['eng']), ['jpn'])

    def test_duplicates_and_explicit_volume_suffixes(self):
        items = [Subject(subject(1, 'Ｍｅｔａ')), Subject(subject(2, 'Meta')), Subject(subject(3, 'Meta (2)'))]
        self.assertEqual([duplicate for _, _, duplicate in display_rows(items, lambda item: item.title)], [True, True, False])
        self.assertEqual(volume_number('タイトル（２）'), 2)
        self.assertEqual(volume_number('Book 第0卷'), 0)
        self.assertIsNone(volume_number('1984', query=True))


@contextmanager
def socks_proxy(credentials=None):
    traffic = []

    class Proxy(StreamRequestHandler):
        timeout = 3

        def handle(self):
            traffic.append(self.rfile.read(3))
            if credentials:
                self.wfile.write(b'\x05\x02')
                version, username_size = self.rfile.read(2)
                username = self.rfile.read(username_size)
                password_size = self.rfile.read(1)[0]
                password = self.rfile.read(password_size)
                traffic.append((version, username, password))
                if (username, password) != credentials:
                    self.wfile.write(b'\x01\x01')
                    return
                self.wfile.write(b'\x01\x00')
            else:
                self.wfile.write(b'\x05\x00')

            version, command, reserved, address_type = self.rfile.read(4)
            address_size = {1: 4, 4: 16}.get(address_type)
            if address_size is None:
                address_size = self.rfile.read(1)[0]
            address = self.rfile.read(address_size)
            port = int.from_bytes(self.rfile.read(2), 'big')
            traffic.append((version, command, reserved, address_type, address, port))
            self.wfile.write(b'\x05\x00\x00\x03\x05proxy\x00\x00')
            traffic.append(self.rfile.readline())
            while self.rfile.readline() not in (b'\r\n', b''):
                pass
            self.wfile.write(b'HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nproxy')

    with ThreadingTCPServer(('127.0.0.1', 0), Proxy) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        try:
            yield server.server_address[1], traffic
        finally:
            server.shutdown()
            thread.join()


class TransportTest(unittest.TestCase):
    def test_proxy_overrides_bypass_and_preserves_environment(self):
        paths = []

        class Proxy(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'proxy')

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Proxy) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                address = f'http://127.0.0.1:{server.server_port}'
                with patch.dict(os.environ, {'NO_PROXY': '*'}):
                    original = dict(os.environ)
                    client = BangumiClient(Mock(), Event(), 3, proxy=address)
                    self.assertEqual(client._request('http://example.invalid/book'), b'proxy')
                    inherited = BangumiClient(Mock(), Event(), 3)
                    self.assertEqual(inherited._request(address + '/direct'), b'proxy')
                    self.assertEqual(dict(os.environ), original)
                with patch.dict(os.environ, {'http_proxy': address, 'NO_PROXY': ''}):
                    inherited = BangumiClient(Mock(), Event(), 3)
                    self.assertEqual(inherited._request('http://example.invalid/system'), b'proxy')
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(paths, ['http://example.invalid/book', '/direct', 'http://example.invalid/system'])

    def test_proxy_address_validation(self):
        self.assertEqual(parse_proxy('http://[::1]').authority, '[::1]:80')
        proxy = parse_proxy('socks5h://demo:has%40sign@[::1]')
        self.assertEqual((proxy.host, proxy.port, proxy.credentials), ('::1', 1080, (b'demo', b'has@sign')))
        self.assertNotIn('has@sign', repr(proxy))
        for invalid in ('socks4://localhost:1080', 'socks5://username@localhost', 'socks5://:secret@localhost',
                        'socks5://username:@localhost', 'socks5://localhost:0', 'http://localhost:65536',
                        'http://username:secret@localhost', 'http://local\nhost', 'socks5://localhost/path'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError) as error:
                parse_proxy(invalid)
            self.assertNotIn('secret', str(error.exception))

    def test_socks5_resolves_locally_and_overrides_bypass(self):
        getaddrinfo = socket.getaddrinfo

        def resolve(host, port, *args, **kwargs):
            if host == 'example.invalid':
                return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('192.0.2.17', port))]
            return getaddrinfo(host, port, *args, **kwargs)

        with socks_proxy() as (port, traffic), patch.dict(os.environ, {'NO_PROXY': '*'}), \
                patch('bangumi.socket.getaddrinfo', side_effect=resolve):
            client = BangumiClient(Mock(), Event(), 3, proxy=f'socks5://127.0.0.1:{port}')
            self.assertEqual(client._request('http://example.invalid:8080/book'), b'proxy')
        self.assertEqual(traffic, [
            b'\x05\x01\x00',
            (5, 1, 0, 1, b'\xc0\x00\x02\x11', 8080),
            b'GET /book HTTP/1.1\r\n',
        ])

    def test_socks5h_uses_system_proxy_with_authentication(self):
        with socks_proxy((b'demo', b'p@ss')) as (port, traffic):
            address = f'socks5h://demo:p%40ss@127.0.0.1:{port}'
            with patch.dict(os.environ, {'all_proxy': address}, clear=True):
                client = BangumiClient(Mock(), Event(), 3, proxy='  ')
                self.assertEqual(client._request('http://example.invalid/book'), b'proxy')
            with patch.dict(os.environ, {'all_proxy': address, 'no_proxy': '*'}, clear=True):
                with self.assertRaises(URLError), patch('bangumi.socket.getaddrinfo', side_effect=OSError):
                    client._request('http://example.invalid/book')
        self.assertEqual(traffic, [
            b'\x05\x01\x02',
            (1, b'demo', b'p@ss'),
            (5, 1, 0, 3, b'example.invalid', 80),
            b'GET /book HTTP/1.1\r\n',
        ])

    def test_socks5_auth_failure_is_reported_without_credentials(self):
        log = Mock()
        with socks_proxy((b'demo', b'expected')) as (port, traffic):
            client = BangumiClient(log, Event(), 3, proxy=f'socks5h://demo:wrong-secret@127.0.0.1:{port}')
            self.assertIsNone(client.json('/subjects/1'))
        self.assertEqual(traffic, [b'\x05\x01\x02', (1, b'demo', b'wrong-secret')])
        log.warning.assert_called_once_with('Bangumi 请求失败（SOCKS5 代理用户名或密码验证失败）。')

    def test_api_header_is_not_redirected_or_sent_to_cdn(self):
        client = BangumiClient(Mock(), Event(), 3, token='example-token')
        client.user_agent = 'test-user-agent'
        with patch('bangumi.build_opener') as build:
            opener = build.return_value
            opener.open.return_value.__enter__.return_value.read.return_value = b'image'
            client._request(API_URL + '/subjects/1', authenticated=True)
            api = opener.open.call_args.args[0]
            self.assertEqual(api.get_header('User-agent'), 'test-user-agent')
            self.assertEqual(api.unredirected_hdrs['Authorization'], 'Bearer example-token')
            self.assertNotIn('Authorization', api.headers)
            client.cover('https://lain.bgm.tv/test.jpg')
            cover = opener.open.call_args.args[0]
            self.assertIsNone(cover.get_header('Authorization'))


if __name__ == '__main__':
    unittest.main()
