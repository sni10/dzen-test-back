# dzen-test-back

[![CI](https://github.com/sni10/dzen-test-back/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/sni10/dzen-test-back/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/sni10/dzen-test-back?sort=semver)](https://github.com/sni10/dzen-test-back/releases)
[![Tests](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fsni10%2Fdzen-test-back%2Fbadges%2Ftests.json)](https://github.com/sni10/dzen-test-back/actions/workflows/ci.yml)
[![Coverage](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fsni10%2Fdzen-test-back%2Fbadges%2Fcoverage.json)](https://github.com/sni10/dzen-test-back/actions/workflows/ci.yml)
[![Docker image](https://img.shields.io/badge/image-ghcr.io%2Fsni10%2Fdzen--test--back-2496ED?logo=docker&logoColor=white)](https://github.com/sni10/dzen-test-back/pkgs/container/dzen-test-back)
[![Last commit](https://img.shields.io/github/last-commit/sni10/dzen-test-back)](https://github.com/sni10/dzen-test-back/commits/main)

[![Python](https://img.shields.io/badge/python-3.14-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Django](https://img.shields.io/badge/django-6.1-092E20?logo=django&logoColor=white)](https://www.djangoproject.com/)
[![DRF](https://img.shields.io/badge/drf-3.18-A30000)](https://www.django-rest-framework.org/)
[![Strawberry GraphQL](https://img.shields.io/badge/strawberry_graphql-0.341-E10098?logo=graphql&logoColor=white)](https://strawberry.rocks/)
[![PostgreSQL](https://img.shields.io/badge/postgresql-18-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Redis](https://img.shields.io/badge/redis-8-DC382D?logo=redis&logoColor=white)](https://redis.io/)
[![Celery](https://img.shields.io/badge/celery-5.7-37814A?logo=celery&logoColor=white)](https://docs.celeryq.dev/)
[![uv](https://img.shields.io/badge/uv-managed-DE5FE9?logo=uv&logoColor=white)](https://docs.astral.sh/uv/)

Бэкенд «SPA-комментарии»: древовидные комментарии с CAPTCHA, вложения, обновления
в реальном времени по WebSocket, модерация, поиск.

Стек: Python 3.14, Django 6, DRF, Strawberry GraphQL, Centrifugo (WebSocket), PostgreSQL 18
(и полнотекстовый поиск), Redis, Celery (брокер — Redis), JWT, Caddy, Docker.
Фронтенд: [dzen-test-front](https://github.com/sni10/dzen-test-front) (Vue 3).

> В работе.

## Ссылки

| Что | Где |
|---|---|
| Рабочий сайт | https://comments.185-233-44-60.sslip.io |
| REST API: Swagger UI | https://comments.185-233-44-60.sslip.io/api/docs/ |
| REST API: схема OpenAPI | https://comments.185-233-44-60.sslip.io/api/schema/ |
| GraphQL (в браузере — GraphiQL) | https://comments.185-233-44-60.sslip.io/graphql |
| GraphQL-схема | [schema.graphql](schema.graphql) |
| Схема БД (PostgreSQL) | [db/schema.sql](db/schema.sql) |
| Состояние сервиса | https://comments.185-233-44-60.sslip.io/api/health/ |
| Нагрузочный тест | [loadtest/README.md](loadtest/README.md) |

### Примеры запросов

Первая страница ленты (25 заглавных комментариев, новые сверху) с первыми ответами:

```bash
curl -s https://comments.185-233-44-60.sslip.io/graphql \
  -H 'Content-Type: application/json' \
  -d '{"query": "{ comments(page: 1, sort: CREATED_AT_DESC) { totalCount pageCount items { id userName text createdAt repliesCount replies(first: 3) { items { id userName text } } } } }"}'
```

Поиск по словоформам с подсветкой:

```bash
curl -s https://comments.185-233-44-60.sslip.io/graphql \
  -H 'Content-Type: application/json' \
  -d '{"query": "{ search(query: \"комментарий\") { totalCount items { highlight comment { id userName } } } }"}'
```

Статистика и проверка сервиса:

```bash
curl -s https://comments.185-233-44-60.sslip.io/graphql \
  -H 'Content-Type: application/json' -d '{"query": "{ stats { comments ufo shadowed } }"}'
curl -s https://comments.185-233-44-60.sslip.io/api/health/   # {"status":"ok","db":true,"cache":true}
```

Публикация комментария (REST): получить CAPTCHA, затем отправить форму с её ключом и текстом с картинки.
Cookie нужна: по ней гость узнаётся как автор. CAPTCHA нужна только гостям: вошедший пользователь (заголовок
`Authorization: Bearer`) уже прошёл её при регистрации.

```bash
curl -s -c jar -b jar https://comments.185-233-44-60.sslip.io/api/captcha/
# {"key": "...", "image": "data:image/png;base64,..."} — текст с картинки вводится в captcha_answer
curl -s -c jar -b jar https://comments.185-233-44-60.sslip.io/api/comments/ \
  -H 'Content-Type: application/json' \
  -d '{"user_name": "Anonym", "email": "anonym@example.com", "text": "Hello, <strong>world</strong>",
       "captcha_key": "<key>", "captcha_answer": "<текст с картинки>"}'
```

## Схема БД

PostgreSQL 18, сортировка строк по ICU (без учёта регистра, как ждёт лента). Полная схема со всеми индексами —
[db/schema.sql](db/schema.sql).

Диаграмма таблиц (включая служебные таблицы Django; снята до переезда с MySQL, таблицы и связи те же):

![Схема БД](db/schema.svg)

Та же диаграмма в PNG — [db/schema.png](db/schema.png).

Индексы ленты — под каждую сортировку: `(parent_id, created_at | user_name | email, id, is_shadowed)`; ветка
читается по `(root_id, created_at, id)`; поиск — GIN-индекс по колонке `search`. Почему так — в [отчёте нагрузочного теста](loadtest/README.md).

## Локальный запуск (Docker)

Compose поднимает всё приложение вместе с SPA, поэтому оба репозитория клонируются рядом:

```bash
git clone https://github.com/sni10/dzen-test-back.git
git clone https://github.com/sni10/dzen-test-front.git
cd dzen-test-back
cp .env.example .env
docker compose up --build
```

Откройте **http://localhost:8080**. Caddy отдаёт SPA и API с одного адреса, как в продакшене:

| Путь | Куда |
|---|---|
| `/graphql` | GraphQL (чтение комментариев, голоса, закладки, модерация, поиск; в браузере — GraphiQL) |
| `/api/...` | REST: CAPTCHA, публикация комментариев, предпросмотр, health; Swagger на `/api/docs/` |
| `/api/auth/...` | JWT: `register/`, `login/` (по имени или e-mail), `refresh/`, `logout/`. Access-токен (15 мин) передаётся в `Authorization: Bearer`; refresh-токен (7 дней, меняется при каждом обновлении) хранится в httpOnly-cookie |
| `/api/live/token/` | Токен для WebSocket (Centrifugo): гость — по cookie, пользователь — по `Authorization: Bearer`; в токене каналы, которые ему можно получать. Не чаще 20 раз в минуту с IP |
| `/connection/websocket` | WebSocket (Centrifugo): события `comment.created`, `comment.updated`, `comment.score`, `attachment.updated` приходят на все открытые страницы; теневые — только автору и модераторам. До 10 сокетов на человека, 2000 всего |
| `/media/...`, `/admin/`, `/static/...` | Django |
| всё остальное | SPA (nginx из dzen-test-front) |

Фоновая работа идёт в контейнере `worker` (Celery, очередь в Redis, база 1): прикреплённое изображение
сначала сохраняется (`status: processing`), затем вписывается в 320×240 и пересохраняется (`ready`).

Администратор: `docker compose exec app python manage.py createsuperuser`.

**Поиск** (GraphQL `search(query)`, словоформы русского и английского, подсветка совпадений, новые сверху) —
полнотекстовый поиск PostgreSQL. Колонка `search` (`tsvector`: основы слов текста и имя автора) вычисляется
самой базой при каждом сохранении, поэтому новый или отмодерированный комментарий ищется сразу.

**Нагрузочный тест** (локально на миллионе комментариев и на проде) — как запустить и результаты:
[loadtest/README.md](loadtest/README.md).

PostgreSQL доступен на `127.0.0.1:5433` (пользователь и пароль из `.env`).

## Git и релизы

- `main` — релизы, `dev` — интеграция, `feature/*` / `fix/*` — рабочие ветки, сливаются в `dev` через pull request.
- Сообщения коммитов — по [Conventional Commits](https://www.conventionalcommits.org/) (проверяется в CI).
- CI (`.github/workflows/ci.yml`): проверка коммитов и тесты на PostgreSQL для каждого push и pull request в
  `main`/`dev`; при push в `main` — автоматический семантический тег `vX.Y.Z`, GitHub Release и Docker-образ
  `ghcr.io/sni10/dzen-test-back:<sha>` / `:vX.Y.Z`.
