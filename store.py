"""
Ядро collibri-notes: заметки из чатов, поиск, команды, сводка через модель.

Только стандартная библиотека (sqlite3 из неё же). Шина передаётся колбэками:
  api.call(key, path, method=..., body=..., timeout=...) -> Response
  api.retro_chat(messages, model=None) -> dict (message первого choice)
  api.llm_ready -> bool (настроена ли модель)

Пути считаются от data_dir, а не от рабочего каталога.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

MODULE_ROOT = Path(__file__).resolve().parent

# Ограничения транспортов: Telegram режет на 4096, Discord — на 2000.
# Режет потребитель (этот модуль), а не транспорт.
TG_LIMIT = 4096
DS_LIMIT = 2000
# Сколько ключей дедупликации держим в state.json.
SEEN_MAX = 500
# Сколько последних заметок берём в сводку без явного лимита.
SUMMARY_DEFAULT = 20
# Какой кусок текста заметки показываем в списке в чате.
LIST_TEXT_LIMIT = 300
# Максимальная длина текста заметки.
MAX_NOTE_TEXT = 20000
# Лимит текста, попадающего в промпт сводки одной заметки.
SUMMARY_NOTE_CHARS = 500

DEFAULT_SETTINGS = {
    "prefix": "!note ",
    "search_limit": 10,
    "summary_limit": SUMMARY_DEFAULT,
    "enabled": True,
}

# Тег: # + латиница/кириллица/цифры/подчёркивание. Не ловим «##» и «a#b».
TAG_RE = re.compile(r"(?<![\w#])#([\w]+)", re.UNICODE)


class ModelNotConfigured(RuntimeError):
    """Модель недоступна: не задан AI_API_KEY."""


def extract_tags(text: str) -> list[str]:
    """Теги вида #тег из текста: в нижнем регистре, без дублей, по порядку."""
    tags: list[str] = []
    for match in TAG_RE.finditer(str(text or "")):
        tag = match.group(1).strip("_").lower()
        if tag and tag not in tags:
            tags.append(tag)
    return tags


def normalize_tags(tags) -> list[str]:
    """Приводит явный список тегов к нижнему регистру, без # и дублей."""
    result: list[str] = []
    if isinstance(tags, str):
        tags = tags.replace(",", " ").split()
    if not isinstance(tags, (list, tuple)):
        return result
    for item in tags:
        tag = str(item or "").strip().lstrip("#").lower()
        if tag and tag not in result:
            result.append(tag)
    return result


def split_text(text: str, limit: int) -> list[str]:
    """Режет текст на куски не длиннее limit по границе абзаца/строки/пробела."""
    text = str(text or "")
    if not text:
        return []
    if limit <= 0:
        return [text]
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = window.rfind("\n")
        if cut <= 0:
            cut = window.rfind(" ")
        if cut <= 0:
            cut = limit
        chunk = rest[:cut].rstrip()
        if chunk:
            chunks.append(chunk)
        rest = rest[cut:].lstrip("\n ")
    if rest.strip():
        chunks.append(rest.strip())
    return chunks


def format_date(ts) -> str:
    """Дата заметки для списка в чате: «2026-01-31 12:40»."""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError, OSError):
        return "?"


class StateFile:
    """Курсор шины и ключи дедупликации: переживают перезапуск модуля."""

    def __init__(self, path, log=None, seen_limit: int = SEEN_MAX) -> None:
        self._path = Path(path)
        self._log = log or (lambda message: None)
        self._seen_limit = max(1, int(seen_limit))
        self._lock = threading.Lock()
        self._cursor = 0
        self._seen: list[str] = []
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            self._log(f"state.json повреждён ({error}); начинаю с пустого курсора")
            return
        if not isinstance(raw, dict):
            return
        try:
            self._cursor = int(raw.get("cursor") or 0)
        except (TypeError, ValueError):
            self._cursor = 0
        seen = raw.get("seen")
        if isinstance(seen, list):
            self._seen = [str(item) for item in seen][-self._seen_limit:]

    def _save_locked(self) -> None:
        payload = {"cursor": self._cursor, "seen": self._seen[-self._seen_limit:]}
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as error:
            self._log(f"не удалось сохранить state.json: {error}")

    @property
    def cursor(self) -> int:
        with self._lock:
            return self._cursor

    def set_cursor(self, value: int) -> None:
        with self._lock:
            try:
                value = int(value)
            except (TypeError, ValueError):
                return
            if value == self._cursor:
                return
            self._cursor = value
            self._save_locked()

    def seen_add(self, key: str) -> bool:
        """True — ключ новый (и записан), False — уже был."""
        if not key:
            return True
        with self._lock:
            if key in self._seen:
                return False
            self._seen.append(key)
            if len(self._seen) > self._seen_limit:
                self._seen = self._seen[-self._seen_limit:]
            self._save_locked()
            return True


class Notes:
    """Заметки: приём сообщений из чатов, команды, поиск, сводка."""

    def __init__(self, data_dir=None, api=None, db_path=None, log=None,
                 now=None, sleep=None, state=None) -> None:
        self._dir = Path(data_dir or (MODULE_ROOT / "data"))
        self._dir.mkdir(parents=True, exist_ok=True)
        self._db_path = Path(db_path or os.getenv("NOTES_DB_PATH") or (self._dir / "notes.db"))
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._settings_path = self._dir / "settings.json"
        self._api = api
        self._log = log or (lambda message: None)
        self._now = now or (lambda: time.time())
        self._sleep = sleep or (lambda seconds: time.sleep(seconds))
        self._lock = threading.RLock()
        self._state = state or StateFile(self._dir / "state.json", log=self._log)
        self._settings = json.loads(json.dumps(DEFAULT_SETTINGS))
        self._stats = {
            "messages": 0, "notes_created": 0, "searches": 0, "commands": 0,
            "duplicates": 0, "errors": 0, "ignored": 0, "replies": 0,
            "deleted": 0, "summaries": 0, "last_error": None,
        }
        self._load_settings()
        self._init_db()

    @property
    def state(self) -> StateFile:
        """Курсор шины и ключи дедупликации (data/state.json)."""
        return self._state

    # ---------- хранение настроек ----------

    def _load_settings(self) -> None:
        if not self._settings_path.exists():
            return
        try:
            raw = json.loads(self._settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            self._log(f"settings.json повреждён ({error}); беру умолчания")
            return
        if isinstance(raw, dict):
            try:
                self._merge_settings(raw)
            except ValueError as error:
                self._log(f"settings.json: {error}; беру умолчания")
                self._settings = json.loads(json.dumps(DEFAULT_SETTINGS))

    def _merge_settings(self, patch: dict) -> None:
        merged = json.loads(json.dumps(self._settings))
        for key, value in (patch or {}).items():
            if key == "prefix":
                if not isinstance(value, str):
                    raise ValueError("prefix должен быть строкой")
                if not value.strip():
                    raise ValueError("prefix не может быть пустым")
                if len(value) > 32:
                    raise ValueError("prefix длиннее 32 символов")
                # Хвостовой пробел значим («!note »), храним как задано.
                merged["prefix"] = value
            elif key in ("search_limit", "summary_limit"):
                if isinstance(value, bool) or not isinstance(value, (int, str)):
                    raise ValueError(f"{key} должен быть числом")
                number = int(value)
                low, high = (1, 50) if key == "search_limit" else (1, 100)
                if not low <= number <= high:
                    raise ValueError(f"{key}: допустимо {low}–{high}")
                merged[key] = number
            elif key == "enabled":
                merged["enabled"] = bool(value)
        self._settings = merged

    def _save_settings_locked(self) -> None:
        tmp = self._settings_path.with_name(self._settings_path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(self._settings, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self._settings_path)
        except OSError as error:
            self._log(f"не удалось сохранить settings.json: {error}")

    def get_settings(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self._settings))

    def patch_settings(self, patch: dict) -> dict:
        if not isinstance(patch, dict):
            raise ValueError("settings должен быть JSON-объектом")
        with self._lock:
            self._merge_settings(patch)
            self._save_settings_locked()
            return json.loads(json.dumps(self._settings))

    # ---------- база ----------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        # Встроенный LIKE в SQLite не знает регистр кириллицы — своя функция.
        conn.create_function("nc_lower", 1, lambda value: str(value or "").lower())
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS notes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        text TEXT NOT NULL,
                        tags TEXT NOT NULL DEFAULT '',
                        author_id TEXT,
                        author_name TEXT,
                        source TEXT,
                        chat_id TEXT,
                        message_id TEXT,
                        created_at REAL,
                        extra TEXT
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_notes_created ON notes(created_at)")
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def _row_to_note(row: sqlite3.Row) -> dict:
        tags = str(row["tags"] or "")
        extra = None
        if row["extra"]:
            try:
                extra = json.loads(row["extra"])
            except (TypeError, ValueError):
                extra = None
        return {
            "id": row["id"],
            "text": row["text"],
            "tags": [t for t in tags.split(",") if t],
            "author_id": row["author_id"],
            "author_name": row["author_name"],
            "source": row["source"],
            "chat_id": row["chat_id"],
            "message_id": row["message_id"],
            "created_at": row["created_at"],
            "extra": extra,
        }

    @staticmethod
    def _like(query: str) -> str:
        """Экранирует % и _ в запросе пользователя для LIKE ... ESCAPE '\\'."""
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    @staticmethod
    def _escape_like(value: str) -> str:
        """Экранирует % и _ в значении тега для LIKE (без f-строки с \\)."""
        return value.replace("%", "\\%").replace("_", "\\_")

    # ---------- заметки ----------

    def add(self, text: str, tags=None, author_id: str | None = None,
            author_name: str | None = None, source: str = "api",
            chat_id=None, message_id=None, extra: dict | None = None) -> dict:
        """Создаёт заметку. Теги не переданы — извлекаются из текста."""
        text = str(text or "").strip()
        if not text:
            raise ValueError("нужен непустой text")
        text = text[:MAX_NOTE_TEXT]
        if tags is None:
            tag_list = extract_tags(text)
        else:
            tag_list = normalize_tags(tags)
        stamp = float(self._now())
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO notes (text, tags, author_id, author_name, source,
                                       chat_id, message_id, created_at, extra)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        text, ",".join(tag_list),
                        None if author_id is None else str(author_id),
                        author_name, source,
                        None if chat_id is None else str(chat_id),
                        None if message_id is None else str(message_id),
                        stamp,
                        json.dumps(extra or {}, ensure_ascii=False) if extra else None,
                    ),
                )
                note_id = int(cursor.lastrowid)
                conn.commit()
                row = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
            finally:
                conn.close()
            self._stats["notes_created"] += 1
        return self._row_to_note(row)

    def get(self, note_id) -> dict | None:
        try:
            note_id = int(note_id)
        except (TypeError, ValueError):
            return None
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
        finally:
            conn.close()
        return self._row_to_note(row) if row is not None else None

    def delete(self, note_id) -> bool:
        try:
            note_id = int(note_id)
        except (TypeError, ValueError):
            return False
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
                conn.commit()
                removed = cursor.rowcount > 0
            finally:
                conn.close()
            if removed:
                self._stats["deleted"] += 1
        return removed

    def _query(self, where: str = "", params: tuple = (), limit: int = 10) -> list[dict]:
        """Выборка новых первыми."""
        sql = "SELECT * FROM notes"
        if where:
            sql += f" WHERE {where}"
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        conn = self._connect()
        try:
            rows = conn.execute(sql, tuple(params) + (int(limit),)).fetchall()
        finally:
            conn.close()
        return [self._row_to_note(row) for row in rows]

    def search(self, q: str | None = None, tag: str | None = None,
               limit: int | None = None) -> list[dict]:
        """Поиск по тексту и тегам (LIKE, регистронезависимо). Новые первыми."""
        limit = int(limit or self._settings["search_limit"])
        limit = max(1, min(limit, 100))
        q = str(q or "").strip()
        tag = str(tag or "").strip().lstrip("#").lower()
        if not q and not tag:
            return []
        with self._lock:
            self._stats["searches"] += 1
        where: list[str] = []
        params: list = []
        if tag:
            where.append("(',' || nc_lower(tags) || ',') LIKE ? ESCAPE '\\'")
            # Замену держим вне f-строки: в Python 3.11 обратный слэш
            # внутри {…} в f-string — синтаксическая ошибка.
            params.append(f"%,{self._escape_like(tag)},%")
        if q:
            parts = ["nc_lower(text) LIKE ? ESCAPE '\\'"]
            params.append(self._like(q.lower()))
            # Короткий запрос без пробелов ищем и как тег: «!notes #тест» и «!notes тест».
            if " " not in q:
                tag_q = q.lstrip("#").lower()
                parts.append("(',' || nc_lower(tags) || ',') LIKE ? ESCAPE '\\'")
                params.append(f"%,{self._escape_like(tag_q)},%")
            where.append("(" + " OR ".join(parts) + ")")
        return self._query(" AND ".join(where), tuple(params), limit)

    def latest(self, limit: int | None = None) -> list[dict]:
        limit = int(limit or self._settings["search_limit"])
        return self._query(limit=max(1, min(limit, 100)))

    def stats(self) -> dict:
        with self._lock:
            return dict(self._stats)

    def _bump(self, key: str, delta: int = 1) -> None:
        with self._lock:
            self._stats[key] = self._stats.get(key, 0) + delta

    def _error(self, message: str) -> None:
        with self._lock:
            self._stats["errors"] += 1
            self._stats["last_error"] = message
        self._log(message)

    # ---------- разбор входящих ----------

    @staticmethod
    def parse_update(source: str, payload: dict) -> dict | None:
        """telegram.update / discord.update -> сообщение или None (не наше)."""
        if not isinstance(payload, dict):
            return None
        kind = str(payload.get("kind") or "")
        if source == "telegram":
            if kind not in ("message", "channel_post"):
                return None
            sender = payload.get("sender") or {}
            if sender.get("is_bot"):
                return None
            chat = payload.get("chat") or {}
            chat_id = chat.get("id")
            if chat_id is None:
                return None
            text = str(payload.get("text") or payload.get("caption") or "").strip()
            return {
                "source": "telegram",
                "text": text,
                "chat_id": chat_id,
                "chat_type": chat.get("type") or "unknown",
                "user_id": str(sender.get("id") or ""),
                "user": str(sender.get("username") or sender.get("first_name") or ""),
                "message_id": payload.get("message_id"),
                "update_id": payload.get("update_id"),
                "kind": kind or "message",
                "bot": str(payload.get("bot") or "").strip(),
                "reply_to": payload.get("reply_to"),
                "thread_id": payload.get("thread_id"),
            }
        if source == "discord":
            if kind != "message":
                return None
            author = payload.get("author") or {}
            if author.get("bot") or payload.get("webhook_id"):
                return None
            channel_id = payload.get("channel_id")
            if channel_id is None:
                channel_id = (payload.get("channel") or {}).get("id")
            if channel_id is None:
                return None
            text = str(payload.get("content") or payload.get("clean_content") or "").strip()
            return {
                "source": "discord",
                "text": text,
                "chat_id": channel_id,
                "chat_type": "discord_channel",
                "user_id": str(author.get("id") or ""),
                "user": str(author.get("name") or author.get("display_name") or ""),
                "message_id": payload.get("message_id"),
                "kind": kind,
                "bot": "",
            }
        return None

    @staticmethod
    def _seen_key(source: str, payload: dict) -> str | None:
        """Ключ дедупликации: TG — update_id, DS — kind + message_id."""
        if source == "telegram":
            update_id = payload.get("update_id")
            if update_id is None:
                return None
            return f"tg:{update_id}"
        if source == "discord":
            message_id = payload.get("message_id")
            if message_id is None:
                return None
            kind = payload.get("kind") or "message"
            return f"ds:{kind}:{message_id}"
        return None

    # ---------- отправка ответа ----------

    def reply(self, message: dict, text: str) -> bool:
        """Отвечает в тот же чат; длинный ответ режется по лимиту транспорта."""
        text = (text or "").strip() or "(пустой ответ)"
        if message["source"] == "telegram":
            module, limit = "collibri-tg", TG_LIMIT
            chat_key, text_key = "chat_id", "text"
        else:
            module, limit = "collibri-ds", DS_LIMIT
            chat_key, text_key = "channel_id", "content"
        chunks = split_text(text, limit) or ["(пустой ответ)"]
        try:
            for index, chunk in enumerate(chunks):
                body = {chat_key: message["chat_id"], text_key: chunk}
                if message["source"] == "telegram":
                    body["sender"] = message.get("bot") or "main"
                    if index == 0 and message.get("message_id") is not None:
                        body["reply_to"] = message["message_id"]
                response = self._api.call(module, "/send", "POST", body, 15.0)
                if hasattr(response, "ok") and not response.ok():
                    raise RuntimeError(f"код {getattr(response, 'status', '?')}: "
                                       f"{str(getattr(response, 'text', lambda: '')())[:120]}")
                if index < len(chunks) - 1:
                    # Небольшая пауза между кусками — чтобы не упереться в лимиты транспорта.
                    self._sleep(0.15)
            with self._lock:
                self._stats["replies"] += 1
            return True
        except Exception as error:  # noqa: BLE001 — ответ не должен ронять модуль
            self._error(f"ответ в {module}: {type(error).__name__}: {error}")
            return False

    # ---------- команды ----------

    def _prefix(self) -> str:
        """База команды без хвостового пробела: «!note » -> «!note»."""
        return str(self._settings.get("prefix") or "!note").strip()

    def split_command(self, text: str) -> tuple[str, str] | None:
        """«!note привет» -> ('note','привет'), «!notes» -> ('notes',''), иначе None.

        Команда — префикс из настроек. «!notes» — тот же префикс с «s» на конце,
        поэтому поиск работает при любом настроенном префиксе.
        """
        base = self._prefix()
        text = str(text or "").strip()
        if not base:
            return None
        for suffix, name in (("", "note"), ("s", "notes")):
            head = base + suffix
            if text == head:
                return name, ""
            if text.startswith(head + " ") or text.startswith(head + "\n") or text.startswith(head + "\t"):
                return name, text[len(head):].strip()
        return None

    @staticmethod
    def _format_list(notes: list[dict], limit: int | None = None) -> str:
        if not notes:
            return "Заметок не нашлось."
        rows = []
        for note in notes[:limit] if limit else notes:
            text = " ".join(str(note["text"]).split())
            if len(text) > LIST_TEXT_LIMIT:
                text = text[:LIST_TEXT_LIMIT].rstrip() + "…"
            rows.append(f"#{note['id']} [{format_date(note['created_at'])}] {text}")
        return "\n".join(rows)

    def _summary_messages(self, notes: list[dict]) -> list[dict]:
        lines = []
        for note in notes:
            text = " ".join(str(note["text"]).split())
            if len(text) > SUMMARY_NOTE_CHARS:
                text = text[:SUMMARY_NOTE_CHARS].rstrip() + "…"
            tags = (", ".join(note.get("tags") or []))
            suffix = f" (теги: {tags})" if tags else ""
            lines.append(f"#{note['id']} [{format_date(note['created_at'])}] {text}{suffix}")
        return [
            {"role": "system",
             "content": "Ты помощник Collibri. Ты делаешь краткую сводку заметок пользователя. "
                        "Пиши по-русски, коротко, пунктами, только то, что есть в заметках."},
            {"role": "user", "content": "Заметки:\n" + "\n".join(lines)},
        ]

    def summarize(self, ids=None, tags=None, q: str | None = None,
                  limit: int | None = None) -> dict:
        """Сводка по заметкам через retro-slave-module.

        Возвращает {"summary", "count", "model"}. Без AI_API_KEY — ModelNotConfigured.
        """
        limit = int(limit or self._settings["summary_limit"])
        limit = max(1, min(limit, 100))
        selected: list[dict] = []
        if ids:
            id_list = []
            for item in (ids if isinstance(ids, (list, tuple)) else [ids]):
                try:
                    id_list.append(int(item))
                except (TypeError, ValueError):
                    continue
            found = [self.get(note_id) for note_id in id_list]
            selected = [note for note in found if note]
        elif tags:
            tag = normalize_tags(tags)
            selected = self.search(tag=tag[0], limit=limit) if tag else []
        elif q:
            selected = self.search(q=q, limit=limit)
        else:
            selected = self.latest(limit=limit)
        if not selected:
            return {"summary": "Заметок для сводки нет.", "count": 0, "model": None}
        if self._api is None or not getattr(self._api, "llm_ready", False):
            raise ModelNotConfigured("модель не настроена: задай AI_API_KEY")
        messages = self._summary_messages(selected)
        model = None
        try:
            message = self._api.retro_chat(messages)
        except ModelNotConfigured:
            raise
        except Exception as error:  # noqa: BLE001
            raise RuntimeError(f"модель недоступна: {type(error).__name__}: {error}") from error
        if isinstance(message, dict):
            text = str(message.get("content") or "").strip()
            model = message.get("model")
        else:
            text = ""
        if not text:
            text = "Модель не вернула ответ."
        with self._lock:
            self._stats["summaries"] += 1
        result = {"summary": text, "count": len(selected)}
        if model:
            result["model"] = str(model)
        return result

    def _cmd_command(self, message: dict, command: str, args: str) -> str:
        """Выполняет команду и возвращает текст ответа в чат."""
        if command == "note":
            if not args:
                return f"Формат: {self._prefix()} <текст> (удалить: {self._prefix()} rm <id>)"
            rm = re.match(r"^(rm|del|delete)\s+(-?\d+)\s*$", args, re.IGNORECASE)
            if rm:
                note_id = int(rm.group(2))
                if self.delete(note_id):
                    return f"Удалено #{note_id}"
                return f"Нет заметки #{note_id}"
            note = self.add(
                args,
                author_id=message.get("user_id") or None,
                author_name=message.get("user") or None,
                source=message["source"],
                chat_id=message.get("chat_id"),
                message_id=message.get("message_id"),
                extra={"chat_type": message.get("chat_type"),
                       "bot": message.get("bot") or None,
                       "thread_id": message.get("thread_id")},
            )
            line = f"Заметка #{note['id']} сохранена"
            if note["tags"]:
                line += ": " + ", ".join("#" + tag for tag in note["tags"])
            return line
        if command == "notes":
            lower = args.lower()
            if lower == "" or lower == "list":
                notes = self.latest(limit=self._settings["search_limit"])
                if not notes:
                    return "Заметок пока нет."
                return self._format_list(notes)
            if lower == "summary" or lower.startswith("summary "):
                rest = args[len("summary"):].strip()
                tag_list = extract_tags(rest)
                try:
                    result = self.summarize(tags=tag_list if tag_list else None)
                except ModelNotConfigured:
                    return "Модель не настроена: задай AI_API_KEY"
                except Exception as error:  # noqa: BLE001
                    self._error(f"сводка не удалась: {type(error).__name__}: {error}")
                    return f"Сводка не удалась: {error}"
                return f"Сводка (заметок: {result['count']}):\n{result['summary']}"
            notes = self.search(q=args)
            if not notes:
                return f"По запросу «{args}» ничего не нашлось."
            return self._format_list(notes)
        return "Неизвестная команда."

    # ---------- главный вход ----------

    def serve_message(self, source: str, payload: dict) -> dict:
        """Обрабатывает одно событие транспорта. Возвращает {"handled", ...}."""
        if not self._settings.get("enabled", True):
            self._bump("ignored")
            return {"handled": False, "reason": "выключено в настройках"}
        message = self.parse_update(source, payload)
        if message is None:
            self._bump("ignored")
            return {"handled": False, "reason": "не наше сообщение"}
        key = self._seen_key(source, payload)
        if key is not None and not self._state.seen_add(key):
            self._bump("duplicates")
            self._log(f"повтор сообщения пропущен: {key}")
            return {"handled": False, "reason": "дубликат", "key": key}
        self._bump("messages")
        text = message.get("text") or ""
        command = self.split_command(text)
        if command is None:
            return {"handled": False, "reason": "нет префикса"}
        name, args = command
        self._bump("commands")
        try:
            reply = self._cmd_command(message, name, args)
        except Exception as error:  # noqa: BLE001 — одна команда не роняет цикл
            self._error(f"команда {name} упала: {type(error).__name__}: {error}")
            reply = f"Ошибка: {type(error).__name__}: {error}"
        sent = self.reply(message, reply)
        return {"handled": True, "command": name, "reply": reply, "sent": sent,
                "key": key, "note": self._last_note_id(reply)}

    @staticmethod
    def _last_note_id(reply: str) -> int | None:
        match = re.match(r"^Заметка #(\d+)", reply or "")
        return int(match.group(1)) if match else None

    def serve_payload(self, topic: str, payload: dict) -> dict:
        """Событие шины: telegram.update / discord.update -> обработка."""
        topic = str(topic or "")
        if topic == "telegram.update":
            return self.serve_message("telegram", payload)
        if topic == "discord.update":
            return self.serve_message("discord", payload)
        return {"handled": False, "reason": f"тема {topic!r} не наша"}
