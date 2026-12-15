#!/usr/bin/env python3
"""Bounded, data-only XLSX preview for authenticated Pentacle Web file links."""

from __future__ import annotations

import io
import json
import posixpath
import re
import sys
import zipfile
import xml.etree.ElementTree as ET

MAX_INPUT = 16 * 1024 * 1024
MAX_MEMBER = 8 * 1024 * 1024
MAX_TOTAL_XML = 12 * 1024 * 1024
MAX_ENTRIES = 2048
MAX_SHEETS = 64
MAX_ROWS = 400
MAX_COLS = 80
MAX_CELLS_PER_SHEET = 1500
MAX_CELLS_TOTAL = 40000
MAX_SHARED_STRINGS = 100000
MAX_OUTPUT = 2 * 1024 * 1024
REL_ID = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'


class PreviewError(Exception):
    pass


def local(tag: str) -> str:
    return tag.rsplit('}', 1)[-1]


def read_member(archive: zipfile.ZipFile, name: str, total: list[int]) -> bytes:
    try:
        info = archive.getinfo(name)
    except KeyError as exc:
        raise PreviewError('malformed') from exc
    if info.file_size > MAX_MEMBER or info.compress_size > MAX_INPUT:
        raise PreviewError('too_large')
    if info.file_size and not info.compress_size:
        raise PreviewError('malformed')
    if info.compress_size and info.file_size / info.compress_size > 1000:
        raise PreviewError('too_large')
    total[0] += info.file_size
    if total[0] > MAX_TOTAL_XML:
        raise PreviewError('too_large')
    with archive.open(info, 'r') as stream:
        value = stream.read(MAX_MEMBER + 1)
    if len(value) > MAX_MEMBER or len(value) != info.file_size:
        raise PreviewError('malformed')
    if b'<!DOCTYPE' in value.upper() or b'<!ENTITY' in value.upper():
        raise PreviewError('malformed')
    return value


def parse_xml(value: bytes):
    if b'\x00' in value:
        raise PreviewError('malformed')
    try:
        decoded = value.decode('utf-8-sig')
        if re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b', decoded, re.IGNORECASE):
            raise PreviewError('malformed')
        return ET.fromstring(decoded)
    except (ET.ParseError, UnicodeDecodeError, ValueError) as exc:
        raise PreviewError('malformed') from exc


def safe_sheet_target(target: str) -> str:
    if not target or '\\' in target:
        raise PreviewError('malformed')
    value = posixpath.normpath(target.lstrip('/') if target.startswith('/') else posixpath.join('xl', target))
    if not value.startswith('xl/') or value.startswith('../'):
        raise PreviewError('malformed')
    return value


def text_content(element) -> str:
    return ''.join(child.text or '' for child in element.iter() if local(child.tag) == 't')


def parse_xlsx(raw: bytes) -> dict:
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw), 'r')
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise PreviewError('malformed') from exc
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_ENTRIES:
            raise PreviewError('too_large')
        names = [info.filename for info in infos]
        if len(set(names)) != len(names) or any(name.startswith('/') or '..' in name.split('/') for name in names):
            raise PreviewError('malformed')
        total = [0]
        workbook = parse_xml(read_member(archive, 'xl/workbook.xml', total))
        rels = parse_xml(read_member(archive, 'xl/_rels/workbook.xml.rels', total))
        relationships = {}
        for item in rels:
            if local(item.tag) != 'Relationship':
                continue
            if item.attrib.get('TargetMode', '').lower() == 'external':
                relationships[item.attrib.get('Id', '')] = None
            else:
                relationships[item.attrib.get('Id', '')] = safe_sheet_target(item.attrib.get('Target', ''))
        sheet_defs = []
        for node in workbook.iter():
            if local(node.tag) != 'sheet':
                continue
            relation_id = node.attrib.get(REL_ID, '')
            target = relationships.get(relation_id)
            if not target:
                raise PreviewError('malformed')
            sheet_defs.append((node.attrib.get('name') or 'Sheet', target))
        if not sheet_defs or len(sheet_defs) > MAX_SHEETS:
            raise PreviewError('too_large' if sheet_defs else 'malformed')

        strings = []
        if 'xl/sharedStrings.xml' in names:
            shared = parse_xml(read_member(archive, 'xl/sharedStrings.xml', total))
            strings = [text_content(item) for item in shared if local(item.tag) == 'si']
            if len(strings) > MAX_SHARED_STRINGS:
                raise PreviewError('too_large')

        sheets = []
        cell_count = 0
        truncated = False
        for sheet_name, target in sheet_defs:
            root = parse_xml(read_member(archive, target, total))
            rows = []
            sheet_cell_count = 0
            for row in root.iter():
                if local(row.tag) != 'row':
                    continue
                try:
                    row_number = int(row.attrib.get('r', len(rows) + 1))
                except (TypeError, ValueError) as exc:
                    raise PreviewError('malformed') from exc
                cells = []
                for cell in row:
                    if local(cell.tag) != 'c':
                        continue
                    sheet_cell_count += 1
                    ref = cell.attrib.get('r', '')
                    match = re.match(r'^[A-Z]+', ref)
                    column = match.group(0) if match else ''
                    if column:
                        number = 0
                        for char in column:
                            number = number * 26 + ord(char) - 64
                        if number > MAX_COLS:
                            truncated = True
                            continue
                    if sheet_cell_count > MAX_CELLS_PER_SHEET or cell_count >= MAX_CELLS_TOTAL:
                        truncated = True
                        continue
                    cell_count += 1
                    kind = cell.attrib.get('t', '')
                    value_node = next((child for child in cell if local(child.tag) == 'v'), None)
                    formula_node = next((child for child in cell if local(child.tag) == 'f'), None)
                    if kind == 'inlineStr':
                        inline = next((child for child in cell if local(child.tag) == 'is'), None)
                        value = text_content(inline) if inline is not None else ''
                    elif formula_node is not None and (value_node is None or not (value_node.text or '')):
                        value = '=' + (formula_node.text or '')
                    elif value_node is not None:
                        value = value_node.text or ''
                        if kind == 's':
                            try:
                                value = strings[int(value)]
                            except (IndexError, ValueError) as exc:
                                raise PreviewError('malformed') from exc
                        elif kind == 'b':
                            value = 'TRUE' if value == '1' else 'FALSE'
                    else:
                        value = ''
                    cells.append({'ref': ref, 'value': value})
                if cells:
                    if len(rows) < MAX_ROWS:
                        rows.append({'number': row_number, 'cells': cells})
                    else:
                        truncated = True
            sheets.append({'name': sheet_name, 'rows': rows})
        preferred = next((sheet['name'] for sheet in sheets if sheet['name'] == 'Bid intake'), sheets[0]['name'])
        return {'ok': True, 'sheets': sheets, 'startSheet': preferred, 'truncated': truncated or cell_count >= MAX_CELLS_TOTAL}


def main() -> int:
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT:
        result = {'ok': False, 'reason': 'too_large'}
    else:
        try:
            result = parse_xlsx(raw)
        except PreviewError as exc:
            result = {'ok': False, 'reason': str(exc)}
        except (zipfile.BadZipFile, KeyError, ValueError, IndexError, TypeError, OverflowError, OSError, RuntimeError):
            result = {'ok': False, 'reason': 'malformed'}
    encoded = json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if len(encoded) > MAX_OUTPUT:
        encoded = json.dumps({'ok': False, 'reason': 'too_large'}, separators=(',', ':')).encode('utf-8')
    sys.stdout.buffer.write(encoded)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
