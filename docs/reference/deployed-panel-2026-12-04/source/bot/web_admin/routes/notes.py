"""Заметки админки: общая доска в разделе «Инструменты»."""
import json
import re

from loguru import logger
from quart import jsonify, render_template, request

from db_helpers import utc_now_iso
from web_admin.async_db import async_execute_db, async_query_db, get_db_connection

COLORS = ('sand', 'sky', 'mint', 'amber', 'rose', 'violet', 'cyan', 'slate')
_TAG_RE = re.compile(r'^[\w\-]{1,24}$', re.UNICODE)
_ready = False


async def _ensure_table():
    global _ready
    if _ready:
        return
    async with get_db_connection() as db:
        await db.execute('''
            CREATE TABLE IF NOT EXISTS admin_notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                color TEXT NOT NULL DEFAULT 'sand',
                tags TEXT NOT NULL DEFAULT '[]',
                pinned INTEGER NOT NULL DEFAULT 0,
                position INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        ''')
        await db.execute(
            'CREATE INDEX IF NOT EXISTS idx_admin_notes_order ON admin_notes(pinned, position)'
        )
        await db.commit()
    _ready = True


def _tags(raw) -> list:
    if raw is None or raw == '':
        return []
    items = raw
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith('['):
            try:
                items = json.loads(text)
            except json.JSONDecodeError:
                items = re.split(r'[,;\s]+', text)
        else:
            items = re.split(r'[,;\s]+', text)
    if not isinstance(items, list):
        raise ValueError('Теги: ожидается список')
    out = []
    seen = set()
    for item in items:
        tag = str(item or '').strip()
        if not tag:
            continue
        if not _TAG_RE.match(tag):
            raise ValueError('Тег: 1–24 символа, буквы, цифры, _ и -')
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(tag)
        if len(out) > 8:
            raise ValueError('Не больше 8 тегов')
    return out


def _color(raw) -> str:
    text = str(raw or 'sand').strip().lower()
    if text not in COLORS:
        raise ValueError('Неизвестный цвет плитки')
    return text


def _note_row(row: dict) -> dict:
    try:
        tags = json.loads(row.get('tags') or '[]')
    except json.JSONDecodeError:
        tags = []
    if not isinstance(tags, list):
        tags = []
    return {
        'id': int(row['id']),
        'title': row.get('title') or '',
        'body': row.get('body') or '',
        'color': row.get('color') or 'sand',
        'tags': [str(t) for t in tags if str(t).strip()],
        'pinned': bool(row.get('pinned')),
        'position': int(row.get('position') or 0),
        'createdAt': row.get('created_at') or '',
        'updatedAt': row.get('updated_at') or '',
    }


def _payload(data: dict, partial: bool = False) -> dict:
    out = {}
    if not partial or 'title' in data:
        title = str(data.get('title') or '').strip()
        if not title:
            raise ValueError('Укажите заголовок')
        if len(title) > 120:
            raise ValueError('Заголовок не длиннее 120 символов')
        out['title'] = title
    if not partial or 'body' in data:
        body = str(data.get('body') or '').strip()
        if len(body) > 8000:
            raise ValueError('Текст не длиннее 8000 символов')
        out['body'] = body
    if not partial or 'color' in data:
        out['color'] = _color(data.get('color'))
    if not partial or 'tags' in data:
        out['tags'] = _tags(data.get('tags'))
    if not partial or 'pinned' in data:
        out['pinned'] = 1 if data.get('pinned') else 0
    return out


async def _list_notes() -> list:
    await _ensure_table()
    rows = await async_query_db(
        'SELECT * FROM admin_notes ORDER BY pinned DESC, position ASC, id DESC'
    )
    return [_note_row(row) for row in (rows or [])]


async def _next_position(pinned: int) -> int:
    row = await async_query_db(
        'SELECT MIN(position) AS p FROM admin_notes WHERE pinned = ?',
        (pinned,),
        one=True,
    )
    if not row or row.get('p') is None:
        return 0
    return int(row['p']) - 1


def attach_notes_routes(admin_bp_instance):
    @admin_bp_instance.route('/notes', methods=['GET'])
    async def notes_page():
        notes = []
        error = None
        try:
            notes = await _list_notes()
        except Exception as e:
            logger.error(f'[NOTES] page: {type(e).__name__}: {e}')
            error = 'Не удалось загрузить заметки'
        return await render_template('notes.html', notes=notes, error=error, colors=list(COLORS))

    @admin_bp_instance.route('/api/notes', methods=['POST'])
    async def notes_create():
        try:
            data = await request.get_json(force=True, silent=True) or {}
            fields = _payload(data)
            now = utc_now_iso()
            position = await _next_position(fields['pinned'])
            async with get_db_connection() as db:
                cursor = await db.execute(
                    '''INSERT INTO admin_notes
                       (title, body, color, tags, pinned, position, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                    (
                        fields['title'], fields['body'], fields['color'],
                        json.dumps(fields['tags'], ensure_ascii=False),
                        fields['pinned'], position, now, now,
                    ),
                )
                await db.commit()
                note_id = cursor.lastrowid
            row = await async_query_db('SELECT * FROM admin_notes WHERE id = ?', (note_id,), one=True)
            return jsonify({'ok': True, 'note': _note_row(row)})
        except ValueError as e:
            return jsonify({'ok': False, 'error': str(e)}), 400
        except Exception as e:
            logger.error(f'[NOTES] create: {type(e).__name__}: {e}')
            return jsonify({'ok': False, 'error': 'Не удалось сохранить заметку'}), 500

    @admin_bp_instance.route('/api/notes/reorder', methods=['POST'])
    async def notes_reorder():
        try:
            data = await request.get_json(force=True, silent=True) or {}
            pinned = 1 if data.get('pinned') else 0
            ids = []
            seen = set()
            for item in data.get('ids') or []:
                try:
                    nid = int(item)
                except (TypeError, ValueError):
                    return jsonify({'ok': False, 'error': 'Неверный порядок'}), 400
                if nid in seen:
                    continue
                seen.add(nid)
                ids.append(nid)
            if not ids:
                return jsonify({'ok': True})
            async with get_db_connection() as db:
                for index, nid in enumerate(ids):
                    await db.execute(
                        'UPDATE admin_notes SET position = ? WHERE id = ? AND pinned = ?',
                        (index, nid, pinned),
                    )
                await db.commit()
            return jsonify({'ok': True, 'notes': await _list_notes()})
        except Exception as e:
            logger.error(f'[NOTES] reorder: {type(e).__name__}: {e}')
            return jsonify({'ok': False, 'error': 'Не удалось сохранить порядок'}), 500

    @admin_bp_instance.route('/api/notes/<int:note_id>', methods=['PATCH', 'DELETE'])
    async def notes_mutate(note_id: int):
        try:
            await _ensure_table()
            current = await async_query_db(
                'SELECT * FROM admin_notes WHERE id = ?', (note_id,), one=True,
            )
            if not current:
                return jsonify({'ok': False, 'error': 'Заметка не найдена'}), 404
            if request.method == 'DELETE':
                await async_execute_db('DELETE FROM admin_notes WHERE id = ?', (note_id,))
                return jsonify({'ok': True})
            data = await request.get_json(force=True, silent=True) or {}
            fields = _payload(data)
            now = utc_now_iso()
            pinned = fields['pinned']
            position = int(current.get('position') or 0)
            if pinned != int(current.get('pinned') or 0):
                position = await _next_position(pinned)
            await async_execute_db(
                '''UPDATE admin_notes
                   SET title = ?, body = ?, color = ?, tags = ?, pinned = ?, position = ?, updated_at = ?
                   WHERE id = ?''',
                (
                    fields['title'], fields['body'], fields['color'],
                    json.dumps(fields['tags'], ensure_ascii=False),
                    pinned, position, now, note_id,
                ),
            )
            row = await async_query_db('SELECT * FROM admin_notes WHERE id = ?', (note_id,), one=True)
            return jsonify({'ok': True, 'note': _note_row(row)})
        except ValueError as e:
            return jsonify({'ok': False, 'error': str(e)}), 400
        except Exception as e:
            logger.error(f'[NOTES] mutate: {type(e).__name__}: {e}')
            return jsonify({'ok': False, 'error': 'Не удалось сохранить заметку'}), 500
