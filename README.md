# БАРБЕРОПТ

внутреннее приложение для учёта склада, смен, выручки и вознаграждений мастеров. цель проекта состоит в том, чтобы сократить объём ручной работы фаундера и использовать уже внесённые в DIKIDI данные там, где их полнота и доступность подтверждены.

| документ | содержание |
| --- | --- |
| [текущее состояние](docs/CURRENT_STATE.md) | этап, статус работ и следующий шаг |
| [требования к продукту](docs/PRODUCT.md) | бизнес-контекст, роли, склад, смены, финансы и ограничения |
| [решения и риски](docs/DECISIONS.md) | принятые правила, предварительные варианты, гипотезы и вопросы владельцу |
| [архитектура](docs/ARCHITECTURE.md) | приложение, PostgreSQL, права и интеграционный контракт DIKIDI |
| [технический фундамент](docs/tasks/FOUNDATION-01.md) | область этапа, задания, проверки и статус приёмки |
| [исследование DIKIDI](docs/tasks/DIKIDI-01.md) | задание, критерии проверки и инструкция для API-ключа |
| [отчёт DIKIDI-01](docs/DIKIDI_API_RESEARCH.md) | проверенные источники, доступность данных, варианты автоматизации, расходы и открытые блокеры |
| [браузерная интеграция DIKIDI](docs/DIKIDI_BROWSER_STAGE2.md) | пилот, источники, ограничения и проверка этапа 2 |
| [эксплуатационная готовность DIKIDI](docs/DIKIDI_STAGE3.md) | данные, управление синхронизацией, проверка и будущий запуск |
| [проверка сети DIKIDI](docs/DIKIDI_STAGE4.md) | филиалы, визиты, камуфляж и план автономного серверного входа |
| [складской backend](docs/INVENTORY_01.md) | проведение операций, права, OpenAPI, подготовка каталога и локальное демо |
| [каталог и камуфляж](docs/INVENTORY_02.md) | подготовка ассортимента, розница, открытые упаковки, подтверждение процедур, расчёт и демо |
| [рабочие смены и отчёт](docs/SHIFTS_01.md) | приход, нарушения, отчёт из DIKIDI и склада, вознаграждение, API и контрольная смена |
| [взаиморасчёты и выплаты](docs/FINANCE_01.md) | финансовый журнал, начисления, выплаты, авансы, аналитика и серверный контракт заработка |
| [правила проекта](AGENTS.md) | роли в разработке, допуски и порядок ведения документов |
| [передача проекта](docs/HANDOVER.md) | вход в проект для нового исполнителя или управляющего чата |

## локальный запуск

команды выполняются из корня проекта. для приведённого запуска нужны macOS на Apple Silicon, `uv` с Python 3.12, Node.js 24 и npm. пример поднимает две локальные базы PostgreSQL 17.12 и загружает только вымышленные данные. файл подключения создаётся во временной папке с правами `0600`.

### PostgreSQL и backend

```bash
uv sync --project backend --locked
barberopt_pg_dir="$(mktemp -d /tmp/barberopt-pg.XXXXXX)"
barberopt_pg_package="$(npm pack --silent --pack-destination "$barberopt_pg_dir" '@embedded-postgres/darwin-arm64@17.12.0-beta.19')"
tar -xzf "$barberopt_pg_dir/$barberopt_pg_package" -C "$barberopt_pg_dir"
uv run --project backend --locked python backend/scripts/local_postgres.py \
  --bin-dir "$barberopt_pg_dir/package/native/bin" \
  --state-dir "$barberopt_pg_dir/cluster"
source "$barberopt_pg_dir/cluster/env.sh"
uv run --project backend --locked alembic -c backend/alembic.ini upgrade head
uv run --project backend --locked python -m barberopt.bootstrap
uv run --project backend --locked python -m barberopt.integrations.demo --organization barberopt-demo
uv run --project backend --locked uvicorn barberopt.main:create_app \
  --factory --host 127.0.0.1 --port 8000 --no-access-log
```

bootstrap попросит задать демонстрационный пароль длиной от 12 символов в терминале. используются аккаунты `owner@barberopt.test`, `admin@barberopt.test` и `master@barberopt.test`. повторный запуск bootstrap сохраняет существующие учётные записи. при повторном импорте сохраняется число филиалов и смен.

при наличии своего изолированного PostgreSQL задай `BARBEROPT_ENVIRONMENT=local` и `BARBEROPT_DATABASE_URL` с драйвером `postgresql+psycopg` и loopback-адресом. в `compose.yaml` есть конфигурация локального контейнера PostgreSQL. она требует `BARBEROPT_DB_PASSWORD`. тестам нужен отдельный DSN `BARBEROPT_TEST_DATABASE_URL`.

### технический веб и PWA

в соседнем терминале запусти сборку и её локальный предпросмотр.

```bash
npm --prefix frontend ci
npm --prefix frontend run build
npm --prefix frontend run preview
```

открой [локальное приложение](http://127.0.0.1:4173) в Chrome и войди под одной из демонстрационных ролей. предпросмотр проксирует API на `127.0.0.1:8000`. для разработки доступен `npm --prefix frontend run dev` на порту 5173. оболочка PWA проверяется на собранной версии.

серверные проверки процесса и базы открываются по [health](http://127.0.0.1:8000/api/v1/health) и [readiness](http://127.0.0.1:8000/api/v1/readiness). для остановки используй Ctrl+C в терминалах серверов и команду `pg_ctl … stop`, напечатанную скриптом локальной базы.

## автоматические проверки

запусти проверки в терминале с окружением локальной базы. команда `source` с точным путём выводится при её запуске.

```bash
(cd backend && uv run --locked ruff check . && uv run --locked ruff format --check .)
(cd backend && uv run --locked pytest)
uv run --project backend --locked alembic -c backend/alembic.ini check
npm --prefix frontend run build
npm --prefix frontend run test:smoke
```

браузерный smoke по умолчанию использует вымышленный HTTP-источник. для прогона с живым локальным backend и предпросмотром задай `BARBEROPT_SMOKE_URL` и введённый при bootstrap пароль в `BARBEROPT_SMOKE_PASSWORD` только в окружении тестового процесса. для Chrome по нестандартному пути задай `BARBEROPT_CHROME_PATH`.

[GitHub Actions](.github/workflows/verify.yml) запускается вручную и использует синтетическую PostgreSQL, Ruff, Alembic, pytest, сборку frontend и Chrome smoke. перед первым запуском проверь остаток включённой квоты Actions у владельца. публикация `main` workflow не запускает.

## запуск DIKIDI

подключение филиала, повторный вход, локальный `dispatch`, резервный импорт и подготовка Railway описаны в [отчёте DIKIDI-03](docs/DIKIDI_STAGE3.md#4-рабочие-сценарии). плановые задачи включаются отдельным параметром worker. для локальных проверок без рабочих данных используй тесты из предыдущего раздела.

## проверка склада

после миграций подготовь отдельную складскую демо-организацию явной командой.

```bash
uv run --project backend --locked python -m barberopt.inventory.demo --chairs-per-branch 2
```

для входа используй `inventory-owner@barberopt.test` и пароль, заданный в терминале. API-контракт в локальном режиме доступен по [OpenAPI](http://127.0.0.1:8000/openapi.json). поступление, выдача, инвентаризация и роли описаны в [отчёте INVENTORY-01](docs/INVENTORY_01.md). учебная организация на подготовленном каталоге, розничные цены и рабочие примеры камуфляжа описаны в [отчёте INVENTORY-02](docs/INVENTORY_02.md).

## проверка рабочего дня

сценарий смены использует отдельную локальную PostgreSQL и синтетические наблюдения DIKIDI. подготовь `BARBEROPT_TEST_DATABASE_URL` по [инструкции запуска](#локальный-запуск) и выполни штатный тест.

```bash
uv run --project backend --locked pytest -q \
  backend/tests/test_workday_inventory.py::test_full_workday_1880_and_no_repeat_stock
```

контракты API, разбивка заработка и состояние приёмки описаны в [отчёте SHIFTS-01](docs/SHIFTS_01.md).

## проверка финансов

сценарии создают синтетические смены, отчёты, складские факты и финансовые записи в отдельных тестовых схемах. подготовь `BARBEROPT_TEST_DATABASE_URL` по [инструкции запуска](#локальный-запуск).

```bash
uv run --project backend --locked pytest -q \
  backend/tests/test_finance_accrual.py backend/tests/test_finance_accrual_migration.py
```

контракты начислений, выплат, финансового обзора и личного заработка описаны в [отчёте FINANCE-01](docs/FINANCE_01.md).
