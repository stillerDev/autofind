# AutoFind — архитектура и дорожная карта

**Обновлено: 1 января 2027.** Ветка `main` содержит Turbo Design (версия исходников 1.0.2); ветка `rnd/verified-wave112` добавляет изолированный RAM-профиль исследования. Это план разработки и карта реального кода, не обещание даты выпуска.

[README](README.ru.md) · [Changelog](CHANGELOG.md) · [ADR](docs/decisions.md) · [CI](https://github.com/stillerDev/autofind/actions)

## Статус разработки

| Направление | Статус |
|---|---|
| Гибридный офлайн-поиск, OCR, MCP, Windows UI | Реализовано |
| Turbo: native fuzzy/hashing, scoped retrieval | Реализовано как опциональные ускорители |
| Core: профиль сервера, bounded index pipeline, checkpoint/resume | Реализовано; продолжать регрессии |
| Core-Write: date receipts, no-op writer, generation batching, WAL | Реализовано; часть настроек экспериментальна |
| Design: тёмный каталог, Quick Look, PNG, условный Kensaku | Реализовано |
| Релиз из обновлённого main | Исходники опубликованы; отдельная сборка и выпуск ещё требуют проверки |
| Снижение RAM/размера индекса и масштабирование | W112: профиль CJK OCR измерен на конкретном CPU-наборе; исследования продолжаются в четырёх ветках |

Сравнительные замеры и сырые логи остаются локальными; в репозитории — воспроизводимые инструменты и технические решения.

## 0. Два маршрута чтения

| Кто вы | Что читать | Зачем |
|---|---|---|
| Человек, впервые в проекте | 1 → 2 → 3 → 4 → 5 | понять, из чего система состоит и почему так |
| Человек, который хочет фичу | 8 (карта кода) → 7 (инварианты) → 10 (что дальше) | не сломать контракты по дороге |
| Агент, которому дали задачу | 0.1 → 8 → 7 → 9 | сразу попасть в нужный файл и не изобрести четвёртый способ писать в индекс |
| Агент, которому дали «сделай лучше» | README → ROADMAP → исходники затронутого компонента | сначала понять текущий путь выполнения |

### 0.1 Карта для агента, в одном экране

```
run.py ──► core/cli.py ──► core/indexer.py ──► core/store.py ──► index.db
  │            │                  │                  ▲
  │            │                  └── core/extract/ ─┘   (текст файлов)
  │            └── core/search.py ──► core/query.py      (разбор запроса)
  │                     ▲
  └──► core/app.py ──► core/api.py ──► web/minimal.html  (окно по умолчанию)
                       core/api.py ──► web/index.html    (классический вид)
                       core/mcp.py                        (агенты)
                       shell-app/src/main.rs              (нативная оболочка)
```

Три факта, которые экономят час:

1. **Всё ядро — один процесс.** Окно, HTTP-сервер, вотчер и MCP делят один
   `Store` и один кэш векторов. Нет демона, нет второго индекса, нет IPC.
2. **`core/search.py::search_page` — единственный вход в поиск.** CLI, HTTP, MCP
   и UI зовут именно его; разойдись они — разойдётся и выдача. Исключение одно:
   `eval` меряет через `hybrid_search` — ту же ранжировку без фасетов и чипов.
3. **Запись файла в индекс — только через `core/indexer.py::_store_one`.**
   Прямой `INSERT` в `files`/`chunks` даёт строку без чанков, вектора и phash.

## 1. Что это такое

Локальный поиск по файлам и скриншотам. Один SQLite-файл, никакой сети в рантайме,
никакого аккаунта. Индекс лежит в `~/.autofind` (или в `AUTOFIND_HOME`), рядом с
ним — сайдкары, ключ и логи.

```
~/.autofind/
  index.db            схема v12: 19 таблиц, 14 индексов
  index.db-wal/-shm   WAL: читатели не блокируют индексатора
  index.db.bm25.*     постинги BM25 (.pos.npy / .tfs.npy / .meta.npz)
  index.db.nameidx*   сайдкар имён: данные на диске
  vault.key           ключ запечатывания (DPAPI или пароль)
  privacy.json        выключатель и включённые категории
  index-rules.json    правила на корень: исключения, размер
  settings.json       умолчания из `autofind config`
  hotkeys.json        двенадцать клавиш классического вида
```

Одна команда запускает всё, что нужно: `run.py` без аргументов поднимает
нативную оболочку (или pywebview, или браузер — что доступно).

## 1.1 Что изменилось в архитектуре Turbo

```text
scan + privacy → bounded task stream → extract/prepare → transactional persist
                                      └→ cancellation / checkpoint / resume
query → parse → name + lexical + vector → fusion → filter/group/page
            └→ optional scoped evidence-first plan
HTTP / GUI / CLI / MCP → profile owner → same store and index
```

- `core/server_lifetime.py` связывает жизнь сервера, профиль, принятые HTTP-запросы и фоновые задачи; профиль нельзя переиспользовать до безопасного завершения работы.
- `core/index_pool.py`, `index_content.py`, `index_extract.py`, `index_persist.py` и `index_checkpoint.py` разделяют конвейер. Ограниченная очередь, проверка неизменности файла, повтор после сбоя и транзакционная запись защищают индекс.
- `core/store_generation.py` и `core/search_plan.py` дают транзакционные токены кеша и bounded query plan опционально: совместимые настройки остаются по умолчанию.
- `core/store.py` и `index_persist.py` сохраняют результат проверки даты, исключают повторные метаданные и запись неизменённого текста. WAL настраивается только на время реальной индексации при opt-in.
- `native/fuzzy/`, `native/hashing/`, `native/afmask/` — Rust-ядра. `native/quickquery/` — эксперимент CLI, не замена основного пути.
- `core/image_service.py` проверяет права доступа и идентичность файла, ограничивает декодирование и предпросмотр. `web/minimal.js` показывает реальные thumbnails/Quick Look, `web/minimal-screens.js` и `web/app-settings.js` отвечают за настройки; сравнение с Kensaku скрыто без подтверждённой установки.

Подробнее в [архитектурных решениях](docs/decisions.md).

## 2. Путь файла: диск → индекс

Пять стадий, каждая со своим модулем. Порядок важен: фильтры стоят **до** чтения
файла, поэтому «не индексировать» стоит ноль байт I/O.

### 2.1 Обход — `core/scanner.py`

`iter_entries()` отдаёт записи по одной. Что отсекается ещё до открытия файла:

| Фильтр | Где | Что делает |
|---|---|---|
| имена каталогов | `IndexConfig.excluded_dirs` | 20 имён (`.git`, `node_modules`, `dist`, `AppData`, …) не обходятся ни на какой глубине; список заменяется через `autofind config excluded_dirs` |
| ignore-файлы | `core/ignore.py` | `.gitignore`, `.cursorignore`, `.autofindignore` — с той же семантикой, что у git, включая `!` и `**` |
| правила корня | `core/config.py::rules_for_roots` | у каждого корня свои glob-исключения, свои лишние каталоги и свой потолок размера |
| размер | `IndexConfig.max_file_bytes` | по умолчанию 20 МБ; `index-rules.json` поднимает до 1024 МБ на корень |
| бинарь | `core/scanner.py` | расширение решает первым (`KIND_BY_EXT`), медиа уходит в `other` без чтения; остальное проверяется по содержимому — доля управляющих байт в начале файла |

Корни дедуплицируются (`dedupe_roots`), так что папка и её подпапка в одном
списке не дают двойной обход.

### 2.2 Извлечение — `core/extract/`

`extract_text(path, kind)` — одна функция, таблица `EXTRACTORS` решает, кто читает.

| Тип | Модуль | Замечание |
|---|---|---|
| текст, код | `plain.py` | `csv`/`tsv` идут через `delimited.py`: ячейка ищется в контексте строки |
| PDF | `pdf.py` | текстовый слой; скан уходит в OCR только если его разрешили |
| docx, pptx, xlsx, epub, odt, rtf | `office.py`, `docx.py` | без LibreOffice и без внешних бинарей |
| письма | `email.py`, `msgoutlook.py` | `.eml` и `.msg` — один диспетчер, разные читатели |
| архивы | `archive.py` | лимит бюджета: один архив не должен съесть память |
| fb2, mobi, ofd, wps | `fb2.py` | редкие форматы, но дешёвые |
| PST | `pst.py` | настоящие `!BDN` сканируются эвристически, синтетическая фикстура читается полностью |

Картинки идут другим путём (`_extract_image_job`): phash → дедупликация по
sha256 → OCR → визуальный дескриптор. Скриншот, который уже есть в индексе, не
распознаётся второй раз.

### 2.3 Нарезка и векторы — `core/chunker.py`, `core/embed/`

Текст режется на чанки по 1200 символов с перекрытием 200. Перекрытие — не
косметика: без него фраза на границе чанка не находится ни одним каналом.

Эмбеддер выбирается один раз на процесс и кэшируется:

| Эмбеддер | Когда | Цена |
|---|---|---|
| `hashing-384` | по умолчанию, без моделей | слова и 4-граммы, микросекунды |
| `static-e5` | если собран пак | таблица поиска, дистиллированная из e5 |
| `e5-small` (ONNX) | если скачаны веса | настоящая семантика, десятки мс |
| CLIP / layout | картинки | `ClipOnnx` при наличии весов, иначе дескриптор раскладки |

Все они отдают один интерфейс, поэтому пайплайн не ветвится на «какой сейчас».

### 2.4 Запись — `core/indexer.py` → `core/store.py`

`_store_one` пишет строку файла, чанки, FTS-строки, вектор и (для картинок)
phash. Инкрементальность на двух уровнях: по `size+mtime` (дешёвая проверка) и по
sha256 (файл пересохранён, но не изменился).

Транзакция коммитится пачками (`commit_every=1000`) и откатывается целиком, если
запись упала посередине: половина файла в индексе хуже, чем его отсутствие.

### 2.5 Что решает, попадёт ли файл в индекс

Порядок именно такой, и он же — контракт:

```
имя каталога → ignore-файл → правило корня → размер → тип файла
   → privacy-фильтр (11 категорий) → извлечение → чанки → запись
```

`privacy.py` смотрит на путь и на первые байты: кошельки, ключи, пароли, медицина,
финансы, переписка. Категории переключаются, `--allow-sensitive` снимает запрет на
один прогон, `autofind privacy purge` вычищает то, что уже попало.

## 3. Путь запроса: строка → список

### 3.1 Разбор — `core/query.py`

`parse()` превращает строку в `ParsedQuery`: термины, фразы, фильтры, исключения,
подсказки. Никакой модели — грамматика детерминированная, поэтому её можно
тестировать и объяснять.

- `key:value` — фильтр (`type:`, `ext:`, `in:`, `modified:`, `size:`, `lang:`,
  `name:`, `content:`, `tag:`, `sym:`, `ocr:`, `from:`, `subject:`).
- `-word` — исключение **и по пути, и по содержимому**; `-key:value` отрицает фильтр.
- `"фраза"` — слова обязательны и проверяются в исходном порядке.
- `mode:exhaustive` — не top-k, а весь индекс: пул расширяется до `COUNT(*)`.

Естественный язык компилируется в ту же грамматику (`understand()`), поэтому
«найди вчерашние скриншоты» и `type:image modified:yesterday` — один и тот же
запрос. Что компилятор понял, видно чипами: чип можно снять, и запрос станет
честнее, а не загадочнее.

### 3.2 Пять каналов — `core/search.py::_rank`

| Канал | Вес в RRF | Что ловит |
|---|---|---|
| `bm25` | 1.0 | слова в содержимом, FTS5 + in-RAM постинги |
| `vector` | 0.3 (у эмбеддера свой) | смысл: перефразировки, другой язык |
| `fuzzy` | 0.7 | опечатки и аббревиатуры в имени файла |
| `cjk` | 1.0 | китайский, японский, корейский — без пробелов |
| `tri` | 0.55 | опечатки: словарь FTS подсказывает правильный термин, запрос повторяется. Отдельного триграммного индекса нет |

`tri` включается только когда точный канал вернул меньше трёх попаданий: правка
опечатки — это второе чтение того же словаря, и делать её на каждый запрос незачем.

Слияние — Reciprocal Rank Fusion с `k=60`: важен не абсолютный скор, а место в
своём списке. Поэтому канал, который врёт с уверенностью, не топит канал, который
прав, но скромен.

Вектор пропускается, когда лексика уже что-то нашла, фильтров нет и эмбеддер не
семантический: хеш-эмбеддер — это лексический блюр, он переупорядочивает почти
ничего (совпадение top-12 с гейтом и без него — 100% на бенчмарке). С фильтрами он
остаётся: точный канал мог опустеть **после** предиката, и тогда векторы — последняя
надежда на попадание.

### 3.3 Фильтры, группировка, выдача

Фильтры применяются к кандидатам, а не к странице: иначе счётчики фасетов врут.
Чистый фильтр без свободного текста идёт в `_listing` — это список, а не поиск, и
сортировка у него своя.

`search_page()` возвращает не список путей, а страницу с тем, что нужно, чтобы
объяснить себя: `total`, `facets`, `chips`, `hints`, `mode`, `approx`, `collapsed`.
Дубликаты схлопываются по sha256 в окне выдачи, поэтому две копии одного файла не
занимают два места.

## 4. Что лежит на диске: контракт хранения

Схема версионируется через `PRAGMA user_version` = `SCHEMA_VERSION` (сейчас 12).
Читатель, открывший базу старой версии, мигрирует её один раз коротким
записывающим соединением — иначе первый же запрос к `usage` упадёт.

| Группа | Таблицы | Роль |
|---|---|---|
| файлы | `files`, `dirs` | путь, размер, mtime, sha256, kind, phash |
| текст | `file_texts`, `chunks`, `chunks_fts` | содержимое и его нарезка; FTS5 — индекс по чанкам |
| смысл | `file_vectors`, `vectors` | документ — одна бинарная строка вектора на файл (`filebin`, матвек по BLOB); чанки и картинки — mmap-пак `Pack` или `sqlite-vec` по запросу |
| картинки | `images` | размеры, phash, OCR-боксы |
| код | `symbols` | определения: имя, вид, строки |
| личное | `pins`, `saved`, `aliases`, `tags`, `tag_colors`, `notes`, `collections`, `collection_files` | то, что нельзя восстановить переиндексацией |
| поведение | `usage`, `recent_searches` | «что я открываю» и «что я искал» |
| служебное | `meta` | флаги схемы и бэкенда |

Ключевое разделение: **всё, кроме личного слоя, выводимо из файлов**. Переиндексация
не должна трогать `pins`, `tags`, `notes`, `aliases` — это единственные данные,
которые существуют только здесь.

Запечатанный текст (параноидальный режим) начинается с магии `AFS1`; `texts_sealed`
считается по первым четырём байтам блоба, а не по флагу, который можно забыть
выставить.

## 5. Поверхности над одним ядром

Четыре поверхности и один способ их показать: нативная оболочка — не пятая
поверхность, а хост для минимального меню (и запасной pywebview, если её нет).

| Поверхность | Файл | Как попадает в ядро |
|---|---|---|
| Минимальное меню (по умолчанию) | `web/minimal.html`, `minimal.js` | `fetch` в `/api/*` с токеном |
| Классический вид | `web/index.html`, `app.js` | те же маршруты, больше экранов |
| CLI | `core/cli.py`, `run.py` | зовёт `indexer`/`search` напрямую, без HTTP |
| MCP | `core/mcp.py` | 19 инструментов, 3 промпта, 1 ресурс + 2 шаблона |
| — хост: нативная оболочка | `shell-app/src/main.rs` | WebView2 на loopback + мост флагов через env |

HTTP-слой — таблицы, а не цепочка `if`: `GET_ROUTES` (54) и `POST_ROUTES` (41) в
`core/api.py`. Политика маршрута живёт в одной строке, а `core/openapi.py`
описывает тот же набор для клиентов. Добавить маршрут в одном месте и забыть в
другом нельзя — расхождение ловится тестом.

CLI не ходит через HTTP намеренно: `autofind search` на холодную должен работать,
когда сервер не запущен, и не должен зависеть от токена.

## 6. Границы доверия

| Угроза | Ответ | Где |
|---|---|---|
| Чужой сайт дёргает API | токен на загрузку, `X-AutoFind-Token` или `?t=` для `<img>`; `Sec-Fetch-Site` для кросс-сайта | `core/api.py` |
| Токен утёк в старую вкладку | новый токен на каждый запуск | `_new_session_token` |
| GET запускает `.exe` | `/api/open` и `/api/reveal` — только POST; исполняемые расширения отклоняются | `POST_ONLY_ROUTES` |
| Инъекция в инлайн-скрипт | CSP `script-src` с хешами, посчитанными из самого HTML (не зависит от LF/CRLF) | `_inline_script_hashes` |
| Кража индекса с диска | AES-256-GCM, ключ под DPAPI или под паролем (Argon2id, иначе scrypt) | `core/vault.py` |
| Подмена обновления | Ed25519-подпись `SHA256SUMS` против ключа, вшитого в сборку; нет подписи — нет обновления | `core/updater.py`, `core/release_key.py` |
| Агент запускает файл | MCP `open` отказывается от `.exe`, `.bat`, `.ps1`, `.lnk` и родни | `core/mcp.py` |
| Секрет в логе | ключи пишутся owner-only с первого байта; архив экрана — под DPAPI | `core/secretfile.py` |

Чего токен **не** делает: он не защищает от процесса под тем же пользователем.
Тот, кто уже читает ваш профиль, прочитает и `index.db` напрямую. Это записано в
«Известных ограничениях» README, и это не баг, а граница модели угроз.

## 7. Инварианты

Их немного, и каждый оплачен багом. Нарушение — не «стало некрасиво», а конкретный
отказ.

1. **Побочный эффект — только POST.** GET может прийти из `<img>` на чужой
   странице. Новый маршрут, который что-то меняет, идёт в `POST_ROUTES`.
2. **Новый маршрут — в таблицу, не в `if`.** Иначе он либо не существует, либо
   существует без токена.
3. **Файл в индекс — через `_store_one`.** Прямой `INSERT` даёт строку без чанков,
   вектора и phash: файл «есть», но не находится.
4. **Схема — через `SCHEMA_VERSION` + `_migrate`.** Правка `SCHEMA` без версии
   оставляет старые базы без колонки и валит читателя на первом запросе.
5. **Никакого текста в UI мимо `web/i18n.js`.** `test_i18n.py` проверяет паритет
   ключей, пустые значения и `data-i18n`, который ссылается в никуда.
6. **Никакой сети в рантайме.** Скачивание моделей и проверка обновлений —
   единственные исключения, и оба по явной команде.
7. **Секрет не пишется открытым текстом.** Запечатанный блоб начинается с `AFS1`;
   всё, что читает текст, обязано пройти через `_unseal_text`.
8. **Команда CLI — ещё и в `run.py::COMMANDS`.** Иначе `run.py index` уйдёт в
   лаунчер и ответит ошибкой argparse.
9. **Ответ MCP ограничен `max_chars`.** Модель платит за токены; необрезанный
   ответ — это не щедрость, а счёт.
10. **`python.exe` не подменяется вне замороженной сборки.** Иначе обновление
    уносит интерпретатор, которым пользуется кто-то ещё.

## 8. Карта кода: задача → файл

| Задача | Файл | Точка входа |
|---|---|---|
| изменить грамматику запроса | `core/query.py` | `parse`, `_apply_key`, `CHIP_TEMPLATES` |
| изменить ранжирование | `core/search.py`, `search_fusion.py`, `search_ranking.py` | `_rank`, слияние, скоринг |
| ограниченный план запроса | `core/search_plan.py`, `search_candidates.py` | scoped candidates / evidence |
| жизненный цикл сервера | `core/server_lifetime.py`, `core/server_cli.py` | профиль, допуск, завершение |
| индексация / отмена | `core/indexer.py`, `index_pool.py`, `index_checkpoint.py` | очередь, checkpoint/resume |
| транзакционные поколения | `core/store_generation.py` | cache tokens и batching |
| Quick Look и PNG | `core/image_service.py`, `web/minimal.js`, `web/app-preview.js` | bounded preview |
| сравнение Kensaku | `core/kensaku_compare.py`, `web/minimal-screens.js`, `web/app-settings.js` | detection/status/start/stop |
| добавить формат файла | `core/extract/` | `EXTRACTORS` + модуль-читатель |
| изменить обход или игнор | `core/scanner.py`, `core/ignore.py` | `iter_entries`, `IgnoreSet` |
| правила на корень | `core/config.py` | `rules_for_roots` |
| схема и SQL | `core/store.py` | `SCHEMA`, `upsert_file`, `_migrate` |
| маршрут API | `core/api.py` + `core/openapi.py` | `GET_ROUTES`, `POST_ROUTES` |
| инструмент MCP | `core/mcp.py` | `TOOLS` + обработчик |
| команда CLI | `core/cli.py` + `run.py` | `_cmd_*`, `COMMANDS` |
| минимальное окно | `web/minimal.html`, `minimal.js`, `minimal.css` | — |
| классическое окно | `web/index.html`, `app.js`, `app-*.js`, `style.css` | настройки, фильтры, поиск, preview, personal |
| строка интерфейса | `web/i18n.js` | `I18N`, `t()` |
| нативная оболочка | `shell-app/src/main.rs` | `run()`, `parse_hotkey`, `ui_is_russian` |
| быстрый ридер | `native/afnative.c` | `af_wide_path`, `af_read_text_digest` |
| вотчер | `core/watch.py` | `Watcher`, `watch_forever` |
| личный слой | `core/personal.py` | `pin`, `save`, `teach` |
| импорт из чужих программ | `core/importers.py` | `SOURCES`, `read_rules`, `apply_rules` |
| запечатывание | `core/vault.py`, `core/store.py` | `seal`, `_seal_pair` |
| обновление и подпись | `core/updater.py`, `tools/make_release.py` | `check_update`, `apply_update` |
| экранная память | `core/screen_memory.py` | `ScreenMemory.capture_screen`, `.search` |
| OCR | `core/ocr/` | `engine.py`, `languages.py` |
| векторы | `core/vectors.py`, `core/embed/` | `get_embedder`, `Pack`, `knn` |
| замеры | `tools/bench*.py` | результаты хранятся локально |

## 9. Как проверить, что не сломал

```bash
python -m pip install ".[dev]"
python -m pytest -q tests
python -m ruff check .
python -m mypy
npm ci
npm test
cd shell-app && cargo check --locked
```

Проверки проводить на чистом коммите и изолированном профиле; обычную пользовательскую базу не использовать как фикстуру. При изменении native-кода собрать расширение и прогнать его тесты, а не считать пропуски успешными. При изменении UI проверить реальный браузер/WebView2, а не только Node. При изменении записи проверить миграцию, отмену, аварийное завершение, WAL и сохранение личных данных. CI включает Windows 3.11–3.13, Ubuntu smoke, линтеры и Node.

Инструменты: `tools/bench100.py`, `tools/bench_scale.py`, `tools/bench_startup.py`, `tools/core_arch_benchmark.py`, `tools/mcp_value_bench.py`. Сравнивать только одинаковые данные, режимы, число запросов и окружение; результаты остаются локальными.

## 10. Что дальше

Последовательность по риску: сначала стабильный выпуск, затем доказанное ускорение и экономия памяти, затем новые возможности. Статус «готово» означает реализовано и покрыто проверками, а не обещание отсутствия багов в любом окружении.

### Готово в текущей ветке

- Четыре настраиваемых хоткея, сообщение о конфликте регистрации.
- Сохранение пинов, тегов и заметок при распознанном перемещении.
- Порядок слов в кавычках, строгие контентные фильтры, отрицания и оценочные фасеты.
- Опциональное чтение Parquet, ограниченные экстракторы и защита импорта.
- Rust-ускорители fuzzy и hashing с Python-фолбэком, opt-in scoped query plan.
- Bounded pipeline, cooperative cancel/resume, контроль профиля, безопасные кеши, сокращение повторной записи и проверки даты.
- W112 RAM profile: opt-in ограниченные CJK-подбатчи Indra сохранили точные проверенные результаты и снизили пик working set с 1710,2 до 578,6 МиБ (−66%) на одном смешанном скриншоте 4400×3400. Это результат конкретного набора, не универсальная гарантия.
- Волны 113–117 (все opt-in, по умолчанию выключены, флаг — откат): кешированные memoryview-срезы записей name-index дали −13% медианы на 46 запросах и точный паритет выдачи; отложенное декодирование сниппетов малого пула — −5% медианы при побайтно равном ответе; точные ключи маркера новых путей — −2,4% времени свежей индексации 20k; один SQLite savepoint на пакет подготовленных файлов в тихой офлайн-индексации (`index --quiet`) с повтором по файлам при обычном сбое — −29% времени свежей индексации 20k при 4 воркерах и −19% при 1 воркере, паритет строк БД подтверждён; один маркер bm25_content_revision на транзакцию — ещё −4,6% поверх (2,90→2,76 с при 4 воркерах) и −6% времени store. Замеры сделаны на одном синтетическом текстовом корпусе и одной Windows-машине, это не универсальная гарантия.
- Тёмный каталог, PNG с alpha, hover Quick Look, скрытие Kensaku до обнаружения установки.
- Тонкая сборка остаётся удалённой; основной путь установки — полноценный пакет.

### P0 — стабильность и выпуск

| Приоритет | Задача | Критерий готовности |
|---|---|---|
| P0.1 | Закрыть CI нового main | Ruff/mypy, Windows-матрица, Node и Ubuntu smoke зелёные; устранить реальные проблемы, не скрывать тесты. |
| P0.2 | Проверить новый UI на чистой Windows | Первый запуск, поиск, настройки, четыре хоткея, трей, рестарт, PNG и Quick Look; нет визуальных/JS-ошибок. |
| P0.3 | Проверить старые индексы и vault | Резервная копия, откат, операции чтения/записи после миграции, личные данные сохранены, защищённый preview не раскрывает данные. |
| P0.4 | Выпустить воспроизводимый Windows-пакет | Чистый commit, версия согласована, запуск без исходников на чистой машине, проверены подписи/SHA256, в ZIP нет профилей и ключей. |

### P1 — скорость, RAM и размер индекса

| Приоритет | Задача | Критерий готовности |
|---|---|---|
| P1.1 | Профиль поиска и оптимизация p95 | Один репрезентативный набор 100k+ файлов, cold/warm, имя/контент/фильтры/опечатки; сравнение balanced и Max по p50/p95 и качеству, без ухудшения релевантности. |
| P1.2 | Сократить пик и steady-state RAM | Расширить замеры W112 за пределы одного CJK OCR CPU-набора: RSS дерева процессов при запуске, индексации и поиске, тяжёлые документы, другие runtime/model builds и параллельность; выбирать ограничения кешей/очередей по данным. |
| P1.3 | Сократить запись и размер SQLite/sidecar | Считать реальную запись на диск, WAL и размер после checkpoint; сравнить повторную индексацию, rename и неизменившиеся файлы; восстановление после сбоя обязательно. |
| P1.4 | Проверить новые режимы перед дефолтом | A/B, паритет точных результатов, совместимость старой БД, bounded memory, безопасный fallback. Оставить opt-in при регрессии. |
| P1.5 | Инкрементальный watcher | Проверить USN-журнал и альтернативы Windows notification; потеря событий приводит к безопасному resync, съёмные корни не прореживают индекс. |
| P1.6 | Сборка и запуск | Профилировать time-to-ready и footprint упаковки; не жертвовать OCR, privacy и воспроизводимостью ради меньшего ZIP. |

### P2 — качество и новые возможности

| Приоритет | Задача | Критерий готовности |
|---|---|---|
| P2.1 | Улучшить поиск по смыслу | Независимый размеченный корпус RU/EN и сложных запросов; Recall@k/MRR/Success@k и latency; E5/гибрид включать по умолчанию только при доказанной пользе. |
| P2.2 | Масштаб до миллиона файлов | Проверить разбиение, компактные структуры/ANN и хранение на диске; сохранить точные фильтры и измерить качество, RAM и задержку. |
| P2.3 | Удобство каталога | Клавиатурная навигация, доступность, понятные причины отсутствия preview, много форматов и стабильность на узких окнах. |
| P2.4 | Платформы и форматы | Linux/macOS CLI и тесты отдельно от нативного UI; новые экстракторы и поиск истории git только с бюджетами и регрессиями. |
| P2.5 | MCP и ответы с источниками | Локальные ответы со ссылками на файл/строки, ограниченный контекст и явная политика приватности; никаких фоновых облачных запросов. |

### Принципы

- Не публиковать архив из грязного дерева, личную базу, ключи или закрытые сравнительные отчёты.
- Не включать оптимизацию на веру: изменение считается улучшением только после воспроизводимой проверки качества, скорости и ресурсов.
- Не снимать ограничения privacy/preview и не сокращать доказательные фрагменты ради искусственного ускорения.
- Не ломать основной профиль ради исследования: прототипы отдельно, фолбэк и откат доступны.
- Не добавлять облако или телеметрию по умолчанию. AutoFind остаётся локальным индексом и агентским слоем, а не IDE.

## 11. Краткая история

- **AutoFind:** SQLite schema v12, BM25 с mmap-sidecar, компактные векторы, OCR, личный слой и нативное окно WebView2.
- **QA/Fast/Turbo:** ревизия безопасности и корректности, нативные ускорители fuzzy/хеширования, эксперименты с качеством и скоростью.
- **Core:** жизненный цикл сервера, ограниченный конвейер индексации, транзакционные поколения и scoped-план.
- **Core-Write:** подготовка документов, date receipts, пакетирование поколений, optional WAL и сокращение ненужной записи.
- **Turbo Design:** новый тёмный каталог, PNG и Quick Look, условное сравнение Kensaku; исходники интегрированы в main.
- **W112:** отдельный opt-in RAM-профиль с bounded CJK OCR batching; точный паритет зафиксирован для проверенного CPU-пака и конкретного смешанного скриншота, более широкие исследования продолжаются.


## Local R&D W123 (2027-01-02; initially developed in local R&D branches)

- Native filename masks: 28.17 to 7.02 ms for `photo_*.png` (24,576 synthetic rows, 96 exact HTTP comparisons); narrow/unsupported and sealed cases retain existing search. Opt-in listing profiles. [ADR](docs/decisions/native-tab-masks.md)
- First-index privacy scanning: 626.8 to 587.7 ms on 4,096 generated files; 592.5 to 538.7 ms with 96 exclusions, exact index/search parity. Directory-resolved rules are reused per sibling listing. [ADR](docs/decisions/sibling-privacy-scan.md)
- Cancellation during sparse/filtered walks, uncertain watcher stat handling, malformed index/watch roots, missing onboarding folders, and clipboard wildcard protection. No personal index was used for experiments.
- Validation: 2,611 Python tests passed/3 skipped; 317 JS tests passed; Ruff, mypy and independent Rust DLL rebuild passed.


## Local R&D W124 (2027-01-02; initially developed in local R&D branches)

- Exact Rust BM25 scoring: 120k postings 2.304 to 0.471 ms, traced scratch allocations 2.95 MB to 1.1 KB; 80 exact HTTP payloads on synthetic 24k rows (typical broad text examples 14–26% faster, other queries flat). Enabled in R&D launchers, guarded fallback. [ADR](docs/decisions/native-bm25-score.md)
- Metadata-only indexing opt-in: bounded proof of an exhausted queue, 4096 generated media files 685.8 to 376.8 ms and peak indexing tree 162.2 to 59.2 MiB. Mixed queues keep old worker policy; the baseline has tie variance on independently built indexes. [ADR](docs/decisions/local-name-only-batches.md)
- Optional hidden WebView2 memory policy: 449.61 to 398.01 MiB summed WS and 132.71 to 121.83 MiB USS with quiet notifications; same page/document restored. Visible memory is unchanged and 50–100 MiB whole-app target is still open. [ADR](docs/decisions/idle-webview-memory.md)
- Startup doctor streaming: identical integrity report; 127.07 to 85.22 ms, process peak WS 62.85 to 51.22 MiB in isolated test. Startup diagnostics own the index-access reservation; watcher stop cannot apply a partial snapshot; speculative queries yield to indexing. [ADR](docs/decisions/doctor-streamed-sample.md)
- Full suite 2635 Python passed/3 skipped, 317 JS, 11 native shell tests, Ruff/mypy clean, independent native BM25 rebuild byte-identical.


## Local R&D W125 (2027-01-02; initially developed in local R&D branches)

- Two independent exact Rust kernels for Indra. Thumbnail deskew isolated full OCR 8.230→2.130 s; adaptive line reduction 7.119→2.433 ms and 48% lower traced scratch. No model or ranking change. [Deskew](native/indra_deskew/README.md), [line decoder](docs/decisions/native-indra-lines.md).
- Verified lazy recognizers: one synthetic Latin/Cyrillic image indexed 1.802→1.510 s, peak WS 157.09→123.65 MiB, peak USS 121.02→87.65 MiB. Full multilingual workload flat; manual RAM profile. [ADR](docs/decisions/indra-lazy-recognizers.md)
- Combined three-page OCR ABBA 8.072→2.133 s, 208.15→179.37 MiB peak process WS, all 298 scores/boxes/text exactly equal. [Combined result](docs/decisions/indra-combined-w125.md)
- Shared Windows OCR bitmap: sparse primary-tier work 889.59→796.40 ms, all 192 results exact. [ADR](docs/decisions/shared-windows-ocr-bitmap.md)
- Independent technology search: eight actionable hypotheses, source links, rollback and measurements in [R&D backlog](docs/decisions/rd-exploration-2027-01-02.md). Native scanner is a separate next wave.
- Validation: 2676 Python tests passed/3 skipped; 317 JS; Ruff/mypy; 81 combined opt-in tests; independent SHA-identical builds of both DLLs.


## Local R&D W126 (2027-01-02; initially developed in local R&D branches)

- Independent dependency-free Rust Win32 directory reader (ordinary wide local directories only, compact metadata, all-or-none fallback, no MFT or admin requirement). Threshold 512 retains normal small-folder path. Synthetic flat 8192-files ABBA: scan 54.18→55.45 ms (no speedup); Python allocation peak 8.86→1.95 MiB; first IndexJob tree WS 69.76→61.69 MiB, USS 48.88→40.64 MiB. First wall 892.17→789.95 ms, not attributable solely to scanner; nested 32×256 neutral. Exact ordered manifest, persisted rows/search payloads and no-op skip. Enabled in local RAM profile only. [ADR](docs/decisions/native-directory-scanner.md)
- Validation: 2684 Python passed/3 skipped; 317 JS; Ruff/mypy; 44 combined RAM tests; independent DLL build matched.


## Local R&D W127 (2027-01-02; initially developed in local R&D branches)

- Exact narrow scoped BM25: 120k synthetic rows, actual HTTP 9.494→6.506ms and 12.110→7.702ms for verified narrow cases; scoped scratch 1.11MB→16–48KB, 208 exact warm +32 cold FTS comparisons. [ADR](docs/decisions/native-bm25-scope.md).
- Host/runtime-qualified mapped ORT weights: two isolated OCR workers loaded WS 225.92→172.60 MiB, USS161.29→105.54; peak USS232.10→181.24. 72 exact OCR/graph comparisons; retained converted artifact verified, actual indexing parity including lazy mode. No original model or visible-app RAM claim. [ADR](docs/decisions/indra-ort-mmap.md).
- Release auxiliary tray notification with generation-safe UI lifecycle (main unchanged); 3 paired real WebView tests: hidden WS520.94→466.52, USS154.66→139.80; reopened WS529.37→473.74/USS162.34→146.55; one fewer WebView descendant. [ADR](docs/decisions/release-notify-webview.md).
- Official verified SQLite 3.55.0 in explicit app-local isolated launcher (no global Python change, old profile untouched); 75/75 synthetic files, workers/HTTP/CLI/cross-version backups exact. See [provenance and compatibility](native/sqlite-runtime/README.md) and [upstream rare WAL-reset fix](https://www.sqlite.org/wal.html#the_wal_reset_bug).
- Fixed HTTP rejected POST framing: never process rejected body as next request, bound discard of small frame and close connection, reject ambiguous/unsupported/truncated body. Four deterministic defects reproduced on both SQLite versions and fixed; 61 focused cases passed on each.
- FTS idle-merge strategy rejected: total process writes including final compaction +1.06%; no runtime change. [ADR](docs/decisions/fts-idle-merge-rejected.md). Further independent research [backlog](docs/decisions/rd-exploration-2027-01-02-wave127.md).
- Validation: default full suite 2712 passed/3 skipped before HTTP-fix commit, then targeted 61 passed on both runtimes after fix; final patched-runtime full suite 2724 passed/3 skipped; 317 JS, 63 combined search/OCR flag tests, Ruff/mypy, independently rebuilt exact scope DLL, five native notification lifecycle tests and real WebView behavior.


## W128 (2027-01-02)

- Native directory enumeration using FindExInfoBasic on the existing opt-in Windows wide-folder path: 20,480-file synthetic run, raw 22.36 to 7.79 ms (2.87x), full walk -15.3%, first IndexJob -7.3%, no-op -9.0%, neutral working set. Exact persisted data and checked queries. [ADR](docs/decisions/native-scanner-basic.md).
- Exact fused fuzzy mask/exclusion on the real unaligned name-index mmap: 100k synthetic records, dense HTTP query 17.154 to 6.060 ms, single-letter 10.500 to 4.410 ms, traced scorer scratch 7,061,428 to 4,652 bytes. Aligned old-native control 1.739 to 1.233 ms on dense query; sparse queries can be slightly slower. [Details](native/fuzzy/README.md).
- Explicit hidden startup: whole-tree working set 91.65 to 78.18 MiB, first MCP 53.24 to 149.48 ms, repetition ~40 ms. Real shell, exact HTTP/MCP/GUI payloads, including indexed generation change. Open GUI still ~450 MiB. [ADR](docs/decisions/defer-hidden-prewarm.md).
- Atomic vault mode/content/FTS commit on stock SQLite and optional SQLite 3.55.0, rollback tests, pending postings and postcommit cleanup status; reject restore path mismatch before mutation.
- Research rejected: ephemeral file-vector mmap reduced warm private bytes by 5.62 MB but left physical working set flat; cold/steady HTTP latency +42.5%/+37%, additional 5.6 MB writes per generation. No production integration. [Further research](docs/decisions/rd-exploration-2027-01-02-wave128.md).

- Final integrated verification: 2,791 Python passed / 3 skipped; 317 JS passed; Ruff/mypy clean; 81 focused tests and 16 focused SQLite 3.55.0 tests passed after standalone-handler and test-cache isolation corrections.
