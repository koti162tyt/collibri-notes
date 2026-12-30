"""
HTTP-API collibri-notes (только стандартная библиотека).

Маршруты (панель проксирует /m/collibri-notes/...):
  GET    /health                — жив ли модуль
  GET    /stats                 — счётчики
  GET    /settings              — настройки
  POST   /settings              — изменить настройки (prefix, search_limit, summary_limit, enabled)
  GET    /notes?q=&tag=&limit=  — список заметок, новые первыми
  POST   /notes                 — создать заметку {text, tags?, author_name?, chat_id?, source?}
  GET    /notes/<id>            — одна заметка
  DELETE /notes/<id>            — удалить заметку
  POST   /search                — {q, tag?, limit?} -> {notes, count}
  POST   /summary               — {ids? | tags? | q?} -> {summary, count, model?}

Слушает только 127.0.0.1 на PANEL_MODULE_PORT (или NOTES_WEB_PORT автономно).
"""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

MAX_BODY = 256 * 1024

MODEL_NOT_CONFIGURED = "модель не настроена: задай AI_API_KEY"


def web_config(env=None) -> dict:
    env = os.environ if env is None else env
    host = (env.get("PANEL_MODULE_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    port_text = (env.get("PANEL_MODULE_PORT") or "").strip() or (env.get("NOTES_WEB_PORT") or "8100").strip() or "8100"
    try:
        port = int(port_text)
    except ValueError:
        port = 8100
    return {"host": host, "port": port}


def serve(api, notes, config: dict) -> ThreadingHTTPServer | None:
    """Поднимает HTTP-сервер. Возвращает сервер или None, если порт занят."""

    def log(message: str) -> None:
        api.log(message)

    class Handler(BaseHTTPRequestHandler):
        server_version = "collibri-notes/1.0"

        def log_message(self, *args) -> None:
            pass

        def _json(self, status: int, payload) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > MAX_BODY:
                raise ValueError("тело запроса больше 256 КБ")
            raw = self.rfile.read(length)
            try:
                body = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise ValueError("тело запроса — не JSON")
            if not isinstance(body, dict):
                raise ValueError("тело запроса должно быть JSON-объектом")
            return body

        @staticmethod
        def _limit(value, default: int) -> int:
            try:
                return int(value)
            except (TypeError, ValueError):
                return default

        def _route(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)

            if method == "GET" and path == "/health":
                return self._json(200, {"status": "ok", "module": "collibri-notes"})
            if method == "GET" and path == "/stats":
                return self._json(200, notes.stats())
            if method == "GET" and path == "/settings":
                return self._json(200, {"settings": notes.get_settings()})
            if method == "POST" and path == "/settings":
                return self._json(200, {"settings": notes.patch_settings(self._read_body())})
            if method == "GET" and path == "/notes":
                q = (query.get("q", [""])[0] or "").strip()
                tag = (query.get("tag", [""])[0] or "").strip()
                limit = self._limit(query.get("limit", [""])[0], notes.get_settings()["search_limit"])
                limit = max(1, min(limit, 100))
                if q or tag:
                    found = notes.search(q=q, tag=tag, limit=limit)
                else:
                    found = notes.latest(limit=limit)
                return self._json(200, {"notes": found, "count": len(found)})
            if method == "POST" and path == "/notes":
                body = self._read_body()
                text = body.get("text")
                if not isinstance(text, str) or not text.strip():
                    return self._json(400, {"error": "нужен непустой text"})
                tags = body.get("tags")
                if tags is not None and not isinstance(tags, (list, str)):
                    return self._json(400, {"error": "tags должен быть списком строк или строкой"})
                source = str(body.get("source") or "api").strip().lower() or "api"
                if source not in ("telegram", "discord", "api"):
                    return self._json(400, {"error": "source: telegram | discord | api"})
                note = notes.add(
                    text, tags=tags,
                    author_id=body.get("author_id"),
                    author_name=body.get("author_name"),
                    source=source,
                    chat_id=body.get("chat_id"),
                    message_id=body.get("message_id"),
                    extra=body.get("extra") if isinstance(body.get("extra"), dict) else None,
                )
                return self._json(201, {"note": note})
            if path.startswith("/notes/"):
                raw_id = unquote(path[len("/notes/"):]).strip("/")
                if not raw_id or "/" in raw_id:
                    return self._json(400, {"error": "нужен id заметки"})
                if method == "GET":
                    note = notes.get(raw_id)
                    if note is None:
                        return self._json(404, {"error": f"нет заметки #{raw_id}"})
                    return self._json(200, {"note": note})
                if method == "DELETE":
                    if notes.delete(raw_id):
                        return self._json(200, {"ok": True, "id": self._int_or_text(raw_id)})
                    return self._json(404, {"error": f"нет заметки #{raw_id}", "ok": False})
                return self._json(405, {"error": "метод не поддержан"})
            if method == "POST" and path == "/search":
                body = self._read_body()
                q = str(body.get("q") or "").strip()
                tag = str(body.get("tag") or "").strip()
                if not q and not tag:
                    return self._json(400, {"error": "нужен q или tag"})
                limit = self._limit(body.get("limit"), notes.get_settings()["search_limit"])
                found = notes.search(q=q, tag=tag, limit=limit)
                return self._json(200, {"notes": found, "count": len(found)})
            if method == "POST" and path == "/summary":
                if not getattr(api, "llm_ready", False):
                    return self._json(503, {"error": MODEL_NOT_CONFIGURED})
                body = self._read_body()
                ids = body.get("ids")
                if ids is not None and not isinstance(ids, list):
                    ids = [ids]
                tags = body.get("tags")
                if tags is not None and not isinstance(tags, (list, str)):
                    return self._json(400, {"error": "tags должен быть списком строк или строкой"})
                q = str(body.get("q") or "").strip() or None
                limit = self._limit(body.get("limit"), notes.get_settings()["summary_limit"])
                try:
                    result = notes.summarize(ids=ids, tags=tags, q=q, limit=limit)
                except Exception as error:  # noqa: BLE001
                    name = type(error).__name__
                    if name == "ModelNotConfigured":
                        return self._json(503, {"error": MODEL_NOT_CONFIGURED})
                    log(f"сводка не удалась: {name}: {error}")
                    return self._json(502, {"error": str(error)[:300]})
                return self._json(200, result)
            return self._json(404, {"error": "нет такого пути"})

        @staticmethod
        def _int_or_text(value):
            try:
                return int(value)
            except (TypeError, ValueError):
                return value

        def _handle(self, method: str) -> None:
            try:
                self._route(method)
            except ValueError as error:
                self._json(400, {"error": str(error)})
            except Exception as error:  # noqa: BLE001
                log(f"ошибка обработки {method} {self.path}: {type(error).__name__}: {error}")
                self._json(500, {"error": f"внутренняя ошибка: {type(error).__name__}"})

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def do_DELETE(self) -> None:  # noqa: N802
            self._handle("DELETE")

    try:
        httpd = ThreadingHTTPServer((config["host"], config["port"]), Handler)
    except OSError as error:
        log(f"не удалось занять порт {config['port']}: {error}")
        return None
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, name="notes-web", daemon=True).start()
    return httpd
