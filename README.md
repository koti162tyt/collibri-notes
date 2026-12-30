# collibri-notes — заметки из чатов и поиск

Модуль слушает события шины `telegram.update` и `discord.update`: любое
сообщение с префиксом (по умолчанию `!note `) превращается в заметку в
SQLite, теги `#тег` извлекаются из текста, а в тот же чат уходит короткий
ответ. Команды позволяют искать заметки (`!notes <запрос>`), смотреть
последние (`!notes`), удалять (`!note rm <id>`) и получать сводку через
`retro-slave-module` (`!notes summary [#тег]`). Наружу модуль отдаёт
HTTP-API для панели и других модулей.

## Команды в чате

| Команда | Что делает | Ответ |
|---|---|---|
| `!note <текст>` | создать заметку, теги `#слово` извлекаются из текста | `Заметка #<id> сохранена` + список тегов |
| `!notes <запрос>` | поиск по тексту и тегам (LIKE, без учёта регистра) | до `search_limit` строк `#id [дата] текст` |
| `!notes` | последние заметки | то же, новые первыми |
| `!note rm <id>` | удалить заметку | `Удалено #id` / `Нет заметки #id` |
| `!notes summary` | сводка по последним `summary_limit` заметкам через модель | текст сводки |
| `!notes summary #тег` | сводка только по заметкам с тегом | текст сводки |

- Префикс задаётся настройкой `prefix`. Поиск — это тот же префикс с `s`
  на конце: при `prefix: "!note "` это `!notes`, при `prefix: "!n "` — `!ns`.
  Текст после префикса сохраняется целиком, теги «#слово» — вместе с текстом.
- Telegram: `collibri-tg /send` с `chat_id`, `text` и `sender` (имя бота
  из `payload.bot` или `main`); к первому куску добавляется `reply_to`.
  Discord: `collibri-ds /send` с `channel_id` и `content`.
- Лимиты транспортов модуль режет сам: Telegram — 4096 символов на кусок,
  Discord — 2000; режется по абзацу, строке, пробелу; каждый кусок — отдельный
  вызов `/send`.
- Сообщения ботов и вебхуков игнорируются: Telegram — `sender.is_bot`,
  Discord — `author.bot` или `webhook_id`. Из Telegram обрабатываются
  `message` и `channel_post` (`edited_message` — нет), из Discord — только
  `kind == "message"`.
- Дедупликация: Telegram — `tg:<update_id>`, Discord —
  `ds:<kind>:<message_id>`. Ключи лежат в `state.json` рядом с курсором
  шины, поэтому повтор события после рестарта не создаёт вторую заметку и
  не шлёт второй ответ (хранятся последние 500 ключей).

## HTTP-API

Через панель: `/m/collibri-notes/...` (`web_path` — `notes`). Локально —
`http://127.0.0.1:<порт>/...`, порт из `PANEL_MODULE_PORT` (автономно — из
`NOTES_WEB_PORT`, по умолчанию 8100). Слушает только `127.0.0.1`.

| Метод | Путь | Что делает |
|---|---|---|
| `GET` | `/health` | `{"status": "ok", "module": "collibri-notes"}` |
| `GET` | `/stats` | счётчики: `messages`, `notes_created`, `searches`, `commands`, `duplicates`, `errors`, `last_error`, … |
| `GET` | `/settings` | настройки: `prefix`, `search_limit`, `summary_limit`, `enabled` |
| `POST` | `/settings` | изменить настройки (поля мержатся), ответ `{"settings": ...}` |
| `GET` | `/notes?q=&tag=&limit=` | список заметок, новые первыми; `q`/`tag` — фильтры, пусто — последние `limit` |
| `POST` | `/notes` | создать заметку `{text, tags?, author_name?, chat_id?, source?}` → `201 {"note": ...}` |
| `GET` | `/notes/<id>` | одна заметка; `404`, если нет |
| `DELETE` | `/notes/<id>` | удалить → `200 {"ok": true}` / `404` |
| `POST` | `/search` | `{q, tag?, limit?}` → `{notes, count}` |
| `POST` | `/summary` | `{ids?[int] \| tags?[str] \| q?}` → `{summary, count, model?}`; без `AI_API_KEY` → `503 {"error": "модель не настроена: задай AI_API_KEY"}` |

Заметка в ответах: `{id, text, tags: [...], author_id, author_name, source:
"telegram"|"discord"|"api", chat_id, message_id, created_at, extra}`.

### Настройки (`/settings`)

| Поле | По умолчанию | Что значит |
|---|---|---|
| `prefix` | `"!note "` | префикс команды (хвостовой пробел значим); пустой запрещён |
| `search_limit` | `10` | сколько заметок показывать в `!notes` и `search` (1–50) |
| `summary_limit` | `20` | сколько последних заметок брать в сводку (1–100) |
| `enabled` | `true` | `false` — модуль не обрабатывает входящие сообщения |

## Хранилище

Каталог — `NOTES_DATA_DIR` (по умолчанию `data/` внутри модуля):

| Файл | Что внутри |
|---|---|
| `notes.db` | SQLite, таблица `notes`: `id`, `text`, `tags` (строка через запятую), `author_id`, `author_name`, `source`, `chat_id`, `message_id`, `created_at` (unix, REAL), `extra` |
| `state.json` | курсор шины и последние 500 ключей дедупликации |
| `settings.json` | настройки из `/settings` |

`NOTES_DB_PATH` задаёт полный путь к файлу базы отдельно от каталога.

Поиск регистронезависим для кириллицы: встроенный `LIKE` в SQLite знает
регистр только для ASCII, поэтому в запрос подставляется собственная функция
`nc_lower` (никаких расширений SQLite не нужно).

## События и контракты транспортов

Шина, которую модуль опрашивает (свой курсор в `state.json`):

- `telegram.update` — `payload`: `{bot, update_id, kind, chat: {id, type,
  title, is_forum}, message_id, date, sender: {id, username, first_name,
  is_bot}, text, caption, media, reply_to, thread_id}`.
- `discord.update` — для сообщения `kind: "message"`, `payload`: `{kind,
  guild_id, guild_name, channel: {id, name, ...}, channel_id, message_id,
  author: {id, name, display_name, bot}, webhook_id, content, clean_content,
  attachments, ...}`. Прочие виды (`message_edit`, `message_delete`,
  `member_join`, `voice_state_update`, `reaction_add/remove`, …)
  игнорируются.

Отправка соседям через шину:

- Telegram: `link.call("collibri-tg", "/send", method="POST",
  body={"chat_id": <int>, "text": <str>, "sender": <имя бота>})`. `sender` —
  имя бота из `payload.bot`, по умолчанию `main`; неизвестное имя транспорт
  отклонит. Токена бота модуль не видит.
- Discord: `link.call("collibri-ds", "/send", method="POST",
  body={"channel_id": <int>, "content": <str>})`.

Сводка (только при заданном `AI_API_KEY`):

```
POST {PANEL_URL}/link/call/<AI_RETRO_MODULE>/v1/chat/completions
  X-Panel-Token: <PANEL_INTERNAL_TOKEN>
  Authorization: Bearer <AI_API_KEY>
  X-Panel-Module: collibri-notes
  {model: AI_MODEL или "gpt-4o-mini", messages: [...], temperature: 0.2,
   max_tokens: 800, stream: false}
```

Модуль без панели работает автономно: HTTP поднимается на `NOTES_WEB_PORT`,
опрос шины пропускается, `/notes` и `/search` доступны. Без
`PANEL_URL`/`PANEL_INTERNAL_TOKEN` команды из чата не приходят, но API
заметок работает.

## Окружение

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `PANEL_MODULE_PORT` | — | порт HTTP от панели (модуль слушает только `127.0.0.1`) |
| `NOTES_WEB_PORT` | `8100` | локальный порт автономного запуска |
| `NOTES_DATA_DIR` | `data/` внутри модуля | каталог `notes.db`, `state.json`, `settings.json` |
| `NOTES_DB_PATH` | пусто | полный путь к файлу SQLite (перекрывает `NOTES_DATA_DIR`) |
| `NOTES_POLL` | `1` | период опроса шины, секунды (0.2–60) |
| `AI_API_KEY` | пусто | ключ Token Harbor для сводки; пусто — сводка отвечает «модель не настроена» |
| `AI_MODEL` | пусто | модель; пусто — `gpt-4o-mini` |
| `AI_RETRO_MODULE` | `retro-slave-module` | ключ модуля-ретранслятора |
| `PANEL_URL`, `PANEL_INTERNAL_TOKEN` | — | шина: выдаёт панель, без них — автономный режим |

`AI_API_KEY` объявлена в манифесте как `secret: true`, `value:
"${AI_API_KEY}"` — значение берётся из окружения панели и в репозиторий не
попадает. В логе ключ не печатается целиком (маскируется).

## Зависимости от соседей

`recommends: [collibri-tg, collibri-ds, collibri-notify]` — без транспортов
модуль работает и хранит заметки, но ответы в чат не уходят (ошибка
попадает в `stats.errors` и `last_error`). `requires` не ставлю: заметки
можно вести и через HTTP-API без транспортов.

## Проверка

```bash
python -m py_compile app.py store.py web.py ci_check.py link.py fake_panel.py
python ci_check.py
```

`ci_check.py` офлайн: панель-заглушка (`fake_panel.py`) на `127.0.0.1`,
обработчики `collibri-tg /send` и `collibri-ds /send` — в заглушке, модель
подменяется `FakeApi.retro_chat` без сети. Проверяется:

- юнит: теги (кириллица/латиница, нижний регистр, `##` и `a#b` не теги),
  резка 4096/2000, маска секрета, разбор `telegram.update`/`discord.update`
  (боты, `edited_message`, `member_join`, webhook игнорируются), `!note` и
  ответ в `collibri-tg` с `sender` из `payload.bot`, дедуп по `update_id` и
  `message_id+kind`, поиск без учёта регистра (кириллица), поиск по тегу,
  экранирование `%`, `!notes <запрос>` и `!notes`, `!note rm`, сводка без
  ключа и с моделью, резка длинного ответа, свой префикс, `enabled=false`,
  курсор/дедуп/заметки/настройки переживают пересоздание `Notes`;
- интеграция: модуль поднят с `PANEL_URL`/`PANEL_INTERNAL_TOKEN` заглушки,
  событие `telegram.update` → заметка и запись `collibri-tg /send` с чатом и
  «Заметка», `GET /notes?q=привет` находит заметку с тегом, `discord.update`
  → ответ в `collibri-ds /send`, повтор `update_id` не даёт второго ответа
  и второй заметки, `POST /summary` без ключа → 503 с «модель не настроена»,
  `DELETE /notes/<id>`, `POST /settings`, рестарт модуля — заметка, курсор
  и дедуп на месте, `--once` без панели → код 0 и «штатный выход».

## Подключение

В `conf.yaml` ядра:

```yaml
modules:
  - repo: https://github.com/koti162tyt/collibri-notes
```

После запуска панель покажет модуль `Notes`, его переменные и ссылку на
`/m/collibri-notes/...`. Для сводки задай `AI_API_KEY` в окружении панели
(или в настройках переменных модуля) — без него сводка отвечает «Модель не
настроена: задай AI_API_KEY».
