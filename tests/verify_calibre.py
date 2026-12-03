"""Run with calibre-debug -e tests/verify_calibre.py in an isolated configuration."""

from io import BytesIO
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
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

from calibre_plugins.bangumi_metadata import BangumiMetadata
from calibre_plugins.bangumi_metadata import custom_fields
from calibre_plugins.bangumi_metadata.bangumi import BangumiClient
from calibre_plugins.bangumi_metadata.gui import BangumiSearchDialog, file_languages, write_selection


TESTS = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTS), str(TESTS.parent)]
from test_bangumi import BangumiSearchTest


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
    assert source.version == (1, 0) and source.author == 'Hancl'
    assert source.client(ThreadSafeLog(), Event(), 3).user_agent == 'Hancl/calibre-bangumi/1.0'
    assert source in list(interface_actions())
    window = QMainWindow()
    action = source.load_actual_plugin(window)
    action.interface_action_base_plugin = source
    action.do_genesis()
    assert action.qaction.text() == 'Bangumi 搜索'
    verify_proxy_configuration(source)

    data = BangumiSearchTest('test_volume_ranking_and_language_alias')
    data.setUp()
    for id_number in (328734, 408476):
        item = data.data[id_number]
        item['infobox'] = [{'key': '作者', 'value': 'Test Author'}, {'key': '日文名', 'value': '義妹生活 (2)'}]
        item['summary'] = 'ある日のことである。'
        item['rating'] = {'score': 8}
        item['images'] = {'large': f'https://lain.bgm.tv/{id_number}.jpg'}

    def request(self, url, payload=None, authenticated=False):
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

            for annotate in (False, True):
                dialog = BangumiSearchDialog(window, source, db, book_id)
                name = dialog.__class__.__module__ + '.question_dialog'
                with patch(name, return_value=annotate) as prompt:
                    dialog.search()
                    wait_for_results(app, dialog)
                    prompt.assert_called_once()
                row = next(row for row in range(dialog.table.rowCount()) if dialog.table.item(row, 3).text() == '408476')
                assert ('漫画 · 第 2 卷' in dialog.table.item(row, 0).text()) == annotate
                assert {dialog.table.item(i, 3).text() for i in range(dialog.table.rowCount())} >= {'328734', '408476'}
                if annotate:
                    dialog.languages = ['jpn']
                    dialog.table.selectRow(row)
                    dialog.cover.setChecked(True)
                    dialog.apply()
                    wait_for_results(app, dialog)
                    assert dialog.result() == QDialog.DialogCode.Accepted
                else:
                    dialog.reject()
                    assert dialog.result() == QDialog.DialogCode.Rejected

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
        finally:
            db.backend.close()
    assert not qt_errors, qt_errors
    print('Calibre source, configuration, candidate prompts, file languages, and standard and custom writes passed.')


if __name__ == '__main__':
    verify()
