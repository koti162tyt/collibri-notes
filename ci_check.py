"""
Офлайн-проверки collibri-notes.

Запуск:  python ci_check.py

Без сети и токенов: панель-заглушка (fake_panel.py) на 127.0.0.1,
транспорты collibri-tg / collibri-ds — обработчики в заглушке,
модель — вызов retro_chat без сети (только в юнит-проверках).
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MODULE = Path(__file__).resolve().parent
if str(MODULE) not in sys.path:
    sys.path.insert(0, str(MODULE))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

import app as app_module  # noqa: E402
import store  # noqa: E402
from fake_panel import TOKEN, FakePanel  # noqa: E402

PORT = 0
BASE = ""
fails: list = []


def free_port() -> int:
    """Свободный порт на 127.0.0.1: два прогона ci_check рядом не мешают друг другу."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def wait_port_free(port: int, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.5)
            if probe.connect_ex(("127.0.0.1", port)) != 0:
                return True
        time.sleep(0.2)
    return False


def check(name: str, condition: bool, detail=None) -> None:
    print(f"{'OK  ' if condition else 'FAIL'} {name}" + ("" if detail is None else f"  ({detail})"))
    if not condition:
        fails.append((name, detail))


def call(method: str, path: str, body=None, expect: int = 200):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    parsed = None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        pass
    check(f"{method} {path} -> {status} (ждали {expect})", status == expect,
          raw[:200] if status != expect else None)
    return parsed


def wait_health(proc: subprocess.Popen, timeout: float = 120.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(BASE + "/health", timeout=3) as response:
                if response.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(0.2)
    return False


def stop_module(proc: subprocess.Popen) -> str:
    proc.terminate()
    try:
        out, _ = proc.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    return out or ""


def wait_until(predicate, timeout: float = 40.0, step: float = 0.3) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


class FakeResponse:
    def __init__(self, status: int, payload=None, text: str | None = None) -> None:
        self.status = status
        self._payload = payload
        self._text = text

    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self):
        return self._payload

    def text(self) -> str:
        return self._text if self._text is not None else json.dumps(self._payload, ensure_ascii=False)


class FakeApi:
    """Заглушка шины: call, retro_chat, llm_ready."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.llm_calls: list[dict] = []
        self.llm_ready = False
        self.llm_reply: str = "Сводка: всё хорошо."
        self.fail_send = False

    def log(self, message: str) -> None:
        pass

    def call(self, key, path, method="GET", body=None, timeout=15.0):
        self.calls.append({"key": key, "path": path, "method": method, "body": body})
        if self.fail_send:
            return FakeResponse(500, {"error": "транспорт упал"})
        return FakeResponse(200, {"ok": True})

    def retro_chat(self, messages, model=None) -> dict:
        self.llm_calls.append({"messages": messages, "model": model})
        return {"content": self.llm_reply, "model": "gpt-4o-mini"}


def tg_message(text: str, update_id: int, *, bot: str = "main", is_bot: bool = False,
               chat_id: int = -100123, kind: str = "message") -> dict:
    return {
        "bot": bot, "update_id": update_id, "kind": kind,
        "chat": {"id": chat_id, "type": "supergroup", "title": "Тест", "is_forum": False},
        "message_id": 900 + update_id, "date": 1_800_000_000,
        "sender": {"id": 111, "username": "katya", "first_name": "Катя", "is_bot": is_bot},
        "text": text, "caption": None, "media": None, "reply_to": None, "thread_id": None,
    }


def ds_message(content: str, message_id: int, *, bot: bool = False, webhook_id=None,
               kind: str = "message", channel_id: int = 777) -> dict:
    return {
        "kind": kind, "guild_id": 5, "guild_name": "Guild",
        "channel": {"id": channel_id, "name": "notes"},
        "channel_id": channel_id, "message_id": message_id,
        "author": {"id": 222, "name": "katya", "display_name": "Катя", "bot": bot},
        "webhook_id": webhook_id, "content": content, "clean_content": content,
        "attachments": [],
    }


# ---------------------------------------------------------------- юнит-проверки


def unit_checks() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="notes-unit-"))
    try:
        # --- чистые функции ---
        check("теги: кириллица и латиница, нижний регистр, без дублей",
              store.extract_tags("привет #Тест #test_1 #ТЕСТ и #Привет_Мир")
              == ["тест", "test_1", "привет_мир"],
              store.extract_tags("привет #Тест #test_1 #ТЕСТ и #Привет_Мир"))
        check("теги: «##» и «a#b» не теги", store.extract_tags("## заголовок, a#b, #ок") == ["ок"],
              store.extract_tags("## заголовок, a#b, #ок"))
        chunks = store.split_text("а" * 5000, 4096)
        check("резка 4096: два куска, каждый в лимите",
              len(chunks) == 2 and all(len(c) <= 4096 for c in chunks), [len(c) for c in chunks])
        chunks = store.split_text("б" * 2500, 2000)
        check("резка 2000: два куска, каждый в лимите",
              len(chunks) == 2 and all(len(c) <= 2000 for c in chunks), [len(c) for c in chunks])
        chunks = store.split_text("строка раз\nстрока два\n" + "в" * 60, 30)
        check("резка по границе строки: куски не теряют слова",
              all(len(c) <= 30 for c in chunks)
              and "".join(chunks).replace("\n", "") == ("строка раз\nстрока два\n" + "в" * 60).replace("\n", ""),
              [c[:15] for c in chunks])
        masked = app_module.mask_secret("sk-abcdefghijklmnop")
        check("секрет в логе замаскирован", "defghij" not in masked and "***" in masked, masked)

        # --- разбор транспортов ---
        parsed = store.Notes.parse_update("telegram", tg_message("!note привет #тест", 1, bot="notesbot"))
        check("разбор telegram.update: чат, автор, текст, имя бота",
              parsed and parsed["chat_id"] == -100123 and parsed["user_id"] == "111"
              and parsed["text"] == "!note привет #тест" and parsed["bot"] == "notesbot", parsed)
        check("telegram: сообщение бота игнорируется",
              store.Notes.parse_update("telegram", tg_message("!note x", 2, is_bot=True)) is None)
        check("telegram: edited_message игнорируется",
              store.Notes.parse_update("telegram", tg_message("!note x", 3, kind="edited_message")) is None)
        check("telegram: channel_post принимается",
              store.Notes.parse_update("telegram", tg_message("!note x", 4, kind="channel_post")) is not None)
        parsed = store.Notes.parse_update("discord", ds_message("!notes привет", 5))
        check("разбор discord.update: канал, автор, текст",
              parsed and parsed["chat_id"] == 777 and parsed["user"] == "katya"
              and parsed["text"] == "!notes привет", parsed)
        check("discord: автор-бот игнорируется",
              store.Notes.parse_update("discord", ds_message("!note x", 6, bot=True)) is None)
        check("discord: webhook игнорируется",
              store.Notes.parse_update("discord", ds_message("!note x", 7, webhook_id=99)) is None)
        check("discord: member_join игнорируется",
              store.Notes.parse_update("discord", ds_message("", 8, kind="member_join")) is None)

        # --- логика заметок ---
        api = FakeApi()
        clock = {"now": 1_800_000_000.0}
        notes = store.Notes(tmp, api=api, log=None, now=lambda: clock["now"],
                            sleep=lambda seconds: None)
        check("настройки по умолчанию: префикс !note ", notes.get_settings()["prefix"] == "!note ",
              notes.get_settings())

        outcome = notes.serve_message("telegram", tg_message("!note привет #Тест #мир", 10, bot="main"))
        check("!note: заметка создана, ответ отправлен",
              outcome["handled"] and outcome["sent"] and outcome["note"] == 1, outcome)
        sent = api.calls[-1]["body"]
        check("ответ в collibri-tg: chat_id из payload, sender — имя бота",
              api.calls[-1]["key"] == "collibri-tg" and api.calls[-1]["path"] == "/send"
              and sent["chat_id"] == -100123 and sent["sender"] == "main"
              and "Заметка #1 сохранена" in sent["text"] and "#тест" in sent["text"], sent)
        note = notes.get(1)
        check("заметка: текст с тегами, теги в нижнем регистре, автор и источник",
              note["text"] == "привет #Тест #мир" and note["tags"] == ["тест", "мир"]
              and note["author_name"] == "katya" and note["source"] == "telegram"
              and note["chat_id"] == "-100123", note)

        check("без префикса: не заметка и не ответ",
              not notes.serve_message("telegram", tg_message("просто текст", 11))["handled"]
              and len(api.calls) == 1)

        dup = notes.serve_message("telegram", tg_message("!note привет #Тест #мир", 10, bot="main"))
        check("дубль telegram по update_id: не обработан",
              not dup["handled"] and dup["reason"] == "дубликат" and len(api.calls) == 1, dup)
        check("счётчик дублей увеличен", notes.stats()["duplicates"] == 1, notes.stats())

        # discord + дедуп по message_id + kind
        outcome = notes.serve_message("discord", ds_message("!note из дискорда #ds", 20))
        check("!note в discord: заметка и ответ в collibri-ds",
              outcome["handled"] and outcome["sent"] and outcome["note"] == 2
              and api.calls[-1]["key"] == "collibri-ds"
              and api.calls[-1]["body"]["channel_id"] == 777
              and "Заметка #2 сохранена" in api.calls[-1]["body"]["content"],
              api.calls[-1]["body"])
        dup = notes.serve_message("discord", ds_message("!note из дискорда #ds", 20))
        check("дубль discord по message_id+kind: не обработан",
              not dup["handled"] and dup["reason"] == "дубликат" and len(api.calls) == 2, dup)

        # поиск: кириллица без учёта регистра
        found = notes.search(q="ПРИВЕТ")
        check("поиск по тексту без учёта регистра (кириллица)",
              len(found) == 1 and found[0]["id"] == 1, [n["id"] for n in found])
        found = notes.search(q="ds")
        check("поиск по тегу латиницей", len(found) == 1 and found[0]["id"] == 2, [n["id"] for n in found])
        found = notes.search(tag="тест")
        check("поиск по тегу кириллицей", len(found) == 1 and found[0]["id"] == 1, [n["id"] for n in found])
        check("поиск без запроса: пусто", notes.search(q="", tag="") == [])
        found = notes.search(q="100%")
        check("LIKE экранирует %: буквальный запрос не находит всё", found == [], found)

        # !notes <запрос> и !notes без запроса
        api.calls.clear()
        outcome = notes.serve_message("telegram", tg_message("!notes привет", 12))
        reply = api.calls[-1]["body"]["text"] if api.calls else ""
        check("!notes привет: ответ со списком «#id [дата] текст»",
              outcome["handled"] and "#1 [" in reply and "привет" in reply, reply)
        api.calls.clear()
        notes.serve_message("telegram", tg_message("!notes", 13))
        reply = api.calls[-1]["body"]["text"] if api.calls else ""
        check("!notes без запроса: последние заметки, новые первыми",
              "#2 " in reply and "#1 " in reply and reply.index("#2 ") < reply.index("#1 "), reply)

        # !note rm
        api.calls.clear()
        outcome = notes.serve_message("telegram", tg_message("!note rm 2", 14))
        reply = api.calls[-1]["body"]["text"] if api.calls else ""
        check("!note rm <id>: «Удалено #2»", outcome["handled"] and reply == "Удалено #2", reply)
        check("заметка удалена из базы", notes.get(2) is None)
        api.calls.clear()
        notes.serve_message("telegram", tg_message("!note rm 999", 15))
        reply = api.calls[-1]["body"]["text"] if api.calls else ""
        check("!note rm <нет id>: «Нет заметки #999»", reply == "Нет заметки #999", reply)

        # сводка без ключа
        api.calls.clear()
        notes.serve_message("telegram", tg_message("!notes summary", 16))
        reply = api.calls[-1]["body"]["text"] if api.calls else ""
        check("!notes summary без AI_API_KEY: понятный текст",
              "Модель не настроена" in reply, reply)

        # сводка с моделью и длинный ответ: резка по лимитам транспорта
        api.llm_ready = True
        api.llm_reply = "С" * 9000
        api.calls.clear()
        notes.serve_message("telegram", tg_message("!notes summary", 17))
        tg_chunks = [c["body"]["text"] for c in api.calls if c["key"] == "collibri-tg"]
        check("сводка с моделью: длинный ответ порезан на куски ≤ 4096",
              len(tg_chunks) >= 3 and all(len(c) <= 4096 for c in tg_chunks)
              and "".join(tg_chunks[1:]) == "С" * 9000,
              [len(c) for c in tg_chunks])
        check("сводка: все куски с тем же chat_id и sender",
              all(c["body"]["chat_id"] == -100123 and c["body"]["sender"] == "main" for c in api.calls),
              api.calls[0]["body"] if api.calls else None)
        api.calls.clear()
        notes.serve_message("discord", ds_message("!notes summary", 21))
        ds_chunks = [c["body"]["content"] for c in api.calls if c["key"] == "collibri-ds"]
        check("сводка в discord: куски ≤ 2000",
              len(ds_chunks) >= 5 and all(len(c) <= 2000 for c in ds_chunks),
              [len(c) for c in ds_chunks])
        summary = notes.summarize(tags=["тест"])
        check("summarize(tags): считает заметки и возвращает модель",
              summary["count"] == 1 and summary["model"] == "gpt-4o-mini", summary)

        # без ключа: HTTP-путь проверяем на уровне store
        nokey_api = FakeApi()
        nokey_api.llm_ready = False
        nokey = store.Notes(Path(tmp) / "nokey", api=nokey_api, sleep=lambda s: None)
        nokey.add("текст для сводки")
        try:
            nokey.summarize()
            check("summarize без ключа: исключение ModelNotConfigured", False)
        except store.ModelNotConfigured as error:
            check("summarize без ключа: исключение ModelNotConfigured",
                  "модель не настроена" in str(error), str(error))

        # префикс настраивается
        notes.patch_settings({"prefix": "!n "})
        api.calls.clear()
        outcome = notes.serve_message("telegram", tg_message("!n новая #тег", 18, bot="main"))
        reply = api.calls[-1]["body"]["text"] if api.calls else ""
        check("свой префикс «!n »: заметка создаётся", outcome["handled"] and "Заметка #" in reply, reply)
        outcome = notes.serve_message("telegram", tg_message("!note старое", 19))
        check("старый префикс после смены не работает", not outcome["handled"], outcome)
        api.calls.clear()
        notes.serve_message("telegram", tg_message("!notes тег", 190))
        check("после смены префикса старый «!notes» тоже не работает",
              not api.calls, api.calls)
        api.calls.clear()
        notes.serve_message("telegram", tg_message("!ns тег", 191))
        reply = api.calls[-1]["body"]["text"] if api.calls else ""
        check("при префиксе «!n » поиск идёт командой «!ns»", "#" in reply and "Заметка" not in reply, reply)
        try:
            notes.patch_settings({"prefix": ""})
            check("пустой prefix отвергнут", False)
        except ValueError:
            check("пустой prefix отвергнут", True)
        notes.patch_settings({"prefix": "!note ", "search_limit": 5, "enabled": True})

        # выключенный модуль не отвечает
        notes.patch_settings({"enabled": False})
        api.calls.clear()
        outcome = notes.serve_message("telegram", tg_message("!note пока выключено", 191))
        check("enabled=false: сообщения игнорируются", not outcome["handled"] and not api.calls, outcome)
        notes.patch_settings({"enabled": True})

        # состояние: курсор и дедуп переживают «рестарт» (новый Notes на тех же файлах)
        notes.state.set_cursor(42)
        notes2 = store.Notes(tmp, api=api, sleep=lambda seconds: None)
        check("курсор шины пережил пересоздание Notes", notes2.state.cursor == 42, notes2.state.cursor)
        dup = notes2.serve_message("telegram", tg_message("!note привет #Тест #мир", 10, bot="main"))
        check("ключ дедупа пережил пересоздание Notes (update_id 10)",
              not dup["handled"] and dup["reason"] == "дубликат", dup)
        check("заметки в базе пережили пересоздание Notes", notes2.get(1) is not None)
        check("настройки пережили пересоздание Notes", notes2.get_settings()["prefix"] == "!note ",
              notes2.get_settings()["prefix"])

        # ошибка отправки: last_error заполняется, заметка всё равно создана
        api2 = FakeApi()
        api2.fail_send = True
        n = store.Notes(Path(tmp) / "err", api=api2, sleep=lambda s: None)
        outcome = n.serve_message("telegram", tg_message("!note ошибка", 50))
        check("сбой отправки: last_error заполняется, заметка создана",
              outcome["handled"] and not outcome["sent"]
              and n.stats()["errors"] >= 1 and n.stats()["last_error"]
              and n.get(outcome["note"]) is not None,
              n.stats().get("last_error"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- интеграция


def publish(panel: FakePanel, topic: str, payload: dict) -> None:
    request = urllib.request.Request(
        panel.url + "/link/events",
        data=json.dumps({"topic": topic, "payload": payload}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "X-Panel-Token": TOKEN})
    with urllib.request.urlopen(request, timeout=30) as response:
        response.read()


def integration_checks() -> None:
    global PORT, BASE
    PORT = free_port()
    BASE = f"http://127.0.0.1:{PORT}"
    print(f"--- порт модуля: {PORT}")
    panel = FakePanel()
    panel.calls = {
        "collibri-tg": {"/send": lambda method, body: (200, {"ok": True, "sent": 1})},
        "collibri-ds": {"/send": lambda method, body: (200, {"ok": True, "sent": 1})},
    }
    panel.peers = [
        {"key": "collibri-tg", "name": "Telegram", "state": "running", "web": True},
        {"key": "collibri-ds", "name": "Discord", "state": "running", "web": True},
        {"key": "collibri-notes", "name": "Notes", "state": "running", "web": True},
    ]
    panel.start()

    tmp = Path(tempfile.mkdtemp(prefix="notes-it-"))
    env = dict(os.environ)
    env.pop("AI_API_KEY", None)
    env.update({
        "PANEL_URL": panel.url,
        "PANEL_INTERNAL_TOKEN": TOKEN,
        "PANEL_MODULE_KEY": "collibri-notes",
        "NOTES_WEB_PORT": str(PORT),
        "NOTES_DATA_DIR": str(tmp),
        "NOTES_DB_PATH": str(tmp / "notes.db"),
        "NOTES_POLL": "0.2",
    })
    proc = subprocess.Popen([sys.executable, "app.py"], cwd=str(MODULE), env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8")
    try:
        check("модуль поднялся и /health отвечает 200", wait_health(proc))
        call("GET", "/health")
        stats = call("GET", "/stats")
        check("stats: счётчики на месте",
              all(k in stats for k in ("messages", "notes_created", "searches", "commands",
                                       "duplicates", "errors", "last_error")), sorted(stats))

        # событие telegram.update: !note привет #тест
        publish(panel, "telegram.update", tg_message("!note привет #тест", 100, bot="notes_bot"))
        got = wait_until(lambda: any(c["key"] == "collibri-tg" and c["path"] == "/send"
                                     and "Заметка" in (c["body"] or {}).get("text", "")
                                     for c in panel.call_log))
        sends = [c for c in panel.call_log if c["key"] == "collibri-tg" and c["path"] == "/send"]
        check("событие telegram.update -> заметка и ответ collibri-tg /send", got, sends)
        body = sends[-1]["body"] if sends else {}
        check("ответ tg: chat_id из события, sender = payload.bot, текст с тегом",
              body.get("chat_id") == -100123 and body.get("sender") == "notes_bot"
              and body.get("text", "").startswith("Заметка #") and "#тест" in body.get("text", ""), body)

        found = call("GET", "/notes?q=" + urllib.parse.quote("привет"))
        notes_list = (found or {}).get("notes") or []
        check("GET /notes?q=привет: заметка с тегом найдена",
              len(notes_list) == 1 and notes_list[0]["text"] == "привет #тест"
              and notes_list[0]["tags"] == ["тест"], notes_list)
        note_id = notes_list[0]["id"] if notes_list else 0
        one = call("GET", f"/notes/{note_id}")
        check("GET /notes/<id>: заметка и источник telegram",
              (one or {}).get("note", {}).get("source") == "telegram", one)

        # discord.update: поиск
        publish(panel, "discord.update", ds_message("!notes привет", 200))
        got = wait_until(lambda: any(c["key"] == "collibri-ds" and c["path"] == "/send"
                                     for c in panel.call_log))
        sends = [c for c in panel.call_log if c["key"] == "collibri-ds" and c["path"] == "/send"]
        check("discord.update !notes: ответ в collibri-ds /send", got and sends, sends)
        ds_body = sends[-1]["body"] if sends else {}
        check("ответ ds: channel_id и список с #id",
              ds_body.get("channel_id") == 777 and f"#{note_id} " in ds_body.get("content", ""), ds_body)

        # повтор того же update_id: ни заметки, ни ответа
        tg_before = len([c for c in panel.call_log if c["key"] == "collibri-tg"])
        publish(panel, "telegram.update", tg_message("!note привет #тест", 100, bot="notes_bot"))
        time.sleep(1.5)
        tg_after = len([c for c in panel.call_log if c["key"] == "collibri-tg"])
        stats = call("GET", "/stats")
        check("повтор update_id: второго ответа нет", tg_after == tg_before, (tg_before, tg_after))
        check("повтор update_id: заметка не продублирована и дубль посчитан",
              stats["notes_created"] == 1 and stats["duplicates"] >= 1, stats)

        # API: POST /notes, поиск, summary без ключа, delete
        created = call("POST", "/notes", {"text": "заметка из API #api", "author_name": "api-юзер",
                                          "source": "api"}, expect=201)
        api_note = (created or {}).get("note") or {}
        check("POST /notes -> 201 и note", api_note.get("id") and api_note.get("tags") == ["api"], api_note)
        found = call("POST", "/search", {"q": "API"})
        check("POST /search находит заметку из API",
              (found or {}).get("count") == 1, found)
        error = call("POST", "/summary", {"ids": [api_note.get("id")]}, expect=503)
        check("POST /summary без AI_API_KEY: 503 «модель не настроена»",
              "модель не настроена" in ((error or {}).get("error") or ""), error)

        deleted = call("DELETE", f"/notes/{note_id}")
        check("DELETE /notes/<id>: ok", (deleted or {}).get("ok") is True, deleted)
        call("GET", f"/notes/{note_id}", expect=404)
        call("DELETE", f"/notes/{note_id}", expect=404)

        # настройки через HTTP
        settings = call("POST", "/settings", {"prefix": "!note ", "search_limit": 7})
        check("POST /settings меняет search_limit",
              ((settings or {}).get("settings") or {}).get("search_limit") == 7, settings)

        # рестарт: заметка и курсор/дедуп пережили
        stop_module(proc)
        check("рестарт: порт освободился", wait_port_free(PORT))
        proc = subprocess.Popen([sys.executable, "app.py"], cwd=str(MODULE), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8")
        check("рестарт: модуль поднялся", wait_health(proc))
        found = call("GET", "/notes?q=" + urllib.parse.quote("заметка из API"))
        check("рестарт: заметка сохранена", ((found or {}).get("count") == 1), found)
        tg_before = len([c for c in panel.call_log if c["key"] == "collibri-tg"])
        publish(panel, "telegram.update", tg_message("!note привет #тест", 100, bot="notes_bot"))
        time.sleep(1.5)
        tg_after = len([c for c in panel.call_log if c["key"] == "collibri-tg"])
        check("рестарт: повтор update_id 100 всё ещё дубль (ни ответа, ни заметки)",
              tg_after == tg_before, (tg_before, tg_after))
    finally:
        stop_module(proc)

    # --once без панели
    env_once = dict(os.environ)
    env_once.pop("PANEL_URL", None)
    env_once.pop("PANEL_INTERNAL_TOKEN", None)
    env_once.pop("AI_API_KEY", None)
    env_once["NOTES_DATA_DIR"] = str(tmp / "once")
    env_once["NOTES_DB_PATH"] = str(tmp / "once" / "notes.db")
    result = subprocess.run([sys.executable, "app.py", "--once"], cwd=str(MODULE),
                            env=env_once, capture_output=True, text=True, encoding="utf-8",
                            timeout=120)
    check("--once без панели: код 0", result.returncode == 0, result.returncode)
    check("--once: лог сообщает о штатном выходе", "штатный выход" in (result.stdout or ""),
          (result.stdout or "")[-300:])

    panel.stop()
    shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    unit_checks()
    integration_checks()
    print("ИТОГ:", "все проверки прошли" if not fails else f"ПРОВАЛОВ: {len(fails)}")
    for name, detail in fails:
        print("   ", name, detail)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
