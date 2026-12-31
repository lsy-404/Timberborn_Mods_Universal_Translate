"""Read Workshop localization archives and update translation sources."""

import csv
import io
import os
from pathlib import Path, PurePosixPath
import re
import tempfile
import tomllib
from zipfile import ZipFile

import tomli_w


_LOCALE = re.compile(r'^([a-z]{2}[A-Z]{2})[^/]*\.(?:csv|txt)$')
_VERSION = re.compile(r'^version-(\d+(?:\.\d+)*)$', re.IGNORECASE)
_KEY = re.compile(r'^[A-Za-z0-9._]+$')
_RESERVED = {'_meta', 'name', 'field_prompt', 'prompt'}
_MAX_FILE_BYTES = 8 * 1024 * 1024
_MAX_TOTAL_BYTES = 32 * 1024 * 1024
_MAX_FILES = 1000


def _rows(archive, info):
    if info.file_size > _MAX_FILE_BYTES:
        raise ValueError(f'Localization file too large: {info.filename}')
    with archive.open(info) as source:
        data = source.read(_MAX_FILE_BYTES + 1)
    if len(data) > _MAX_FILE_BYTES:
        raise ValueError(f'Localization file too large: {info.filename}')
    text = data.decode('utf-8-sig')
    rows = []
    for row in csv.reader(io.StringIO(text, newline='')):
        if len(row) < 2 or row[0] in ('id', 'ID'):
            continue
        if len(row) > 2 and row[2].strip().lower() == 'comment':
            continue
        if _KEY.fullmatch(row[0]) and row[0] not in _RESERVED:
            rows.append((row[0], row[1]))
    return rows


def _localizations(archive):
    files = []
    for info in archive.infolist():
        path = PurePosixPath(info.filename)
        if info.is_dir() or not any(part.lower() == 'localizations' for part in path.parts[:-1]):
            continue
        locale = _LOCALE.fullmatch(path.name)
        if not locale:
            continue
        versions = [tuple(int(n) for n in m.group(1).split('.'))
                    for part in path.parts[:-1] if (m := _VERSION.fullmatch(part))]
        files.append((info, locale.group(1), max(versions) if versions else ()))
    if len(files) > _MAX_FILES or sum(info.file_size for info, _, _ in files) > _MAX_TOTAL_BYTES:
        raise ValueError('Localization archive exceeds size limit')
    return files


def update_source(archive: ZipFile, destination: Path, title: str, protected_ids: set[str]) -> str:
    files = _localizations(archive)
    english_versions = [version for _, locale, version in files if locale == 'enUS']
    if not english_versions:
        return 'skipped'
    newest = max(english_versions)
    source = {}
    counts = {}
    for info, locale, version in files:
        rows = _rows(archive, info)
        counts[locale] = counts.get(locale, 0) + len(rows)
        if locale != 'enUS' or version != newest:
            continue
        texts = {}
        for key, text in rows:
            texts.setdefault(key, set()).add(text)
        for key, text in rows:
            # A key repeated with different text in one file has no single source, so the mod keeps its own text.
            if len(texts[key]) > 1:
                continue
            if key in source and source[key] != text:
                raise ValueError(f'Conflicting localization key: {key}')
            source[key] = text
    if not source:
        return 'skipped'
    if len(source.keys() & protected_ids) * 2 >= len(source):
        return 'skipped'
    english_count = counts.get('enUS', 0)
    if english_count and any(count >= 5 * english_count for locale, count in counts.items() if locale != 'enUS'):
        return 'skipped'

    destination = Path(destination)
    if destination.exists():
        with destination.open('rb') as f:
            data = tomllib.load(f)
    else:
        data = {'_meta': {'name': title}}
    before = tomli_w.dumps(data)
    for key, text in source.items():
        if key not in data:
            data[key] = {'new': text, 'status': 'normal'}
            continue
        entry = data[key]
        if not isinstance(entry, dict):
            raise ValueError(f'Invalid translation entry: {key}')
        if 'raw' in entry:
            if entry['raw'] != text:
                entry['new'] = text
            else:
                entry.pop('new', None)
        else:
            entry['new'] = text
        if entry.get('status') in ('old', 'abandoned'):
            entry['status'] = 'normal'
    for key, entry in data.items():
        if key not in _RESERVED and key not in source and isinstance(entry, dict) and entry.get('status') != 'old':
            entry['status'] = 'abandoned'
    after = tomli_w.dumps(data)
    if destination.exists() and before == after:
        return 'unchanged'
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n',
                                         dir=destination.parent, delete=False) as f:
            temporary = Path(f.name)
            f.write(after)
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return 'changed'
