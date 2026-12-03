from pathlib import Path

from calibre.utils.config import config_dir


def write_custom_fields(db, book_id, subject_data):
    script = Path(config_dir) / 'plugins' / 'bangumi_custom_fields.py'
    namespace = {'__name__': script.stem, '__file__': str(script)}
    try:
        exec(compile(script.read_bytes(), str(script), 'exec'), namespace)
        get_custom_fields = namespace.get('get_custom_fields')
        if not callable(get_custom_fields):
            return [f'{script.name} 需要定义 get_custom_fields(subject_data)。']
        values = get_custom_fields(subject_data)
        if not isinstance(values, dict):
            return [f'{script.name} 的 get_custom_fields() 必须返回字典。']
    except (Exception, SystemExit) as error:
        return [f'无法运行 {script}\n{type(error).__name__} · {error}']

    columns = db.field_metadata.custom_field_metadata()
    warnings = []
    for key, value in values.items():
        if not isinstance(key, str) or not key.startswith('#'):
            warnings.append(f'{key!r} 不是以 # 开头的自定义列查找名。')
            continue
        column = columns.get(key)
        if column is None:
            continue
        if column['datatype'] == 'composite' or not column.get('is_editable', True):
            warnings.append(f'自定义列 {key} 只读。')
            continue
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if isinstance(value, (list, tuple, set, frozenset)) and not value:
            continue
        try:
            db.set_field(key, {book_id: value}, allow_case_change=False)
        except Exception as error:
            warnings.append(f'无法写入自定义列 {key}（{type(error).__name__} · {error}）。')
    return warnings
