import difflib
import json
import re
import socket
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from ipaddress import ip_address
from ssl import SSLCertVerificationError, SSLError
from threading import Lock
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import unquote_to_bytes, urlsplit
from urllib.request import AbstractHTTPHandler, ProxyHandler, Request, build_opener, getproxies, proxy_bypass


API_URL = 'https://api.bgm.tv/v0'
SCOPES = {'all': '全部条目', 'series': '仅系列', 'books': '仅非系列书籍'}
LANGUAGE_LABELS = {
    '中文': 'zh', '简体中文': 'zh', '繁体中文': 'zh', '简中': 'zh', '繁中': 'zh', 'Chinese': 'zh',
    '日文': 'ja', '日语': 'ja', '日本語': 'ja', 'Japanese': 'ja', '英文': 'en', '英语': 'en',
    'English': 'en', '韩文': 'ko', '韓文': 'ko', '韩语': 'ko', '한국어': 'ko', 'Korean': 'ko',
}
TITLE_LABELS = {f'{label}{suffix}': language for label, language in LANGUAGE_LABELS.items()
                for suffix in ('名', '原名', '译名', '标题', '')}
VOLUME_NUMBER = r'[0-9]+(?:\.[0-9]+)?'
VOLUME_PATTERNS = (
    rf'第\s*({VOLUME_NUMBER})\s*[卷巻册冊]',
    rf'\b(?:vol(?:ume)?\.?\s+|vol\.\s*|book\s+)({VOLUME_NUMBER})(?![\d.])',
    rf'[\[(]\s*({VOLUME_NUMBER})\s*[\])]',
)
ROMAN_VOLUME_TOKEN = re.compile(r'(?<=\s)[IVXLCDM]+(?=\s|$)')
ROMAN_NUMERAL = re.compile(r'M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})')
ROMAN_VALUES = {'I': 1, 'V': 5, 'X': 10, 'L': 50, 'C': 100, 'D': 500, 'M': 1000}
EBOOK_EDITION_PREFIX = re.compile(r'^(?:【\s*電子(?:書籍)?版?限定(?:特典(?:付き?|つき)?)?\s*】\s*)+')
JAPANESE_IMPRINT_SUFFIX = re.compile(r'\s*(?:\([^()（）]*文庫\s*\)|（[^()（）]*文庫\s*）)$')


def clean(value):
    if not isinstance(value, str):
        return ''
    return re.sub(r'[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]', '', value).strip()


def normalize(value):
    return unicodedata.normalize('NFKC', clean(value)).casefold()


def title_key(value):
    return ''.join(c for c in normalize(value) if c.isalnum())


def same_title(value):
    return ' '.join(normalize(value).split())


def script_language(text, han=None):
    scripts = set()
    for char in normalize(text):
        if not char.isalpha():
            continue
        name = unicodedata.name(char, '')
        if name.startswith(('HIRAGANA', 'KATAKANA')):
            scripts.add('ja')
        elif name.startswith('HANGUL'):
            scripts.add('ko')
        elif name.startswith('CJK') or char in '々〆':
            scripts.add('han')
        elif name.startswith('LATIN'):
            scripts.add('en')
        else:
            scripts.add('other')
    if 'other' in scripts or {'ja', 'ko'} <= scripts:
        return None
    for language in ('ja', 'ko'):
        if language in scripts:
            return language
    if scripts == {'han'}:
        return han
    return 'en' if scripts == {'en'} else None


def book_language(title, candidate=None):
    language = script_language(title, han='zh')
    if language == 'zh' and candidate and title_key(title):
        key = title_key(title)
        matches = {lang for lang, names in candidate.names.items() if any(title_key(n) == key for n in names)}
        if len(matches) == 1:
            return next(iter(matches))
    return language


def infobox_values(data, *keys):
    for key in keys:
        for entry in data.get('infobox') or ():
            if not isinstance(entry, dict) or entry.get('key') != key:
                continue
            value = entry.get('value')
            values = value if isinstance(value, list) else [value]
            for item in values:
                text = clean(item.get('v') if isinstance(item, dict) else item)
                if text:
                    yield text


def volume_number(title, parent_names=(), query=False):
    title = normalize(title)
    for pattern in VOLUME_PATTERNS:
        match = re.search(pattern, title)
        if match:
            return float(match[1])
    for name in parent_names:
        prefix = normalize(name)
        if prefix and title.startswith(prefix):
            match = re.match(rf'\s+({VOLUME_NUMBER})(?=\s|$)', title[len(prefix):])
            if match:
                return float(match[1])
    if query:
        match = re.search(rf'\D\s+({VOLUME_NUMBER})$', title)
        if match:
            return float(match[1])
    return None


def roman_volume_numbers(title, parent_titles):
    title = unicodedata.normalize('NFKC', clean(title))
    if same_title(title) in parent_titles:
        return
    for match in ROMAN_VOLUME_TOKEN.finditer(title):
        numeral = match[0]
        if not ROMAN_NUMERAL.fullmatch(numeral):
            continue
        remaining = title[:match.start()] + title[match.end():]
        if same_title(remaining) not in parent_titles:
            continue
        number = previous = 0
        for digit in reversed(numeral):
            value = ROMAN_VALUES[digit]
            number += -value if value < previous else value
            previous = value
        yield float(number)


def series_query(title):
    title = unicodedata.normalize('NFKC', title)
    patterns = (*VOLUME_PATTERNS, rf'\s+({VOLUME_NUMBER})$')
    for pattern in patterns:
        match = re.search(pattern, title, flags=re.IGNORECASE)
        if match:
            stem = title[:match.start()].strip()
            if any(char.isalpha() for char in stem):
                return stem
    return title


def fallback_book_query(title):
    parts = filter(None, re.split(r'[\W_]+', series_query(title)))
    return max(parts, key=lambda part: (any(char.isalpha() for char in part), len(part)), default='')


@dataclass
class Subject:
    data: dict
    parent: 'Subject | None' = None
    related_volume: bool = False
    names: dict = field(init=False)

    def __post_init__(self):
        names = defaultdict(list)
        chinese = clean(self.data.get('name_cn'))
        if chinese:
            names['zh'].append(chinese)
        explicit_language = self.declared_language
        original = clean(self.data.get('name'))
        language = explicit_language or script_language(original)
        if original and language:
            names[language].append(original)
        for entry in self.data.get('infobox') or ():
            if not isinstance(entry, dict):
                continue
            key, value = entry.get('key'), entry.get('value')
            if key in TITLE_LABELS and clean(value):
                names[TITLE_LABELS[key]].append(clean(value))
            if key in ('别名', '別名', '译名') and isinstance(value, list):
                for alias in value:
                    if isinstance(alias, dict) and clean(alias.get('v')):
                        language = TITLE_LABELS.get(clean(alias.get('k')))
                        if language:
                            names[language].append(clean(alias['v']))
        self.names = dict(names)

    @property
    def declared_language(self):
        value = next(infobox_values(self.data, '原文语言', '语言', '語言'), '')
        code = normalize(value).replace('_', '-').split('-')[0]
        return LANGUAGE_LABELS.get(value) or (code if code in ('zh', 'ja', 'en', 'ko') else None)

    @property
    def id(self):
        return self.data['id']

    @property
    def is_series(self):
        return bool(self.data.get('series'))

    @property
    def platform(self):
        return clean(self.data.get('platform')) or '书籍'

    @property
    def title(self):
        return clean(self.data.get('name_cn')) or clean(self.data.get('name'))

    @property
    def all_names(self):
        return tuple(dict.fromkeys(filter(None, (self.title, clean(self.data.get('name')),
                                      *(name for names in self.names.values() for name in names),
                                      *infobox_values(self.data, '别名', '別名', '译名')))))

    @property
    def authors(self):
        return list(dict.fromkeys(infobox_values(self.data, '作者', '原作', '作画', '插图', '插画')))

    @property
    def volume(self):
        if not self.related_volume:
            return None
        parents = self.parent.all_names if self.parent else ()
        titles = self.all_names
        for title in titles:
            number = volume_number(title, parents)
            if number is not None:
                return number
        if not parents:
            return None
        parent_titles = {same_title(name) for name in parents}
        numbers = {number for title in titles for number in roman_volume_numbers(title, parent_titles)}
        return numbers.pop() if len(numbers) == 1 else None

    @property
    def kind_label(self):
        if self.is_series:
            return '系列'
        if self.related_volume:
            return '单行本' if self.volume is None else f'第 {self.volume:g} 卷'
        return '独立书籍'

    @property
    def cover(self):
        cover = clean((self.data.get('images') or {}).get('large'))
        return cover if cover.startswith('https://') and 'no_icon_subject' not in cover else None

    def matched_title(self, language):
        return next(iter(self.names.get(language, ())), None)

    def localized_summary(self, language):
        labels = [label for label, code in LANGUAGE_LABELS.items() if code == language]
        localized = next(infobox_values(self.data, *(f'{label}简介' for label in labels)), None)
        summary = clean(self.data.get('summary'))
        summary_language = script_language(summary, han=self.declared_language)
        return localized or (summary if language and summary_language == language else None)


def display_rows(subjects, title_for):
    titles = [title_for(subject) for subject in subjects]
    counts = defaultdict(int)
    for title in titles:
        counts[same_title(title)] += 1
    return [(subject, title, counts[same_title(title)] > 1) for subject, title in zip(subjects, titles)]


def choose_file_languages(formats, library):
    known = [languages for languages in formats if languages]
    if len({languages[0] for languages in known}) > 1 and library:
        for languages in known:
            if languages[0] == library[0]:
                return languages
    return next(iter(known), library)


SOCKS_SCHEMES = ('socks5', 'socks5h')
SOCKS_URL_PREFIXES = tuple(f'{scheme}://' for scheme in SOCKS_SCHEMES)


@dataclass(frozen=True)
class ProxyAddress:
    scheme: str
    host: str
    port: int
    credentials: tuple[bytes, bytes] | None = field(default=None, repr=False)

    @property
    def authority(self):
        host = f'[{self.host}]' if ':' in self.host else self.host
        return f'{host}:{self.port}'


def parse_proxy(value):
    try:
        if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError
        parsed = urlsplit(value)
        port = parsed.port
        if (parsed.scheme not in ('http', *SOCKS_SCHEMES) or not parsed.hostname
                or parsed.path not in ('', '/') or parsed.query or parsed.fragment
                or port == 0):
            raise ValueError
        credentials = None
        if parsed.username is not None:
            if parsed.scheme == 'http' or parsed.password is None:
                raise ValueError
            credentials = (unquote_to_bytes(parsed.username), unquote_to_bytes(parsed.password))
            if any(not 1 <= len(part) <= 255 for part in credentials):
                raise ValueError
    except ValueError:
        raise ValueError('代理地址无效。请使用 http://、socks5:// 或 socks5h://，SOCKS5 认证需填写用户名和密码。') from None
    return ProxyAddress(parsed.scheme, parsed.hostname, port or (80 if parsed.scheme == 'http' else 1080), credentials)


class ProxyError(OSError):
    pass


def read_proxy_bytes(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ProxyError('SOCKS5 代理提前关闭连接')
        data.extend(chunk)
    return bytes(data)


def socks_target(host, port, remote_dns):
    try:
        address = ip_address(host)
    except ValueError:
        if remote_dns:
            hostname = host.encode('idna')
            if not 1 <= len(hostname) <= 255:
                raise ProxyError('SOCKS5 目标域名无效')
            return bytes((3, len(hostname))) + hostname
        resolved = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        address = ip_address(resolved[0][4][0])
    return (b'\x01' if address.version == 4 else b'\x04') + address.packed


def connect_socks(proxy, address, timeout, source_address):
    host, port = address
    target = socks_target(host, port, proxy.scheme == 'socks5h')
    sock = socket.create_connection((proxy.host, proxy.port), timeout, source_address)
    try:
        method = b'\x02' if proxy.credentials else b'\x00'
        sock.sendall(b'\x05\x01' + method)
        if read_proxy_bytes(sock, 2) != b'\x05' + method:
            raise ProxyError('SOCKS5 代理不接受当前认证方式')
        if proxy.credentials:
            username, password = proxy.credentials
            sock.sendall(b'\x01' + bytes((len(username),)) + username + bytes((len(password),)) + password)
            if read_proxy_bytes(sock, 2) != b'\x01\x00':
                raise ProxyError('SOCKS5 代理用户名或密码验证失败')

        sock.sendall(b'\x05\x01\x00' + target + port.to_bytes(2, 'big'))
        version, status, reserved, address_type = read_proxy_bytes(sock, 4)
        if version != 5 or reserved != 0 or address_type not in (1, 3, 4):
            raise ProxyError('SOCKS5 代理响应格式无效')
        if status:
            raise ProxyError(f'SOCKS5 代理连接目标失败，状态码 {status}')
        address_size = {1: 4, 4: 16}.get(address_type)
        if address_size is None:
            address_size = read_proxy_bytes(sock, 1)[0]
        read_proxy_bytes(sock, address_size + 2)
    except BaseException:
        sock.close()
        raise
    return sock


def socks_http_connection(connection_type, proxy, host, **kwargs):
    connection = connection_type(host, **kwargs)
    # Replace only the TCP connection. HTTPSConnection still performs TLS with the target.
    connection._create_connection = partial(connect_socks, proxy)
    return connection


class BangumiProxy(ProxyHandler):
    def __init__(self, explicit):
        self.explicit = explicit
        if explicit:
            proxies = dict.fromkeys(('http', 'https'), explicit.scheme)
        else:
            proxies = getproxies()
            fallback = proxies.get('all', '')
            if fallback.lower().startswith(SOCKS_URL_PREFIXES):
                proxies = {'http': fallback, 'https': fallback, **proxies}
        super().__init__(proxies)

    def proxy_open(self, request, value, scheme):
        if self.explicit:
            proxy = self.explicit
            if proxy.scheme == 'http':
                # An explicit plugin setting takes priority over the system bypass list.
                request.set_proxy(proxy.authority, 'http')
                return None
        elif scheme in ('http', 'https') and value.lower().startswith(SOCKS_URL_PREFIXES):
            if proxy_bypass(request.host):
                return None
            try:
                proxy = parse_proxy(value)
            except ValueError as error:
                raise URLError(ProxyError(str(error))) from None
        else:
            return super().proxy_open(request, value, scheme)

        connection_type = HTTPSConnection if scheme == 'https' else HTTPConnection
        return AbstractHTTPHandler().do_open(partial(socks_http_connection, connection_type, proxy), request)


def network_error(error):
    reason = error.reason if isinstance(error, URLError) else error
    if isinstance(reason, ProxyError):
        return str(reason)
    if isinstance(reason, TimeoutError):
        return '连接超时'
    if isinstance(reason, SSLCertVerificationError):
        return 'TLS 证书校验失败'
    if isinstance(reason, SSLError):
        return 'TLS 连接失败'
    if isinstance(reason, ValueError):
        return '响应格式无效'
    return '网络连接失败'


class BangumiClient:
    user_agent = 'calibre-bangumi'

    def __init__(self, log, abort, timeout, token='', include_nsfw=False, proxy=''):
        self.log, self.abort = log, abort
        self.timeout = max(0.1, float(timeout))
        self.deadline = monotonic() + 2 * self.timeout
        self.token = token.strip()
        self.include_nsfw = include_nsfw
        self.auth_failed = False
        self.auth_lock = Lock()
        self.proxy = parse_proxy(proxy.strip()) if proxy.strip() else None
        if self.include_nsfw and not self.token:
            self.log.warning('包含 NSFW 条目需要配置 Bangumi Access Token。')

    @property
    def allows_nsfw(self):
        return self.include_nsfw and bool(self.token) and not self.auth_failed

    def _request(self, url, payload=None, authenticated=False):
        headers = {'User-Agent': self.user_agent}
        if url.startswith(API_URL + '/'):
            headers['Accept'] = 'application/json'
            if payload is not None:
                headers['Content-Type'] = 'application/json'
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8') if payload is not None else None
        request = Request(url, data=body, headers=headers)
        if authenticated and url.startswith(API_URL + '/'):
            request.add_unredirected_header('Authorization', 'Bearer ' + self.token)
        opener = build_opener(BangumiProxy(self.proxy))
        with opener.open(request, timeout=min(self.timeout, max(0.1, self.deadline - monotonic()))) as response:
            return response.read()

    def json(self, path, payload=None, restricted=False):
        if self.abort.is_set() or (restricted and not self.allows_nsfw):
            return None
        authenticated = bool(self.token) and not self.auth_failed
        attempts = (True, False) if authenticated and not restricted else (authenticated,)
        for attempt in attempts:
            if self.abort.is_set() or monotonic() >= self.deadline:
                break
            try:
                return json.loads(self._request(API_URL + path, payload, attempt))
            except HTTPError as error:
                error.close()
                if attempt and error.code in (401, 403):
                    with self.auth_lock:
                        if not self.auth_failed:
                            self.log.warning(f'Bangumi Access Token 授权失败（HTTP {error.code}）。普通条目将以匿名方式查询。')
                        self.auth_failed = True
                    continue
                self.log.warning(f'Bangumi 请求失败（HTTP {error.code}）。')
            except (URLError, OSError, ValueError, HTTPException) as error:
                self.log.warning(f'Bangumi 请求失败（{network_error(error)}）。')
            break
        return None

    def cover(self, url):
        if self.abort.is_set() or not url or not url.startswith('https://'):
            return None
        try:
            data = self._request(url)
            return None if self.abort.is_set() else data
        except HTTPError as error:
            error.close()
            self.log.warning(f'Bangumi 封面下载失败（HTTP {error.code}）。')
        except (URLError, OSError, ValueError, HTTPException) as error:
            self.log.warning(f'Bangumi 封面下载失败（{network_error(error)}）。')
        return None

    def detail(self, subject_id):
        data = self.json(f'/subjects/{subject_id}')
        if (isinstance(data, dict) and data.get('type') == 1 and data.get('id') == subject_id
                and (self.allows_nsfw or not data.get('nsfw'))):
            subject = Subject(data)
            if subject.title:
                return subject
        return None

    def relations(self, subject_id):
        data = self.json(f'/subjects/{subject_id}/subjects')
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict) and item.get('type') == 1
                    and type(item.get('id')) is int and item['id'] != subject_id]
        return None

    def resolve_series(self, subject):
        parents = {item['id'] for item in self.relations(subject.id) or () if item.get('relation') == '系列'}
        subject.related_volume = bool(parents)
        if len(parents) == 1:
            parent = self.detail(next(iter(parents)))
            if parent and parent.is_series:
                subject.parent = parent

    def search_page(self, title, limit, nsfw=False):
        filters = {'type': [1]}
        if nsfw is not None:
            filters['nsfw'] = nsfw
        response = self.json(f'/search/subjects?limit={limit}', {
            'keyword': title, 'filter': filters,
        }, restricted=nsfw is True)
        if response is None:
            return None
        results = response.get('data') if isinstance(response, dict) else None
        if not isinstance(results, list):
            self.log.warning('Bangumi 返回的搜索结果格式无效。')
            return None
        items = {}
        for item in results:
            if (isinstance(item, dict) and type(item.get('id')) is int and item['id'] > 0
                    and item.get('type') == 1 and (self.allows_nsfw or not item.get('nsfw'))):
                items.setdefault(item['id'], Subject(item))
        return items

    def seeds(self, title, limit):
        items = {}
        for restricted in (False, True) if self.allows_nsfw else (False,):
            for item_id, subject in (self.search_page(title, limit, nsfw=restricted) or {}).items():
                items.setdefault(item_id, subject)
        return items

    def batch(self, function, ids):
        ids = list(dict.fromkeys(ids))
        if not ids or self.abort.is_set():
            return {}
        with ThreadPoolExecutor(max_workers=min(5, len(ids))) as pool:
            return dict(zip(ids, pool.map(function, ids)))


def rank_subject(subject, title, authors, isbn, preferred_language):
    key = title_key(title)
    number = volume_number(title, query=True)
    candidates = {title_key(name) for name in subject.all_names}
    volume = subject.volume
    if subject.parent:
        parent_names = subject.parent.all_names
        if volume is not None:
            candidates.update(title_key(f'{name} {volume:g}') for name in parent_names)
        else:
            parent_keys = {title_key(name) for name in parent_names}
            if candidates & parent_keys:
                candidates.update(parent_keys)
    author_keys = {title_key(value) for value in subject.authors}
    candidate_isbns = {title_key(value) for value in infobox_values(subject.data, 'ISBN', 'ISBN-13', 'ISBN-10')}
    return (
        bool(isbn and title_key(isbn) in candidate_isbns),
        key in candidates,
        number is not None and volume == number,
        max((difflib.SequenceMatcher(None, key, candidate).ratio() for candidate in candidates), default=0),
        len({title_key(author) for author in authors} & author_keys),
        number is None and subject.is_series,
        bool(subject.matched_title(preferred_language)),
    )


def search_books(client, title, authors=(), isbn=None, search_limit=5, result_limit=10, preferred_language=None):
    """Return book candidates from search pages, or None if the search failed."""
    title = clean(title)
    if not title:
        return []
    without_edition = EBOOK_EDITION_PREFIX.sub('', title)
    title = JAPANESE_IMPRINT_SUFFIX.sub('', without_edition).strip() or title
    limit = max(1, min(int(search_limit), 50))

    def search(query):
        items = client.search_page(query, limit, nsfw=None if client.allows_nsfw else False)
        if items is None:
            return None
        return [item for item in items.values() if not item.is_series and item.title]

    candidates = search(title)
    if candidates == []:
        fallback = fallback_book_query(title)
        if fallback and same_title(fallback) != same_title(title):
            candidates = search(fallback)
    if candidates is None:
        return None
    result_limit = max(1, min(int(result_limit), 50))
    candidates.sort(key=lambda item: rank_subject(item, title, authors, isbn, preferred_language), reverse=True)
    return candidates[:result_limit]


def find_subjects(client, title='', authors=(), subject_id=None, isbn=None, scope='all',
                  search_limit=5, result_limit=10, preferred_language=None,
                  expand_series_id=False):
    title = clean(title)
    if subject_id is not None:
        id_text = str(subject_id).strip()
        if not re.fullmatch(r'[0-9]{1,18}', id_text) or int(id_text) == 0:
            client.log.warning('Bangumi ID 必须为正整数。')
            return []
        id_number = int(id_text)
        subject = client.detail(id_number)
        if subject is None:
            return []
        if subject.is_series and expand_series_id:
            links = client.relations(id_number)
            if links is None or client.abort.is_set():
                return []
            related_ids = list(dict.fromkeys(item['id'] for item in links))
            details = client.batch(client.detail, related_ids)
            candidates = [details[item_id] for item_id in related_ids
                          if details.get(item_id) and not details[item_id].is_series]
            reverse = client.batch(client.relations, (item.id for item in candidates))
            for item in candidates:
                related = reverse.get(item.id)
                parent_ids = {link['id'] for link in related or () if link.get('relation') == '系列'}
                item.related_volume = bool(parent_ids)
                if related is not None and parent_ids == {id_number}:
                    item.parent = subject

            result_limit = max(1, min(int(result_limit), 50))
            candidates.sort(
                key=lambda item: rank_subject(item, title, authors, isbn, preferred_language),
                reverse=True,
            )
            visible = (item for item in candidates if client.allows_nsfw or not item.data.get('nsfw'))
            return list(visible)[:result_limit] if not client.abort.is_set() else []
        if not subject.is_series:
            client.resolve_series(subject)
        return [subject]

    if not title or client.abort.is_set():
        return []
    limit = max(1, min(int(search_limit), 50))
    searches = client.batch(lambda query: client.seeds(query, limit), (title, series_query(title)))
    seeds = {}
    for results in searches.values():
        for id_number, subject in results.items():
            seeds.setdefault(id_number, subject)
    relations = client.batch(client.relations, seeds)
    subjects = dict(seeds)
    parents = defaultdict(set)
    for id_number, items in relations.items():
        for item in items or ():
            related_id = item['id']
            label = item.get('relation')
            if label == '单行本':
                parents[related_id].add(id_number)
                subjects.setdefault(related_id, Subject(item))
            elif label == '系列':
                parents[id_number].add(related_id)
                subjects.setdefault(related_id, Subject(dict(item, series=True)))
    for id_number, subject in subjects.items():
        subject.related_volume = bool(parents[id_number])
        if len(parents[id_number]) == 1:
            subject.parent = subjects.get(next(iter(parents[id_number])))

    def in_scope(subject):
        return scope == 'all' or (scope == 'series') == subject.is_series

    def rank(subject):
        return rank_subject(subject, title, authors, isbn, preferred_language)

    result_limit = max(1, min(int(result_limit), 50))
    previews = sorted((item for item in subjects.values() if in_scope(item)), key=rank, reverse=True)
    details = client.batch(client.detail, (item.id for item in previews[:2 * result_limit]))
    candidates = [details[item.id] for item in previews if details.get(item.id) and in_scope(details[item.id])]
    reverse = client.batch(client.relations, (item.id for item in candidates if not item.is_series and item.id not in relations))
    parent_ids = {}
    for item in candidates:
        if item.is_series:
            continue
        links = relations.get(item.id) if item.id in relations else reverse.get(item.id)
        ids = parents[item.id] | {link['id'] for link in links or () if link.get('relation') == '系列'}
        item.related_volume = bool(ids)
        if links is not None and len(ids) == 1:
            parent_ids[item.id] = next(iter(ids))
    details.update(client.batch(client.detail, (id_number for id_number in parent_ids.values() if id_number not in details)))
    for item in candidates:
        parent = details.get(parent_ids.get(item.id))
        if parent and parent.is_series:
            item.parent = parent
    visible = (item for item in candidates if client.allows_nsfw or not item.data.get('nsfw'))
    return sorted(visible, key=rank, reverse=True)[:result_limit] if not client.abort.is_set() else []
