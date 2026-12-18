"""Run with calibre-debug -e tests/verify_calibre.py in an isolated configuration."""

from io import BytesIO
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
from urllib.error import HTTPError
from zipfile import ZipFile
import sys

from calibre.customize.ui import interface_actions, metadata_plugins
from calibre.db.backend import DB
from calibre.db.cache import Cache
from calibre.ebooks.metadata.book.base import Metadata
from calibre.ebooks.metadata.sources.identify import identify
from calibre.gui2 import Application
from calibre.utils.img import image_to_data
from calibre.utils.logging import ThreadSafeLog
from qt.core import QDialog, QImage, QLineEdit, QMainWindow, Qt

from calibre_plugins.bangumi_metadata import BangumiMetadata, PLUGIN_VERSION
from calibre_plugins.bangumi_metadata import custom_fields
from calibre_plugins.bangumi_metadata.bangumi import API_URL, BangumiClient, Subject
from calibre_plugins.bangumi_metadata.gui import BangumiSearchDialog, file_languages, write_selection


TESTS = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTS), str(TESTS.parent)]
from test_bangumi import BangumiSearchTest, related, subject


def epub(language):
    stream = BytesIO()
    language_tag = f'<dc:language>{language}</dc:language>' if language else ''
    with ZipFile(stream, 'w') as book:
        book.writestr('mimetype', 'application/epub+zip')
        book.writestr('META-INF/container.xml', '''<container version="1.0"
          xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>
          <rootfile full-path="book.opf" media-type="application/oebps-package+xml"/>
          </rootfiles></container>''')
        book.writestr('book.opf', f'''<package xmlns="http://www.idpf.org/2007/opf" version="2.0"
          unique-identifier="uid"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
          <dc:identifier id="uid">urn:calibre-bangumi:test</dc:identifier>
          <dc:title>义妹生活 2</dc:title>{language_tag}</metadata><manifest>
          <item id="page" href="page.xhtml" media-type="application/xhtml+xml"/>
          </manifest><spine><itemref idref="page"/></spine></package>''')
        book.writestr('page.xhtml', '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>Test</p></body></html>')
    stream.seek(0)
    return stream


def wait_for_results(app, dialog):
    until = monotonic() + 6
    while dialog.pending_job is not None and monotonic() < until:
        app.processEvents()
        sleep(0.015)
    assert dialog.pending_job is None, 'Search did not complete'


def verify_custom_field_writes(window, source, db, book_id, subject):
    assert source.prefs.defaults['write_custom_fields'] is False
    prefs = {**source.prefs.defaults, **source.prefs, 'write_custom_fields': False}
    with TemporaryDirectory() as directory, patch.object(custom_fields, 'config_dir', directory), \
            patch.object(type(source), 'prefs', property(lambda self: prefs)):
        script = Path(directory, 'plugins', 'bangumi_custom_fields.py')
        script.parent.mkdir()
        loaded = script.with_suffix('.loaded')
        script.write_text('''from pathlib import Path
Path(__file__).with_suffix('.loaded').touch()

def get_custom_fields(subject_data):
    return {'#illustrator': subject_data['name'], '#volume_count': 0, '#reviewed': False,
            '#absent': 'missing', '#computed': 'read-only', 'title': 'not a custom column'}
''', encoding='utf-8')
        db.set_field('#illustrator', {book_id: '已有插画师'})
        db.set_field('#volume_count', {book_id: 3})
        db.set_field('#reviewed', {book_id: True})

        def apply_selection():
            return write_selection(source, db, book_id, subject, '义妹生活 2', ['jpn'])

        assert apply_selection() == []
        assert not loaded.exists()
        assert db.field_for('#illustrator', book_id) == '已有插画师'
        assert source.prefs['write_custom_fields'] is False

        configuration = source.config_widget()
        assert '#illustrator' not in configuration.fields_model.fields
        assert not loaded.exists()
        checkbox, = [widget for widget in configuration.widgets if widget.opt.name == 'write_custom_fields']
        assert not checkbox.isChecked()
        checkbox.setChecked(True)
        configuration.commit()
        assert source.prefs['write_custom_fields'] is True
        results = Queue()
        source.identify(ThreadSafeLog(), results, Event(), identifiers={'bgm': str(subject.id)})
        assert not results.empty()
        assert not loaded.exists()

        warnings = apply_selection()
        assert len(warnings) == 2 and all(key in '\n'.join(warnings) for key in ('#computed', 'title'))
        assert '#absent' not in '\n'.join(warnings)
        assert '#absent' not in db.field_metadata.custom_field_metadata()
        assert loaded.exists()
        assert db.field_for('#illustrator', book_id) == subject.data['name']
        assert db.field_for('#volume_count', book_id) == 0
        assert db.field_for('#reviewed', book_id) is False
        assert db.field_for('title', book_id) == '義妹生活 (2)'

        script.write_text("def get_custom_fields(subject_data):\n    return {'#missing': 'unused'}\n", encoding='utf-8')
        columns = set(db.field_metadata.custom_field_metadata())
        db.set_field('title', {book_id: '等待写入标准书名'})
        dialog = BangumiSearchDialog(window, source, db, book_id)
        dialog.languages = ['jpn']
        with patch('calibre_plugins.bangumi_metadata.gui.warning_dialog') as warning, \
                patch('calibre_plugins.bangumi_metadata.gui.error_dialog') as error:
            dialog.save_selection(subject)
        assert dialog.result() == QDialog.DialogCode.Accepted
        assert db.field_for('title', book_id) == '義妹生活 (2)'
        assert set(db.field_metadata.custom_field_metadata()) == columns
        warning.assert_not_called()
        error.assert_not_called()

        script.write_text('''def get_custom_fields(subject_data):
    return {'#illustrator': ' ', '#volume_count': 'invalid integer', '#reviewed': None}
''', encoding='utf-8')
        warnings = apply_selection()
        assert len(warnings) == 1 and '#volume_count' in warnings[0]
        assert db.field_for('#illustrator', book_id) == subject.data['name']
        assert db.field_for('#volume_count', book_id) == 0
        assert db.field_for('#reviewed', book_id) is False

        script.write_text("def get_custom_fields(subject_data):\n    raise ValueError('示例脚本错误')\n", encoding='utf-8')
        db.set_field('title', {book_id: '等待写入标准书名'})
        dialog = BangumiSearchDialog(window, source, db, book_id)
        dialog.languages = ['jpn']
        with patch('calibre_plugins.bangumi_metadata.gui.warning_dialog') as warning:
            dialog.save_selection(subject)
        assert dialog.result() == QDialog.DialogCode.Accepted
        assert db.field_for('title', book_id) == '義妹生活 (2)'
        assert db.field_for('#illustrator', book_id) == subject.data['name']
        warning.assert_called_once()
        assert '示例脚本错误' in warning.call_args.args[3]

        script.unlink()
        warnings = apply_selection()
        assert len(warnings) == 1 and script.name in warnings[0] and 'FileNotFoundError' in warnings[0]


def verify_proxy_configuration(source):
    original = source.prefs['proxy_url']
    try:
        source.prefs['proxy_url'] = 'http://127.0.0.1:8080'
        configuration = source.config_widget()
        widgets = {widget.opt.name: widget for widget in configuration.widgets}
        token_field, proxy_field = widgets['access_token'], widgets['proxy_url']
        assert 'annotate_duplicates' in widgets
        assert not widgets['annotate_duplicates'].isChecked()
        assert source.prefs.defaults['annotate_duplicates'] is False
        assert token_field.echoMode() == QLineEdit.EchoMode.Password
        assert list(widgets)[-4:] == ['access_token', 'proxy_url', 'include_nsfw', 'write_custom_fields']
        token_row = configuration.l.getItemPosition(configuration.l.indexOf(token_field))[0]
        proxy_row = configuration.l.getItemPosition(configuration.l.indexOf(proxy_field))[0]
        assert proxy_row == token_row + 1
        assert configuration.l.itemAtPosition(proxy_row, 0).widget().text() == '代理'
        assert proxy_field.placeholderText() == '留空使用系统代理'
        assert proxy_field.text() == 'http://127.0.0.1:8080'

        address = 'socks5h://demo:p%40ss@127.0.0.1:1080'
        proxy_field.setText(address)
        configuration.commit()
        reopened = source.config_widget()
        saved_proxy, = [widget for widget in reopened.widgets if widget.opt.name == 'proxy_url']
        assert saved_proxy.text() == address
    finally:
        source.prefs['proxy_url'] = original


def verify_series_writes(app, window, source, db, data):
    title = data.data[348566]['name']
    series_title = data.data[341376]['name']
    result, = identify(
        ThreadSafeLog(), Event(), title=title, identifiers={'bgm': '348566'}, allowed_plugins={'Bangumi'},
    )
    assert result.get_identifiers()['bgm'] == '348566'
    assert (result.series, result.series_index) == (series_title, 2)

    book = Metadata(title, ['Existing Author'])
    book.languages = ['jpn']
    book_id = db.create_book_entry(book)
    dialog = BangumiSearchDialog(window, source, db, book_id)
    dialog.subject_id.setText('348566')
    dialog.search()
    wait_for_results(app, dialog)
    roman, = dialog.subjects
    assert dialog.table.item(0, 1).text() == '小说 · 第 2 卷'
    dialog.apply()
    assert dialog.result() == QDialog.DialogCode.Accepted
    saved = db.get_metadata(book_id)
    assert saved.get_identifiers()['bgm'] == '348566'
    assert (saved.series, saved.series_index) == (series_title, 2)

    client = source.client(ThreadSafeLog(), Event(), 5)
    first, = source.candidates(client, series_title, [], {'bgm': '338043'}, 'books', ['jpn'])
    blank_id = db.create_book_entry(Metadata(series_title, ['Existing Author']))
    for target_id, expected in ((blank_id, (None, None)), (book_id, (series_title, 2))):
        write_selection(source, db, target_id, first, series_title, ['jpn'])
        saved = db.get_metadata(target_id)
        assert saved.get_identifiers()['bgm'] == '338043'
        assert (saved.series, saved.series_index) == expected

    zero = Subject(subject(900001, f'{series_title} 第0卷'), parent=roman.parent, related_volume=True)
    fractional = Subject(subject(900002, f'{series_title} (4.5)'), parent=roman.parent, related_volume=True)
    original_ignored = source.prefs['ignore_fields']
    try:
        source.prefs['ignore_fields'] = ['series']
        write_selection(source, db, book_id, fractional, title, ['jpn'])
        saved = db.get_metadata(book_id)
        assert (saved.series, saved.series_index) == (series_title, 2)
    finally:
        source.prefs['ignore_fields'] = original_ignored

    for entry, volume in ((zero, 0), (fractional, 4.5)):
        write_selection(source, db, book_id, entry, title, ['jpn'])
        saved = db.get_metadata(book_id)
        assert (saved.series, saved.series_index) == (series_title, volume)


def verify_title_search_writes(app, window, source, db, data, requests):
    title = data.data[348566]['name']
    parents = data.links[348566]
    old_series = ('Existing series', 7)
    search_url = API_URL + '/search/subjects?limit=5'
    detail_url = API_URL + '/subjects/348566'
    relations_url = detail_url + '/subjects'
    parent_url = API_URL + '/subjects/341376'
    original_ignored = source.prefs['ignore_fields']
    try:
        for ignored, links, write_requests, expected_series in (
            ([], parents, [detail_url, relations_url, parent_url], (data.data[341376]['name'], 2)),
            ([], [], [detail_url, relations_url], old_series),
            (['series'], parents, [detail_url], old_series),
        ):
            source.prefs['ignore_fields'] = ignored
            book = Metadata(title, ['Existing Author'])
            book.languages = ['jpn']
            book.series, book.series_index = old_series
            book_id = db.create_book_entry(book)
            dialog = BangumiSearchDialog(window, source, db, book_id)
            start = len(requests)
            dialog.search()
            wait_for_results(app, dialog)
            assert requests[start:] == [search_url]
            assert dialog.table.rowCount() == 1
            assert dialog.table.item(0, 1).text() == '小说'
            assert dialog.table.item(0, 3).text() == '348566'

            if ignored:
                with patch.dict(data.data, {348566: None}):
                    dialog.apply()
                    wait_for_results(app, dialog)
                assert requests[start:] == [search_url, detail_url]
                assert dialog.apply_button.isEnabled() and 'HTTP 404' in dialog.status.text()
                assert 'bgm' not in db.get_metadata(book_id).get_identifiers()

            start = len(requests)
            with patch.dict(data.links, {348566: links}):
                dialog.apply()
                wait_for_results(app, dialog)
            assert requests[start:] == write_requests
            assert dialog.result() == QDialog.DialogCode.Accepted
            saved = db.get_metadata(book_id)
            assert saved.get_identifiers()['bgm'] == '348566'
            assert (saved.series, saved.series_index) == expected_series
    finally:
        source.prefs['ignore_fields'] = original_ignored


def verify_title_search_errors(app, window, source, db):
    book_id = db.create_book_entry(Metadata('Unknown title', ['Existing Author']))
    for responses, expected in (
        ([b'{"data":[]}', b'{"data":[]}'], '未检索到数据。可手动输入 Bangumi ID 进行精确搜索。'),
        ([HTTPError(API_URL, 429, 'Too Many Requests', {}, None)], 'Bangumi 搜索失败。\nBangumi 请求失败（HTTP 429）。'),
    ):
        dialog = BangumiSearchDialog(window, source, db, book_id)
        with patch.object(BangumiClient, '_request', side_effect=responses) as request:
            dialog.search()
            wait_for_results(app, dialog)
            assert request.call_count == len(responses)
        assert dialog.table.rowCount() == 0 and not dialog.apply_button.isEnabled()
        assert dialog.status.text() == expected
        dialog.reject()


def verify():
    app = Application([])
    qt_errors = []

    def capture_exception(kind, value, traceback):
        qt_errors.append(value)
        sys.__excepthook__(kind, value, traceback)

    sys.excepthook = capture_exception
    image = QImage(12, 18, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.darkBlue)
    cover = image_to_data(image)
    source, = [item for item in metadata_plugins(['identify']) if item.name == 'Bangumi']
    assert isinstance(source, BangumiMetadata)
    assert source.version == PLUGIN_VERSION and len(source.version) == 2 and source.author == 'Hancl'
    version = '.'.join(map(str, PLUGIN_VERSION))
    assert source.client(ThreadSafeLog(), Event(), 3).user_agent == f'Hancl/calibre-bangumi/{version}'
    assert source in list(interface_actions())
    window = QMainWindow()
    action = source.load_actual_plugin(window)
    action.interface_action_base_plugin = source
    action.do_genesis()
    assert action.qaction.text() == 'Bangumi 搜索'
    verify_proxy_configuration(source)

    data = BangumiSearchTest('test_volume_ranking_and_language_alias')
    data.setUp()
    target_data = subject(
        290395, '処刑少女の生きる道(バージンロード) (2) ―ホワイト・アウト―',
        summary='これは日本語のあらすじです。',
    )
    series_data = subject(
        286528, '処刑少女の生きる道', '处刑少女的生存之道', series=True,
        platform='小说',
    )
    data.data.update({290395: target_data, 286528: series_data})
    data.links[290395] = [related(series_data, '系列')]
    data.links[286528] = [related(target_data, '单行本')]
    for id_number in (328734, 408476):
        item = data.data[id_number]
        item['infobox'] = [{'key': '作者', 'value': 'Test Author'}, {'key': '日文名', 'value': '義妹生活 (2)'}]
        item['summary'] = 'ある日のことである。'
        item['rating'] = {'score': 8}
        item['images'] = {'large': f'https://lain.bgm.tv/{id_number}.jpg'}

    requests = []

    def request(self, url, payload=None, authenticated=False):
        requests.append(url)
        if url.startswith('https://lain.bgm.tv/'):
            assert not authenticated
            return cover
        return data.request(url, payload, authenticated)

    with TemporaryDirectory() as directory, patch.object(BangumiClient, '_request', request):
        db = Cache(DB(directory))
        db.init()
        for label, datatype in (('illustrator', 'text'), ('volume_count', 'int'), ('reviewed', 'bool'),
                                ('computed', 'composite')):
            db.create_custom_column(label, label, datatype, False)
        db.backend.close()
        db = Cache(DB(directory))
        db.init()
        try:
            verify_series_writes(app, window, source, db, data)
            verify_title_search_writes(app, window, source, db, data, requests)
            verify_title_search_errors(app, window, source, db)

            old = Metadata('义妹生活 2', ['Existing Author'])
            old.languages = ['eng']
            old.comments = 'Existing summary.'
            old.series = 'Existing series'
            old.series_index = 7
            old.set_identifier('testid', 'preserve')
            book_id = db.create_book_entry(old)
            db.add_format(book_id, 'EPUB', epub('ja'))
            assert file_languages(db, book_id, ['eng'], Event()) == ['jpn']
            for path in sys.argv[1:]:
                book_file = Path(path)
                with book_file.open('rb') as kindle:
                    db.add_format(book_id, book_file.suffix[1:].upper(), kindle)
                assert file_languages(db, book_id, ['eng'], Event()) == ['eng'], 'AZW3 language was not read'
            missing = db.create_book_entry(Metadata('경험', ['Example']))
            db.add_format(missing, 'EPUB', epub(None))
            assert file_languages(db, missing, [], Event()) == []

            results = identify(ThreadSafeLog(), Event(), title='义妹生活 2', allowed_plugins={'Bangumi'})
            assert any(item.get_identifiers().get('bgm') in ('328734', '408476') for item in results)
            assert not any(item.languages and item.languages != ['und'] for item in results)
            queue = Queue()
            source.download_cover(ThreadSafeLog(), queue, Event(), identifiers={'bgm': '408476'})
            assert queue.get_nowait() == (source, cover)

            original_annotation_setting = source.prefs['annotate_duplicates']
            try:
                for annotate in (False, True):
                    source.prefs['annotate_duplicates'] = annotate
                    dialog = BangumiSearchDialog(window, source, db, book_id)
                    name = dialog.__class__.__module__ + '.question_dialog'
                    start = len(requests)
                    with patch(name, create=True) as prompt:
                        dialog.search()
                        wait_for_results(app, dialog)
                        prompt.assert_not_called()
                    assert not hasattr(dialog, 'scope')
                    assert requests[start:] == [API_URL + '/search/subjects?limit=5']
                    row = next(row for row in range(dialog.table.rowCount()) if dialog.table.item(row, 3).text() == '408476')
                    assert ('（漫画）' in dialog.table.item(row, 0).text()) == annotate
                    assert dialog.table.item(row, 1).text() == '漫画'
                    assert {dialog.table.item(i, 3).text() for i in range(dialog.table.rowCount())} >= {'328734', '408476'}
                    assert not ({'328731', '342552'} & {
                        dialog.table.item(i, 3).text() for i in range(dialog.table.rowCount())
                    })
                    if annotate:
                        dialog.languages = ['jpn']
                        dialog.table.selectRow(row)
                        dialog.cover.setChecked(True)
                        dialog.apply()
                        wait_for_results(app, dialog)
                        assert dialog.result() == QDialog.DialogCode.Accepted
                        assert requests[start + 1:] == [
                            API_URL + '/subjects/408476', API_URL + '/subjects/408476/subjects',
                            API_URL + '/subjects/342552', 'https://lain.bgm.tv/408476.jpg',
                        ]
                    else:
                        dialog.reject()
                        assert dialog.result() == QDialog.DialogCode.Rejected
            finally:
                source.prefs['annotate_duplicates'] = original_annotation_setting

            saved = db.get_metadata(book_id)
            assert saved.title == '義妹生活 (2)', saved.title
            assert saved.series_index == 2 and saved.languages == ['jpn'] and saved.rating == 8
            assert saved.get_identifiers() == {'bgm': '408476', 'testid': 'preserve'}
            assert db.cover(book_id)

            chosen, = source.candidates(source.client(ThreadSafeLog(), Event(), 5), 'Test title', [], {'bgm': '318474'})
            write_selection(source, db, book_id, chosen, 'Test title', ['eng'])
            saved = db.get_metadata(book_id)
            assert saved.title == '義妹生活 (2)' and saved.comments == 'ある日のことである。'
            assert saved.series_index == 2

            chosen, = source.candidates(source.client(ThreadSafeLog(), Event(), 5), 'Test title', [], {'bgm': '408476'})
            verify_custom_field_writes(window, source, db, book_id, chosen)

            expanded = source.candidates(
                source.client(ThreadSafeLog(), Event(), 5), '义妹生活 2', [], {'bgm': '328731'},
                'books', ['jpn'], expand_series_id=True,
            )
            assert expanded and all(not item.is_series for item in expanded)
            assert {'318474', '328734'} <= {str(item.id) for item in expanded}

            locale_chinese = Metadata('旧中文书名', ['Existing Author'])
            locale_chinese.comments = '保留的中文简介'
            locale_chinese.series = '保留的系列'
            locale_chinese.series_index = 7
            chinese_id = db.create_book_entry(locale_chinese)
            localized, = source.candidates(
                source.client(ThreadSafeLog(), Event(), 5), locale_chinese.title, [],
                {'bgm': '290395'}, 'books', ['zho'],
            )
            write_selection(source, db, chinese_id, localized, locale_chinese.title, ['zho'])
            saved_chinese = db.get_metadata(chinese_id)
            assert saved_chinese.title == '旧中文书名'
            assert saved_chinese.comments == '保留的中文简介'
            assert saved_chinese.series == '处刑少女的生存之道'
            assert saved_chinese.series_index == 2

            locale_japanese = Metadata('旧日文书名', ['Existing Author'])
            locale_japanese.comments = '旧日文简介'
            locale_japanese.series = '旧系列'
            locale_japanese.series_index = 9
            japanese_id = db.create_book_entry(locale_japanese)
            write_selection(source, db, japanese_id, localized, locale_japanese.title, ['jpn'])
            saved_japanese = db.get_metadata(japanese_id)
            assert saved_japanese.title == target_data['name']
            assert saved_japanese.comments == target_data['summary']
            assert saved_japanese.series == series_data['name']
            assert saved_japanese.series_index == 2

            series_data['name_cn'] = ''
            db.set_field('series_index', {chinese_id: 7})
            no_chinese_series = source.candidates(
                source.client(ThreadSafeLog(), Event(), 5), locale_chinese.title, [],
                {'bgm': '290395'}, 'books', ['zho'],
            )[0]
            write_selection(source, db, chinese_id, no_chinese_series, locale_chinese.title, ['zho'])
            saved_chinese = db.get_metadata(chinese_id)
            assert saved_chinese.title == '旧中文书名'
            assert saved_chinese.comments == '保留的中文简介'
            assert saved_chinese.series == '处刑少女的生存之道'
            assert saved_chinese.series_index == 7

            series_data['name_cn'] = '处刑少女的生存之道'
            other_series = subject(999001, '別のシリーズ', '另一个系列', series=True, platform='小说')
            data.data[999001] = other_series
            data.links[290395].append(related(other_series, '系列'))
            ambiguous, = source.candidates(
                source.client(ThreadSafeLog(), Event(), 5), locale_chinese.title, [],
                {'bgm': '290395'}, 'books', ['zho'],
            )
            assert ambiguous.parent is None
            write_selection(source, db, chinese_id, ambiguous, locale_chinese.title, ['zho'])
            saved_chinese = db.get_metadata(chinese_id)
            assert saved_chinese.series == '处刑少女的生存之道'
            assert saved_chinese.series_index == 7
        finally:
            db.backend.close()
    assert not qt_errors, qt_errors
    print('Calibre source, configuration, candidate prompts, file languages, and standard and custom writes passed.')


if __name__ == '__main__':
    verify()
