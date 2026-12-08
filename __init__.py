import re
from urllib.parse import urlsplit

from calibre.customize import InterfaceActionBase
from calibre.ebooks.metadata import check_isbn
from calibre.ebooks.metadata.book.base import Metadata
from calibre.ebooks.metadata.sources.base import Option, Source
from calibre.utils.date import parse_date
from calibre.utils.localization import canonicalize_lang, lang_as_iso639_1

from .bangumi import (
    SCOPES, BangumiClient, book_language, clean, find_subjects, infobox_values,
)


PLUGIN_VERSION = (1, 0)
BANGUMI_BASE_URL = 'https://bangumi.tv'


def normalize_languages(values):
    return list(dict.fromkeys(
        code for code in map(canonicalize_lang, values) if code and code not in ('und', 'mul', 'zxx')
    ))


def metadata_language(subject, title, languages=()):
    if languages:
        return lang_as_iso639_1(languages[0]) or languages[0]
    return book_language(title, subject)


class BangumiMetadata(Source, InterfaceActionBase):
    name = 'Bangumi'
    description = 'Fetch book metadata from Bangumi (https://bangumi.tv/)'
    supported_platforms = ['windows', 'osx', 'linux']
    author = 'Hancl'
    version = PLUGIN_VERSION
    minimum_calibre_version = (6, 0, 0)
    actual_plugin = 'calibre_plugins.bangumi_metadata.gui:BangumiAction'

    capabilities = frozenset({'identify', 'cover'})
    cached_cover_url_is_reliable = True
    touched_fields = frozenset({
        'title', 'authors', 'tags', 'pubdate', 'publisher', 'comments', 'rating',
        'series', 'languages', 'identifier:isbn', 'identifier:bgm',
    })

    options = [
        Option('search_limit', 'number', 5, '初始搜索结果数量', '每次 Bangumi 搜索最多取多少个初始条目。'),
        Option('filter_number', 'number', 10, '最多显示的结果数', '包含从系列关系找到的候选。'),
        Option('tag_user_count', 'number', 5, '有效标签的最小打标签人数', '低于此人数的标签会被过滤。'),
        Option('tag_count', 'number', 10, '最大标签数量', '在条目元数据中保留的标签数量。'),
        Option('search_scope', 'choices', 'all', '条目范围', '用于 Calibre 原生「下载元数据」；「Bangumi 搜索」始终只列书籍。', SCOPES),
        Option('annotate_duplicates', 'bool', False, '为重名候选添加类型后缀',
               '在「Bangumi 搜索」结果中为同名书籍附加类型和卷号。'),
        Option('access_token', 'string', '', 'Bangumi Access Token', '在 Bangumi 获取个人访问令牌。留空使用匿名查询。'),
        Option('proxy_url', 'string', '', '代理',
               '留空使用系统代理。支持 http://127.0.0.1:8080、socks5://127.0.0.1:1080 和 '
               'socks5h://用户名:密码@主机:端口。SOCKS5h 由代理解析目标域名。'),
        Option('include_nsfw', 'bool', False, '包含 NSFW', '需要具有相应权限的 Bangumi Access Token。'),
        Option('write_custom_fields', 'bool', False, '写入自定义列',
               '使用「Bangumi 搜索」写入所选条目时，运行 Calibre 配置目录中的 plugins/bangumi_custom_fields.py。'),
    ]

    def __init__(self, *args, **kwargs):
        Source.__init__(self, *args, **kwargs)
        self.actual_plugin_ = None

    @property
    def user_agent(self):
        version = '.'.join(map(str, self.version))
        return f'{self.author}/calibre-bangumi/{version}'

    def config_widget(self):
        from .gui import BangumiConfig

        return BangumiConfig(self)

    def client(self, log, abort, timeout):
        try:
            client = BangumiClient(log, abort, timeout, self.prefs['access_token'],
                                   self.prefs['include_nsfw'], self.prefs['proxy_url'])
        except ValueError as error:
            log.warning(str(error))
            return None
        client.user_agent = self.user_agent
        return client

    def candidates(self, client, title, authors, identifiers, scope=None, languages=(), expand_series_id=False):
        if client is None:
            return []
        return find_subjects(
            client, title, authors or (), identifiers.get('bgm'), identifiers.get('isbn'),
            scope or self.prefs['search_scope'], self.prefs['search_limit'], self.prefs['filter_number'],
            metadata_language(None, title, languages), expand_series_id=expand_series_id,
        )

    def candidate_metadata(self, subject, title=None, existing=None, languages=(), strict_localized=False):
        language = metadata_language(subject, title, languages)
        localized_title = subject.matched_title(language)
        if existing is not None:
            retained_title = existing.title if not existing.is_null('title') else None
        else:
            retained_title = clean(title)
        if strict_localized:
            chosen_title = localized_title
        else:
            chosen_title = localized_title or (retained_title if language else None) or subject.title
        mi = Metadata(chosen_title, subject.authors)

        summary = subject.localized_summary(language)
        if not strict_localized and not summary and (not language or not retained_title or
                                                     (existing is not None and existing.is_null('comments'))):
            summary = clean(subject.data.get('summary'))
        if summary:
            mi.comments = summary
        mi.publisher = next(infobox_values(subject.data, '出版社', '文库'), None)
        published = clean(subject.data.get('date')) or next(infobox_values(subject.data, '发售日', '開始', '开始'), None)
        if published:
            try:
                mi.pubdate = parse_date(published)
            except (ValueError, TypeError, OverflowError):
                pass
        score = (subject.data.get('rating') or {}).get('score')
        if isinstance(score, (int, float)) and 0 < score <= 10:
            mi.rating = score / 2

        min_votes = max(0, int(self.prefs['tag_user_count']))
        mi.tags = [
            clean(tag.get('name')) for tag in subject.data.get('tags') or ()
            if isinstance(tag, dict) and isinstance(tag.get('count'), int)
            and tag['count'] >= min_votes and clean(tag.get('name'))
        ][:max(0, int(self.prefs['tag_count']))]
        if subject.parent:
            volume = subject.volume
            if strict_localized:
                series = subject.parent.matched_title(language)
                if series:
                    mi.series = series
                    if volume is not None:
                        mi.series_index = volume
            elif volume is not None:
                mi.series = subject.parent.matched_title(language) or subject.parent.title
                mi.series_index = volume

        mi.set_identifier('bgm', str(subject.id))
        for isbn in infobox_values(subject.data, 'ISBN', 'ISBN-13', 'ISBN-10'):
            isbn = check_isbn(isbn)
            if isbn:
                mi.isbn = isbn
                break
        self.clean_downloaded_metadata(mi)
        mi.title = chosen_title
        if existing is not None:
            localized_languages = normalize_languages(languages or ([language] if language else []))
            if localized_languages:
                mi.languages = localized_languages
        return mi

    def get_book_url(self, identifiers):
        value = str(identifiers.get('bgm', ''))
        if re.fullmatch(r'[0-9]{1,18}', value) and int(value) > 0:
            return 'Bangumi', value, f'{BANGUMI_BASE_URL}/subject/{value}'
        return None

    def id_from_url(self, url):
        try:
            parsed = urlsplit(url)
        except ValueError:
            return None
        if parsed.hostname in ('bgm.tv', 'bangumi.tv', 'chii.in'):
            match = re.fullmatch(r'/subject/([1-9][0-9]{0,17})/?', parsed.path)
            if match:
                return 'bgm', match[1]
        return None

    def get_cached_cover_url(self, identifiers):
        subject_id = identifiers.get('bgm')
        if subject_id is None:
            subject_id = self.cached_isbn_to_identifier(check_isbn(identifiers.get('isbn')))
        return self.cached_identifier_to_cover_url(str(subject_id)) if subject_id is not None else None

    def identify_results_keygen(self, title=None, authors=None, identifiers=None):
        return lambda result: result.source_relevance

    def identify(self, log, result_queue, abort, title=None, authors=None, identifiers=None, timeout=30):
        client = self.client(log, abort, timeout)
        subjects = self.candidates(client, title, authors, identifiers or {})
        for index, subject in enumerate(subjects):
            if abort.is_set():
                break
            mi = self.candidate_metadata(subject, title)
            mi.source_relevance = index
            if mi.isbn:
                self.cache_isbn_to_identifier(mi.isbn, str(subject.id))
            if subject.cover and not subject.data.get('nsfw'):
                self.cache_identifier_to_cover_url(str(subject.id), subject.cover)
            result_queue.put(mi)

    def download_cover(self, log, result_queue, abort, title=None, authors=None, identifiers=None,
                       timeout=30, get_best_cover=False):
        client = self.client(log, abort, timeout)
        if client is None or abort.is_set():
            return
        identifiers = identifiers or {}
        url = self.get_cached_cover_url(identifiers)
        if not url:
            match = self.get_book_url(identifiers)
            if match:
                subject = client.detail(int(match[1]))
                url = subject.cover if subject else None
            elif 'bgm' not in identifiers:
                subjects = self.candidates(client, title, authors, identifiers)
                url = next((subject.cover for subject in subjects if subject.cover), None)
        data = client.cover(url)
        if data:
            result_queue.put((self, data))
