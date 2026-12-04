import asyncio
import hashlib
import html
import json
import logging
import mimetypes
import os
import re
import time
from datetime import datetime

from quart import render_template, request, redirect, url_for, flash, current_app, jsonify, session, abort
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile

from app_config import app_conf
from src.telegram_bot_factory import make_aiogram_bot

from web_admin.async_db import async_execute_db, async_query_db, async_get_db_setting
from web_admin.core.admin_action_log import log_admin_action
from tg_sender import async_get_bot_token
from button_helpers import btn

logger = logging.getLogger(__name__)

# ─── Константы для медиа-аттачей рассылок ─────────────────────────────────────
# kind ∈ {'photo', 'animation', 'video'}
MEDIA_LIMITS = {
    'photo':     10 * 1024 * 1024,   # 10 МБ
    'animation': 50 * 1024 * 1024,   # 50 МБ
    'video':     50 * 1024 * 1024,   # 50 МБ
}
ALLOWED_EXT = {
    # ext.lower() → kind
    'jpg':  'photo', 'jpeg': 'photo', 'png': 'photo', 'webp': 'photo',
    'gif':  'animation',
    'mp4':  'video', 'mov': 'video', 'm4v': 'video',
}
# Caption Telegram: 1024 символа
TG_CAPTION_LIMIT = 1024

NEWS_TEXT_VARS = (
    ('user_id', 'ID клиента'),
    ('partner_code', 'Партнёрский код'),
    ('uuid', 'UUID подписки'),
)


def _news_text_has_vars(text: str) -> bool:
    raw = text or ''
    return '{user_id}' in raw or '{partner_code}' in raw or '{uuid}' in raw


def _render_news_text(template: str, *, user_id, partner_code: str = '', uuid: str = '') -> str:
    uid = str(user_id)
    code = html.escape(str(partner_code or ''), quote=False)
    xuuid = html.escape(str(uuid or ''), quote=False)
    return (
        (template or '')
        .replace('{user_id}', uid)
        .replace('{partner_code}', code)
        .replace('{uuid}', xuuid)
    )


async def _load_news_partner_codes(user_ids: list) -> dict[int, str]:
    vars_by_uid = await _load_news_user_vars(user_ids)
    return {uid: (row.get('partner_code') or '') for uid, row in vars_by_uid.items()}


async def _load_news_user_vars(user_ids: list) -> dict[int, dict[str, str]]:
    out: dict[int, dict[str, str]] = {}
    ids: list[int] = []
    for raw in user_ids:
        try:
            ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    if not ids:
        return out
    chunk_size = 400
    for i in range(0, len(ids), chunk_size):
        chunk = ids[i:i + chunk_size]
        placeholders = ','.join('?' * len(chunk))
        try:
            rows = await async_query_db(
                f"SELECT telegram_id, partner_ref_code, xui_client_uuid FROM users WHERE telegram_id IN ({placeholders})",
                tuple(chunk),
            )
        except Exception as e:
            logger.warning(f"[NEWS] Не удалось загрузить переменные рассылки: {e}")
            return out
        for row in rows or []:
            try:
                tid = int(row['telegram_id'])
            except (TypeError, ValueError, KeyError):
                continue
            out[tid] = {
                'partner_code': str(row.get('partner_ref_code') or '').strip(),
                'uuid': str(row.get('xui_client_uuid') or '').strip(),
            }
    return out


def _detect_kind(filename: str, content_type: str = '') -> str | None:
    """Определяет тип медиа по расширению и content-type. Возвращает kind или None."""
    ext = (os.path.splitext(filename or '')[1] or '').lower().lstrip('.')
    if ext in ALLOWED_EXT:
        return ALLOWED_EXT[ext]
    # Fallback по content_type
    ct = (content_type or '').lower()
    if ct == 'image/gif':
        return 'animation'
    if ct.startswith('image/'):
        return 'photo'
    if ct.startswith('video/'):
        return 'video'
    return None


def _sanitize_filename(name: str, max_len: int = 80) -> str:
    """Безопасное имя файла: только латиница, цифры, _-., с обрезанием по длине."""
    base = os.path.basename(name or '').strip()
    base = re.sub(r'[^A-Za-z0-9._-]+', '_', base)
    base = re.sub(r'_{2,}', '_', base).strip('._-') or 'file'
    if len(base) > max_len:
        # сохраняем расширение
        root, ext = os.path.splitext(base)
        ext = ext[:10]
        root = root[: max(1, max_len - len(ext))]
        base = root + ext
    return base


def _build_preview_url(rel_path: str) -> str:
    """Собирает URL превью под admin_secret_path."""
    if not rel_path:
        return ''
    secret = current_app.config.get('ADMIN_SECRET_PATH', '').strip('/')
    safe = (rel_path or '').replace('\\', '/').lstrip('/')
    if secret:
        return f"/{secret}/news_media/{safe}"
    return f"/news_media/{safe}"


async def _get_admin_ids_list() -> list[int]:
    """Возвращает список Telegram-ID администраторов (для отправки служебных аплоадов)."""
    try:
        row = await async_query_db("SELECT value FROM settings WHERE key = 'admin_ids'", (), one=True)
        raw = (row['value'] if row and row.get('value') else '').strip()
    except Exception:
        raw = ''
    ids: list[int] = []
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                for v in parsed:
                    try:
                        ids.append(int(v))
                    except Exception:
                        continue
        except Exception:
            for chunk in raw.split(','):
                s = chunk.strip()
                if s.isdigit() or (s.startswith('-') and s[1:].isdigit()):
                    try:
                        ids.append(int(s))
                    except Exception:
                        continue
    if not ids:
        try:
            row = await async_query_db(
                "SELECT admin_telegram_id FROM backup_settings LIMIT 1", (), one=True
            )
            v = (row.get('admin_telegram_id') or '').strip() if row else ''
            if v.isdigit():
                ids.append(int(v))
        except Exception:
            pass
    return ids


def attach_news_routes(admin_bp_instance, query_db_func, execute_db_func):

    async def _ensure_news_template_columns():
        """Добавляет недостающие колонки в news_templates (не падает на уже существующих)
        и создаёт таблицу дедупликации news_media_uploads."""
        try:
            cols = await async_query_db("PRAGMA table_info(news_templates)")
            col_names = [c['name'] for c in cols] if cols else []
            for col, ddl in [
                ('custom_btn_text',   "ALTER TABLE news_templates ADD COLUMN custom_btn_text TEXT"),
                ('custom_btn_url',    "ALTER TABLE news_templates ADD COLUMN custom_btn_url TEXT"),
                ('updated_at',        "ALTER TABLE news_templates ADD COLUMN updated_at TEXT"),
                ('media_kind',        "ALTER TABLE news_templates ADD COLUMN media_kind TEXT"),
                ('media_file_id',     "ALTER TABLE news_templates ADD COLUMN media_file_id TEXT"),
                ('media_local_path',  "ALTER TABLE news_templates ADD COLUMN media_local_path TEXT"),
                ('media_meta_json',   "ALTER TABLE news_templates ADD COLUMN media_meta_json TEXT"),
            ]:
                if col not in col_names:
                    try:
                        await async_execute_db(ddl, ())
                    except Exception:
                        pass
        except Exception:
            pass
        # Таблица дедупа загруженных медиа: hash → file_id
        try:
            await async_execute_db(
                "CREATE TABLE IF NOT EXISTS news_media_uploads ("
                "  hash TEXT PRIMARY KEY,"
                "  kind TEXT NOT NULL,"
                "  file_id TEXT NOT NULL,"
                "  local_path TEXT,"
                "  size INTEGER,"
                "  width INTEGER,"
                "  height INTEGER,"
                "  duration INTEGER,"
                "  original_name TEXT,"
                "  mime_type TEXT,"
                "  uploaded_by TEXT,"
                "  created_at TEXT"
                ")", ()
            )
        except Exception:
            pass

    @admin_bp_instance.route('/news_templates')
    async def news_templates_list():
        await _ensure_news_template_columns()
        templates = await async_query_db(
            "SELECT id, title, body, "
            "COALESCE(custom_btn_text,'') as custom_btn_text, "
            "COALESCE(custom_btn_url,'')  as custom_btn_url, "
            "COALESCE(media_kind,'') as media_kind, "
            "COALESCE(media_file_id,'') as media_file_id, "
            "COALESCE(media_local_path,'') as media_local_path, "
            "COALESCE(media_meta_json,'') as media_meta_json, "
            "created_at, COALESCE(updated_at,'') as updated_at "
            "FROM news_templates ORDER BY id DESC"
        )
        # Добавляем preview_url для UI
        out = []
        for t in (templates or []):
            d = dict(t)
            d['media_preview_url'] = _build_preview_url(d.get('media_local_path') or '') if d.get('media_kind') else ''
            out.append(d)
        return await render_template('news_templates_list.html', templates=out)

    # ─── Upload endpoint для медиа-аттачей ─────────────────────────────────
    @admin_bp_instance.route('/api/news/upload-media', methods=['POST'])
    async def news_upload_media():
        """Принимает multipart-файл, валидирует, сохраняет на диск, шлёт первому
        живому админу через бота для получения file_id, дедуплицирует по SHA-256."""
        # Только админ; модератор и неавторизованный — нет
        if not session.get('admin_user_id'):
            return jsonify({'error': 'Не авторизован.'}), 401
        if session.get('admin_role') == 'moderator':
            return jsonify({'error': 'Недостаточно прав. Загрузка медиа доступна только администратору.'}), 403

        await _ensure_news_template_columns()

        try:
            files = await request.files
        except Exception as e:
            return jsonify({'error': f'Не удалось прочитать форму: {e}'}), 400
        f = files.get('file')
        if not f:
            return jsonify({'error': 'Файл не получен (поле "file").'}), 400

        filename = f.filename or 'upload.bin'
        content_type = f.content_type or mimetypes.guess_type(filename)[0] or ''
        kind = _detect_kind(filename, content_type)
        if not kind:
            return jsonify({'error': 'Неподдерживаемый формат. Доступно: JPG/PNG/WEBP/GIF/MP4/MOV.'}), 400

        # Чтение файла (FileStorage.read() — sync; гоним в executor для крупных файлов)
        try:
            data = await asyncio.to_thread(f.read)
        except Exception as e:
            return jsonify({'error': f'Не удалось прочитать файл: {e}'}), 400
        size = len(data) if data else 0
        if size == 0:
            return jsonify({'error': 'Файл пуст.'}), 400
        limit = MEDIA_LIMITS[kind]
        if size > limit:
            return jsonify({
                'error': f'Файл слишком большой: {size/1024/1024:.1f} МБ. Лимит для {kind}: {limit/1024/1024:.0f} МБ.'
            }), 400

        # Хэш для дедупликации
        file_hash = await asyncio.to_thread(lambda: hashlib.sha256(data).hexdigest())

        # Если такой файл уже загружали — возвращаем file_id из кеша
        try:
            existing = await async_query_db(
                "SELECT * FROM news_media_uploads WHERE hash = ?", (file_hash,), one=True
            )
        except Exception:
            existing = None
        if existing:
            ex = dict(existing)
            local_rel = ex.get('local_path') or ''
            # Файл может быть удалён с диска — превью просто не будет
            return jsonify({
                'success': True,
                'cached': True,
                'kind': ex.get('kind'),
                'file_id': ex.get('file_id'),
                'preview_url': _build_preview_url(local_rel) if local_rel else '',
                'size': ex.get('size'),
                'width': ex.get('width'),
                'height': ex.get('height'),
                'duration': ex.get('duration'),
                'original_name': ex.get('original_name') or filename,
            })

        # Сохраняем на диск
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        yyyy_mm = datetime.now().strftime('%Y-%m')
        base_dir = os.path.join(project_root, 'media', 'news', 'uploads', yyyy_mm)
        try:
            os.makedirs(base_dir, exist_ok=True)
        except Exception as e:
            return jsonify({'error': f'Не удалось создать папку: {e}'}), 500

        safe_name = _sanitize_filename(filename)
        ts = int(time.time() * 1000)
        final_name = f"{ts}_{safe_name}"
        local_path = os.path.join(base_dir, final_name)
        rel_path = (yyyy_mm + '/' + final_name).replace('\\', '/')

        try:
            def _write():
                with open(local_path, 'wb') as out:
                    out.write(data)
            await asyncio.to_thread(_write)
        except Exception as e:
            return jsonify({'error': f'Не удалось записать файл: {e}'}), 500

        # Получаем список админов и токен бота
        admin_ids = await _get_admin_ids_list()
        if not admin_ids:
            try: os.remove(local_path)
            except Exception: pass
            return jsonify({
                'error': 'Не настроены администраторы (admin_ids). Невозможно зарегистрировать файл в Telegram.'
            }), 503

        bot_token = await async_get_bot_token()
        if not bot_token:
            try: os.remove(local_path)
            except Exception: pass
            return jsonify({'error': 'Bot token не найден.'}), 503

        proxy_url = (app_conf.get('telegram_proxy_url') or '').strip() or None
        bot = make_aiogram_bot(bot_token, proxy_url)
        file_id = None
        width = height = duration = None
        last_err = None
        try:
            uploader = session.get('admin_user_id') or '?'
            caption = (
                "🗂 Загрузка медиа для рассылки\n"
                f"Тип: {kind}\n"
                f"Размер: {size/1024/1024:.2f} МБ\n"
                f"Файл: {safe_name}\n"
                f"Загрузил: {uploader}"
            )
            for adm in admin_ids:
                try:
                    fs = FSInputFile(local_path)
                    if kind == 'photo':
                        msg = await bot.send_photo(adm, fs, caption=caption)
                        if msg and msg.photo:
                            ph = msg.photo[-1]
                            file_id = ph.file_id
                            width, height = ph.width, ph.height
                    elif kind == 'animation':
                        msg = await bot.send_animation(adm, fs, caption=caption)
                        if msg and msg.animation:
                            file_id = msg.animation.file_id
                            width, height = msg.animation.width, msg.animation.height
                            duration = msg.animation.duration
                    elif kind == 'video':
                        msg = await bot.send_video(adm, fs, caption=caption)
                        if msg and msg.video:
                            file_id = msg.video.file_id
                            width, height = msg.video.width, msg.video.height
                            duration = msg.video.duration
                    if file_id:
                        logger.info(f"[NEWS_MEDIA] file_id получен через админа {adm}: {file_id[:32]}…")
                        break
                except Exception as e:
                    last_err = e
                    logger.warning(f"[NEWS_MEDIA] Не удалось отправить админу {adm}: {e}")
                    continue
        finally:
            try:
                await bot.session.close()
            except Exception:
                pass

        if not file_id:
            try: os.remove(local_path)
            except Exception: pass
            return jsonify({
                'error': ('Не удалось зарегистрировать файл в Telegram. '
                          'Возможно, бот заблокирован у всех администраторов — '
                          'разблокируйте бота в Telegram и попробуйте снова.'),
                'detail': (str(last_err)[:300] if last_err else None)
            }), 502

        # Кешируем
        try:
            await async_execute_db(
                "INSERT INTO news_media_uploads "
                "(hash, kind, file_id, local_path, size, width, height, duration, original_name, mime_type, uploaded_by, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (file_hash, kind, file_id, rel_path, size, width, height, duration,
                 filename, content_type, str(session.get('admin_user_id') or ''),
                 datetime.now().isoformat())
            )
        except Exception as e:
            logger.warning(f"[NEWS_MEDIA] Не удалось записать в news_media_uploads: {e}")

        return jsonify({
            'success': True,
            'cached': False,
            'kind': kind,
            'file_id': file_id,
            'preview_url': _build_preview_url(rel_path),
            'size': size,
            'width': width,
            'height': height,
            'duration': duration,
            'original_name': filename,
        })

    def _validate_news_form(title: str, body: str, custom_btn_text: str, custom_btn_url: str):
        """Возвращает None если ок, иначе текст ошибки.
        Непарные значения кнопки (только текст или только URL) не считаются ошибкой —
        они просто не сформируют кнопку при отправке (см. send_news)."""
        if not title:
            return 'Введите название шаблона.'
        if not body:
            return 'Введите текст шаблона.'
        if len(body) > 4096:
            return f'Текст слишком длинный: {len(body)} символов (Telegram лимит — 4096).'
        if custom_btn_url and not (custom_btn_url.startswith('http://') or custom_btn_url.startswith('https://')):
            return 'Ссылка для кнопки должна начинаться с http:// или https://'
        return None

    def _read_media_fields(form):
        """Собирает media из form. Возвращает (kind, file_id, local_path, meta_json) — все или Nones."""
        kind = (form.get('media_kind') or '').strip().lower() or None
        if kind not in ('photo', 'animation', 'video'):
            return None, None, None, None
        file_id = (form.get('media_file_id') or '').strip() or None
        local_path = (form.get('media_local_path') or '').strip() or None
        meta = (form.get('media_meta_json') or '').strip() or None
        if not file_id:
            return None, None, None, None
        # Лёгкая валидация JSON, чтобы не пихать мусор
        if meta:
            try:
                json.loads(meta)
            except Exception:
                meta = None
        return kind, file_id, local_path, meta

    @admin_bp_instance.route('/news_templates/add', methods=['GET', 'POST'])
    async def news_template_add():
        await _ensure_news_template_columns()
        if request.method == 'POST':
            form = await request.form
            title = (form.get('title') or '').strip()
            body = (form.get('body') or '').strip()
            custom_btn_text = (form.get('custom_btn_text') or '').strip()
            custom_btn_url = (form.get('custom_btn_url') or '').strip()
            err = _validate_news_form(title, body, custom_btn_text, custom_btn_url)
            if err:
                await flash(err, 'danger')
                return redirect(url_for('admin.news_template_add'))
            m_kind, m_fid, m_path, m_meta = _read_media_fields(form)
            now = datetime.now().isoformat()
            await async_execute_db(
                "INSERT INTO news_templates "
                "(title, body, custom_btn_text, custom_btn_url, "
                " media_kind, media_file_id, media_local_path, media_meta_json, "
                " created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (title, body, custom_btn_text, custom_btn_url,
                 m_kind, m_fid, m_path, m_meta, now, now)
            )
            await flash('Шаблон создан.', 'success')
            return redirect(url_for('admin.news_templates_list'))
        return await render_template('news_template_form.html', template=None, action='add', build_preview_url=_build_preview_url)

    @admin_bp_instance.route('/news_templates/edit/<int:template_id>', methods=['GET', 'POST'])
    async def news_template_edit(template_id):
        await _ensure_news_template_columns()
        template = await async_query_db("SELECT * FROM news_templates WHERE id = ?", (template_id,), one=True)
        if not template:
            abort(404)
        if request.method == 'POST':
            form = await request.form
            title = (form.get('title') or '').strip()
            body = (form.get('body') or '').strip()
            custom_btn_text = (form.get('custom_btn_text') or '').strip()
            custom_btn_url = (form.get('custom_btn_url') or '').strip()
            err = _validate_news_form(title, body, custom_btn_text, custom_btn_url)
            if err:
                await flash(err, 'danger')
                return redirect(url_for('admin.news_template_edit', template_id=template_id))
            m_kind, m_fid, m_path, m_meta = _read_media_fields(form)
            await async_execute_db(
                "UPDATE news_templates SET "
                "  title = ?, body = ?, custom_btn_text = ?, custom_btn_url = ?, "
                "  media_kind = ?, media_file_id = ?, media_local_path = ?, media_meta_json = ?, "
                "  updated_at = ? "
                "WHERE id = ?",
                (title, body, custom_btn_text, custom_btn_url,
                 m_kind, m_fid, m_path, m_meta,
                 datetime.now().isoformat(), template_id)
            )
            await flash('Шаблон сохранён.', 'success')
            return redirect(url_for('admin.news_templates_list'))
        template = dict(template)
        return await render_template('news_template_form.html', template=template, action='edit', build_preview_url=_build_preview_url)

    @admin_bp_instance.route('/news_templates/delete/<int:template_id>', methods=['POST'])
    async def news_template_delete(template_id):
        template = await async_query_db("SELECT * FROM news_templates WHERE id = ?", (template_id,), one=True)
        if not template:
            abort(404)
        await async_execute_db("DELETE FROM news_templates WHERE id = ?", (template_id,))
        # AJAX → JSON; обычный submit → flash + redirect
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': True})
        await flash('Шаблон удалён.', 'success')
        return redirect(url_for('admin.news_templates_list'))

    @admin_bp_instance.route('/news_templates/duplicate/<int:template_id>', methods=['POST'])
    async def news_template_duplicate(template_id):
        await _ensure_news_template_columns()
        template = await async_query_db("SELECT * FROM news_templates WHERE id = ?", (template_id,), one=True)
        if not template:
            abort(404)
        t = dict(template)
        # Делаем уникальное имя: «<original> (копия)», «<original> (копия 2)», ...
        base_title = (t.get('title') or '').strip() or 'Шаблон'
        new_title = f"{base_title} (копия)"
        existing = await async_query_db(
            "SELECT title FROM news_templates WHERE title LIKE ?",
            (f"{base_title} (копия%",)
        )
        existing_titles = {row['title'] for row in (existing or [])}
        if new_title in existing_titles:
            n = 2
            while f"{base_title} (копия {n})" in existing_titles:
                n += 1
            new_title = f"{base_title} (копия {n})"
        now = datetime.now().isoformat()
        await async_execute_db(
            "INSERT INTO news_templates "
            "(title, body, custom_btn_text, custom_btn_url, "
            " media_kind, media_file_id, media_local_path, media_meta_json, "
            " created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (new_title, t.get('body') or '', t.get('custom_btn_text') or '',
             t.get('custom_btn_url') or '',
             t.get('media_kind') or None, t.get('media_file_id') or None,
             t.get('media_local_path') or None, t.get('media_meta_json') or None,
             now, now)
        )
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': True, 'title': new_title})
        await flash(f'Шаблон продублирован как «{new_title}».', 'success')
        return redirect(url_for('admin.news_templates_list'))

    @admin_bp_instance.route('/send_news', methods=['POST'])
    async def send_news():
        # Модератор не может отправлять рассылки
        if session.get('admin_role') == 'moderator':
            is_ajax = (request.content_type and 'application/json' in request.content_type) or \
                      (request.headers.get('X-Requested-With') == 'XMLHttpRequest')
            if is_ajax:
                return jsonify({'error': 'Недостаточно прав. Отправка рассылок доступна только администратору.'}), 403
            await flash('Недостаточно прав. Отправка рассылок доступна только администратору.', 'danger')
            return redirect(url_for('admin.news_templates_list'))

        # Определяем, это AJAX запрос или нет
        is_ajax = (request.content_type and 'application/json' in request.content_type) or \
                  (request.headers.get('X-Requested-With') == 'XMLHttpRequest')
        
        # Поддержка как JSON (для AJAX), так и form-data (для обратной совместимости)
        media_kind = None
        media_file_id = None
        try:
            if request.content_type and 'application/json' in request.content_type:
                data = await request.get_json()
                user_ids = list(set(data.get('user_ids', [])))
                news_text = (data.get('news_text', '') or '').strip()
                add_renew_btn = data.get('add_renew_btn', False)
                add_free_renew_btn = data.get('add_free_renew_btn', False)
                add_referral_btn = data.get('add_referral_btn', False)
                add_partner_btn = data.get('add_partner_btn', False)
                send_ins_video = data.get('send_ins_video', False)
                add_website_btn = data.get('add_website_btn', False)
                add_devices_btn = data.get('add_devices_btn', False)
                add_device_upgrade_btn = data.get('add_device_upgrade_btn', False)
                add_traffic_renewal_btn = data.get('add_traffic_renewal_btn', False)
                add_promo_btn = data.get('add_promo_btn', False)
                custom_btn_text = (data.get('custom_btn_text', '') or '').strip()
                custom_btn_url = (data.get('custom_btn_url', '') or '').strip()
                _media = data.get('media') or {}
                if isinstance(_media, dict):
                    mk = (_media.get('kind') or '').strip().lower()
                    mfid = (_media.get('file_id') or '').strip()
                    if mk in ('photo', 'animation', 'video') and mfid:
                        media_kind, media_file_id = mk, mfid
            else:
                form = await request.form
                user_ids = list(set(form.getlist('user_ids')))
                news_text = (form.get('news_text', '') or '').strip()
                # Чекбоксы приходят только если отмечены
                add_renew_btn = 'add_renew_btn' in form
                add_free_renew_btn = 'add_free_renew_btn' in form
                add_referral_btn = 'add_referral_btn' in form
                add_partner_btn = form.get('add_partner_btn') == '1'
                send_ins_video = 'send_ins_video' in form
                add_website_btn = 'add_website_btn' in form
                add_devices_btn = 'add_devices_btn' in form
                add_device_upgrade_btn = 'add_device_upgrade_btn' in form
                add_traffic_renewal_btn = form.get('add_traffic_renewal_btn') == '1'
                add_promo_btn = form.get('add_promo_btn') == '1'
                custom_btn_text = (form.get('custom_btn_text', '') or '').strip()
                custom_btn_url = (form.get('custom_btn_url', '') or '').strip()
                mk = (form.get('media_kind') or '').strip().lower()
                mfid = (form.get('media_file_id') or '').strip()
                if mk in ('photo', 'animation', 'video') and mfid:
                    media_kind, media_file_id = mk, mfid
        except Exception as parse_err:
            # Fallback на form-data
            try:
                form = await request.form
                user_ids = list(set(form.getlist('user_ids')))
                news_text = (form.get('news_text', '') or '').strip()
                add_renew_btn = 'add_renew_btn' in form
                add_free_renew_btn = 'add_free_renew_btn' in form
                add_referral_btn = 'add_referral_btn' in form
                add_partner_btn = form.get('add_partner_btn') == '1'
                send_ins_video = 'send_ins_video' in form
                add_website_btn = 'add_website_btn' in form
                add_devices_btn = 'add_devices_btn' in form
                add_device_upgrade_btn = 'add_device_upgrade_btn' in form
                add_traffic_renewal_btn = form.get('add_traffic_renewal_btn') == '1'
                add_promo_btn = form.get('add_promo_btn') == '1'
                custom_btn_text = (form.get('custom_btn_text', '') or '').strip()
                custom_btn_url = (form.get('custom_btn_url', '') or '').strip()
                mk = (form.get('media_kind') or '').strip().lower()
                mfid = (form.get('media_file_id') or '').strip()
                if mk in ('photo', 'animation', 'video') and mfid:
                    media_kind, media_file_id = mk, mfid
            except Exception as e:
                # Если и это не сработало, возвращаем ошибку
                if is_ajax:
                    return jsonify({'error': f'Ошибка при обработке запроса: {str(e)}'}), 400
                await flash(f'Ошибка при обработке запроса: {e}', 'danger')
                return redirect(url_for('admin.users_list'))
        
        logger.info(f"[NEWS] Параметры: add_renew_btn={add_renew_btn}, add_free_renew_btn={add_free_renew_btn}, add_referral_btn={add_referral_btn}, add_website_btn={add_website_btn}, add_devices_btn={add_devices_btn}, add_device_upgrade_btn={add_device_upgrade_btn}")
        if media_file_id:
            logger.info(f"[NEWS] Медиа-аттач: kind={media_kind}, file_id={(media_file_id[:32] + '…') if media_file_id else '-'}, "
                        f"caption_inline={'yes' if len(news_text) <= TG_CAPTION_LIMIT else 'no (text>1024, отдельным сообщением)'}")

        if not user_ids or not news_text:
            # Если это AJAX запрос, возвращаем JSON
            if is_ajax:
                return jsonify({'error': 'Выберите хотя бы одного пользователя и введите текст новости.'}), 400
            await flash('Выберите хотя бы одного пользователя и введите текст новости.', 'danger')
            return redirect(url_for('admin.users_list'))
        
        try:
            from web_admin.core.news_broadcast import create_news_task

            task_id = await create_news_task(
                user_ids=user_ids,
                news_text=news_text,
                add_renew_btn=add_renew_btn,
                add_free_renew_btn=add_free_renew_btn,
                add_referral_btn=add_referral_btn,
                add_partner_btn=add_partner_btn,
                send_ins_video=send_ins_video,
                add_website_btn=add_website_btn,
                add_devices_btn=add_devices_btn,
                add_device_upgrade_btn=add_device_upgrade_btn,
                add_traffic_renewal_btn=add_traffic_renewal_btn,
                add_promo_btn=add_promo_btn,
                custom_btn_text=custom_btn_text,
                custom_btn_url=custom_btn_url,
                media_kind=media_kind,
                media_file_id=media_file_id,
            )

            await log_admin_action(
                action_type='send_news',
                target_type='broadcast',
                target_id=task_id,
                summary=f'Рассылка {len(user_ids)} пользователям',
                details={
                    'task_id': task_id,
                    'recipient_count': len(user_ids),
                    'text_preview': news_text[:300],
                    'add_renew_btn': add_renew_btn,
                    'add_free_renew_btn': add_free_renew_btn,
                },
                success=True,
            )

            if is_ajax:
                return jsonify({'success': True, 'task_id': task_id, 'user_count': len(user_ids)}), 200
            await flash(f'Отправка новости {len(user_ids)} пользователям запущена. ID задачи: {task_id}', 'info')
            return redirect(url_for('admin.users_list'))

        except Exception as e:
            logger.error(f"[NEWS] Ошибка при создании задачи отправки новости: {e}", exc_info=True)
            if is_ajax:
                return jsonify({'error': f'Ошибка при создании задачи отправки новости: {str(e)}'}), 500
            await flash(f'Ошибка при создании задачи отправки новости: {e}', 'danger')
            return redirect(url_for('admin.users_list'))


