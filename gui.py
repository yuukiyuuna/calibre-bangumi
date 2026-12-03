from queue import Empty, Queue
from threading import Event, Lock, Thread

from qt.core import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
    QHeaderView, QLabel, QLineEdit, QPushButton, QTableWidget, QTableWidgetItem, Qt,
    QTimer, QVBoxLayout,
)

from calibre.gui2 import error_dialog, question_dialog, warning_dialog
from calibre.gui2.actions import InterfaceAction
from calibre.gui2.metadata.config import ConfigWidget

from . import metadata_language, normalize_languages
from .bangumi import SCOPES, choose_file_languages, display_rows


BOOK_FORMATS = ('EPUB', 'AZW3', 'AZW', 'MOBI', 'PRC', 'AZW4', 'KFX')


class BangumiConfig(ConfigWidget):
    def create_widgets(self, option):
        super().create_widgets(option)
        if option.name == 'access_token':
            self.widgets[-1].setEchoMode(QLineEdit.EchoMode.Password)
        if option.name == 'proxy_url':
            self.widgets[-1].setPlaceholderText('留空使用系统代理')


def file_languages(db, book_id, library_languages, abort):
    from calibre.customize.ui import get_file_type_metadata
    from calibre.ebooks.metadata.epub import get_metadata as epub_metadata

    formats = set(db.formats(book_id))
    readings = []
    for fmt in BOOK_FORMATS:
        if abort.is_set():
            break
        if fmt not in formats:
            continue
        try:
            stream = db.format(book_id, fmt, as_file=True)
            if stream is None:
                continue
            with stream:
                if fmt == 'EPUB':
                    metadata = epub_metadata(stream, extract_cover=False)
                elif fmt == 'KFX':
                    try:
                        from calibre.ebooks.metadata.kfx import read_metadata_kfx

                        metadata = read_metadata_kfx(stream, read_cover=False)
                    except (ImportError, ValueError, OSError):
                        stream.seek(0)
                        metadata = get_file_type_metadata(stream, 'kfx')
                else:
                    metadata = get_file_type_metadata(stream, fmt.lower())
                readings.append(normalize_languages(metadata.languages or ()))
        except Exception:
            # Unreadable formats do not prevent using another format or the library title.
            continue
    return choose_file_languages(readings, library_languages)


class SearchLog:
    def __init__(self):
        self.messages = []
        self.lock = Lock()

    def warning(self, message):
        with self.lock:
            if message not in self.messages:
                self.messages.append(message)


class BangumiSearchDialog(QDialog):
    def __init__(self, parent, source, db, book_id):
        super().__init__(parent)
        self.source, self.db, self.book_id = source, db, book_id
        self.book = db.get_metadata(book_id)
        self.book_title = self.book.title if not self.book.is_null('title') else ''
        self.languages = None
        self.subjects = []
        self.abort = Event()
        self.pending_job = None
        self.setWindowTitle('Bangumi 搜索')
        self.resize(790, 460)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.title = QLineEdit(self.book_title, self)
        self.subject_id = QLineEdit(self.book.get_identifiers().get('bgm', ''), self)
        self.subject_id.setPlaceholderText('留空时按书名搜索')
        self.scope = QComboBox(self)
        for key, label in SCOPES.items():
            self.scope.addItem(label, key)
        self.scope.setCurrentIndex(max(0, self.scope.findData(source.prefs['search_scope'])))
        form.addRow('书名', self.title)
        form.addRow('Bangumi ID', self.subject_id)
        form.addRow('条目范围', self.scope)
        self.search_button = QPushButton('搜索', self)
        self.search_button.clicked.connect(self.search)
        self.title.returnPressed.connect(self.search)
        self.subject_id.returnPressed.connect(self.search)
        form.addRow(self.search_button)
        layout.addLayout(form)

        self.table = QTableWidget(0, 4, self)
        self.table.setHorizontalHeaderLabels(['书名', '条目类型', '作者', 'Bangumi ID'])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.itemSelectionChanged.connect(self.update_apply_button)
        layout.addWidget(self.table)

        self.status = QLabel(self)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.cover = QCheckBox('同时下载所选条目的封面', self)
        self.cover.setEnabled(False)
        layout.addWidget(self.cover)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.reject)
        self.apply_button = buttons.addButton('写入所选条目', QDialogButtonBox.ButtonRole.ActionRole)
        self.apply_button.clicked.connect(self.apply)
        self.apply_button.setEnabled(False)
        layout.addWidget(buttons)

        self.timer = QTimer(self)
        self.timer.setInterval(50)
        self.timer.timeout.connect(self.poll)
        self.finished.connect(self.stop)

    def stop(self, *args):
        self.abort.set()
        self.timer.stop()

    def update_apply_button(self):
        if hasattr(self, 'apply_button'):
            row = self.table.currentRow()
            selected = self.pending_job is None and 0 <= row < len(self.subjects)
            self.apply_button.setEnabled(selected)
            self.cover.setEnabled(selected and bool(self.subjects[row].cover))

    def run_job(self, task, done):
        self.abort = abort = Event()
        self.pending_job = result = Queue()
        self.on_job_result = done
        self.search_button.setEnabled(False)
        self.update_apply_button()

        def work():
            try:
                result.put((True, task(abort)))
            except Exception as error:
                result.put((False, type(error).__name__))

        Thread(target=work, name='Bangumi search', daemon=True).start()
        self.timer.start()

    def poll(self):
        if self.pending_job is None:
            return
        try:
            success, value = self.pending_job.get_nowait()
        except Empty:
            return
        self.timer.stop()
        self.pending_job = None
        self.search_button.setEnabled(True)
        self.update_apply_button()
        if success:
            self.on_job_result(value)
        else:
            self.status.setText(f'Bangumi 操作失败（{value}）。')

    def search(self):
        if self.pending_job is not None:
            return
        title, subject_id = self.title.text().strip(), self.subject_id.text().strip()
        if not title and not subject_id:
            self.status.setText('请输入书名或 Bangumi ID。')
            return
        scope, authors = self.scope.currentData(), self.book.authors
        identifiers = {'bgm': subject_id} if subject_id else {}
        if self.book.isbn:
            identifiers['isbn'] = self.book.isbn
        log = SearchLog()
        self.table.setRowCount(0)
        self.status.setText('正在读取书籍语言并搜索 Bangumi…')

        def task(abort):
            languages = self.languages
            if languages is None:
                languages = file_languages(self.db, self.book_id, normalize_languages(self.book.languages or ()), abort)
            client = self.source.client(log, abort, 10)
            subjects = self.source.candidates(client, title, authors, identifiers, scope, languages)
            return subjects, languages, log.messages

        self.run_job(task, self.show_results)

    def show_results(self, result):
        self.subjects, self.languages, messages = result

        def title_for(subject):
            language = metadata_language(subject, self.book_title, self.languages)
            return subject.matched_title(language) or subject.title

        rows = display_rows(self.subjects, title_for)
        annotate = any(duplicate for _, _, duplicate in rows) and question_dialog(
            self, 'Bangumi 候选书名重复',
            '部分候选书名相同。是否在本次列表的重名书名后加上条目类型括注？', default_yes=False,
        )
        self.table.setRowCount(len(rows))
        for row, (subject, title, duplicate) in enumerate(rows):
            kind = f'{subject.platform} · {subject.kind_label}'
            shown_title = f'{title}（{kind}）' if annotate and duplicate else title
            for column, value in enumerate((shown_title, kind, '、'.join(subject.authors), str(subject.id))):
                self.table.setItem(row, column, QTableWidgetItem(value))
        if rows:
            self.table.selectRow(0)
        else:
            messages = ['没有找到可用的 Bangumi 条目。', *messages]
        self.status.setText('\n'.join(messages))
        self.update_apply_button()

    def apply(self):
        row = self.table.currentRow()
        if self.pending_job is not None or row < 0:
            return
        subject = self.subjects[row]
        if self.cover.isChecked() and subject.cover:
            log = SearchLog()
            self.status.setText('正在下载所选条目的封面…')

            def task(abort):
                client = self.source.client(log, abort, 10)
                return client.cover(subject.cover) if client else None

            self.run_job(task, lambda data: self.save_selection(subject, data, log.messages))
        else:
            self.save_selection(subject)

    def save_selection(self, subject, cover=None, messages=()):
        if not self.db.has_id(self.book_id):
            self.status.setText('此书已从书库移除。')
            return
        if cover:
            from calibre.utils.img import image_from_data

            try:
                image_from_data(cover)
            except (ValueError, OSError):
                messages = [*messages, 'Bangumi 返回的封面不是可读取的图片。']
                cover = None
        try:
            custom_warnings = write_selection(
                self.source, self.db, self.book_id, subject, self.book_title, self.languages, cover,
            )
        except Exception as error:
            error_dialog(self, '写入 Bangumi 元数据失败', type(error).__name__, show=True)
            return
        if messages:
            error_dialog(self, '未下载封面', '\n'.join(messages), show=True)
        if custom_warnings:
            warning_dialog(self, 'Bangumi 自定义列写入提示', '标准元数据已保存。展开详情查看自定义列写入问题。',
                           '\n'.join(custom_warnings), show=True)
        self.accept()


def write_selection(source, db, book_id, subject, book_title, languages, cover=None):
    current = db.get_metadata(book_id)
    mi = source.candidate_metadata(subject, book_title, current, languages)
    ignored = set(source.prefs['ignore_fields'])
    for field in ('tags', 'pubdate', 'publisher', 'comments', 'rating', 'series', 'languages'):
        if field in ignored:
            setattr(mi, field, None)
    mi.series_index = current.series_index if mi.is_null('series') else mi.series_index
    if not mi.is_null('rating'):
        mi.rating *= 2
    if cover:
        mi.cover_data = (None, cover)
    db.set_metadata(book_id, mi, set_title=not mi.is_null('title'), set_authors=not mi.is_null('authors'))
    if source.prefs['write_custom_fields']:
        from .custom_fields import write_custom_fields

        return write_custom_fields(db, book_id, subject.data)
    return []


class BangumiAction(InterfaceAction):
    name = 'Bangumi 搜索'
    action_spec = ('Bangumi 搜索', 'download-metadata.png', '为所选书籍搜索并选择 Bangumi 条目', None)
    dont_add_to = frozenset({'context-menu-device', 'toolbar-device', 'menubar-device'})

    def genesis(self):
        self.qaction.triggered.connect(self.search_book)

    def search_book(self):
        selection = self.gui.library_view.get_selected_ids()
        if len(selection) != 1:
            error_dialog(self.gui, 'Bangumi 搜索', '请选择一本书。', show=True)
            return
        book_id = next(iter(selection))
        db = self.gui.current_db.new_api
        dialog = BangumiSearchDialog(self.gui, self.interface_action_base_plugin, db, book_id)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.gui.iactions['Edit Metadata'].refresh_books_after_metadata_edit([book_id])
