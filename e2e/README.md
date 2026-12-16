# E2E-прогон стенда

Скрипты проверяют ванильный PostgreSQL и внешний пулер: установку трёх
одинаковых экземпляров, прямой клиентский путь через сервис `pg-N`, путь через
пулер, запись, PDB, transaction mode и нагрузочный профиль pgbench.
Зависимостей кроме `kubectl` нет — только стандартная библиотека Python 3.11+.

Стенд должен быть поднят заранее (`terraform apply` и `kubectl` с доступом к
кластеру). Namespace фиксирован — `postgresql-lab`; `install` создаёт его сам.
Если секрета `pg-lab` нет, `install` тоже создаст его с новым паролем.
Флаг `--pooler <имя>` ставит внешний пулер из `poolers/`. Доступны `pgdog`,
`odyssey`, `pgdoorman` и `pgcat`; список всегда совпадает с `--help` и таблицей
в [`../poolers/README.md`](../poolers/README.md).

## Запуск

```bash
cd e2e
python3 run.py install                       # три экземпляра PostgreSQL
python3 run.py install --pooler odyssey      # PostgreSQL и Odyssey
python3 run.py pooler  --pooler odyssey      # только пулер и проверка пути
python3 run.py transaction --pooler odyssey \
  --pooler-mode transaction --pooler-pool-size 1   # transaction mode
python3 run.py collect --pooler odyssey      # версия, запись, PDB
python3 run.py load    --pooler odyssey      # TPS и перцентили
python3 run.py all     --pooler odyssey      # install + collect
```

Для каждой реализации команды одинаковые — меняется только `<имя>`:
`pgdog`, `odyssey`, `pgdoorman`, `pgcat`.

`transaction` требует `--pooler-mode transaction` и пул меньше 12 серверных
соединений: `--pooler-pool-size * --pooler-replicas < 12`. При пуле больше
клиентов проверка мультиплексирования ничего бы не доказывала. Для нагрузки в
transaction mode через PgCat добавьте `--load-protocol simple`: prepared
statements в transaction mode он не поддерживает.

`install` идемпотентен: секрет создаётся один раз и переиспользуется, манифесты
применяются повторно. `uninstall` в CLI нет — удаление описано в корневом
README.

`--pooler` ставится на один экземпляр за прогон: пулер смотрит на сервис
`pg-N`, и смешивать в замере несколько upstream нельзя. `pooler` ставит пулер
и сразу проверяет путь; `collect` и `load` только используют уже
поставленный, поэтому после `install --pooler odyssey` их можно запускать
отдельно. Перед сменой реализации старый пулер удаляется: в namespace не
должно остаться двух Deployment, которые оба смотрят на `pg-0`.

## Переменные окружения

| Переменная | По умолчанию | Что задаёт |
|---|---|---|
| `E2E_VARIANTS` | `vanilla` | список вариантов через запятую |
| `E2E_TARGET` | `pg-0` | экземпляр, к которому подключён пулер |
| `E2E_POOLER` | пусто | внешний пулер: `pgdog`, `odyssey`, `pgdoorman`, `pgcat` |
| `E2E_POOLER_REPLICAS` | `3` | реплик внешнего пулера |
| `E2E_POOLER_MODE` | `session` | режим пулинга: `session` или `transaction` |
| `E2E_POOLER_POOL_SIZE` | `90` | серверных соединений на реплику пулера |
| `E2E_LOAD_CLIENTS` | `48` | клиентов pgbench на один генератор |
| `E2E_LOAD_JOBS` | `12` | потоков pgbench на один генератор |
| `E2E_LOAD_SECONDS` | `600` | длительность нагрузки |
| `E2E_LOAD_PAYLOAD_BYTES` | `4096` | размер строки в нагрузке |
| `E2E_LOAD_GENERATORS` | `0` | число подов-генераторов; `0` — по одному на узел без target |
| `E2E_LOAD_PROTOCOL` | `prepared` | протокол pgbench: `simple`, `extended` или `prepared` |
| `E2E_LOAD_PATHS` | `service,pooler` | пути нагрузки: сервис экземпляра и пулер |
| `E2E_READY_TIMEOUT` | `600` | ожидание готовности PostgreSQL и пулера, секунды |
| `E2E_REPORT_DIR` | `artifacts` | каталог отчётов |
| `E2E_RUN_ID` | время запуска | подкаталог отчёта |
| `E2E_CLUSTER_NAME` | `postgres-pooler-e2e` | имя кластера в отчёте |
| `KUBECONFIG` | из окружения | kubeconfig |

Для нагрузочного профиля нужен запас по диску: PVC 20 ГиБ, `shared_buffers`
1 ГБ, `max_connections` 400. Этого хватает на 240 клиентов pgbench и
sustained-нагрузку в течение прогона. Если PVC уже создан меньшего размера,
`kubectl apply` его не расширит: нужен пересозданный стенд или ручное
расширение PVC.

## Что проверяется

- `functional` — `SHOW server_version` на целевом экземпляре, готовность всех
  подов, раскладка по зонам, прямая запись через под и запись через сервис
  `pg-N`. Если пулер поставлен, отдельно проверяется `SELECT 1` через него.
- `pdb` — PDB в namespace: имя, `disruptionsAllowed`, `expectedPods` и
  `currentHealthy`.
- `pooler` — ставит внешний пулер (`--pooler pgdog`, `odyssey`, `pgdoorman` или
  `pgcat`) и ждёт готовности Deployment. Затем через пулер выполняются `SHOW
  server_version`, `CREATE TABLE`, `INSERT` и `SELECT count(*)`: один путь
  проверяет аутентификацию пользователем `lab` и маршрутизацию на выбранный
  экземпляр. Отдельно удаляется один под пулера без grace-периода: клиент
  должен записать через другую реплику, не дожидаясь человека, а Deployment —
  снова стать готовым. Метрики: `install_s`, `pods`, `server_version`, `rows`,
  `t_write_after_kill_s`; инварианты: `ready`, `pods_expected`, `auth`,
  `write`, `write_after_kill`, `pooler_ready_after_kill`.
- `transaction` — ставит пулер в режиме `transaction` (сценарий `pooler`
  выполняется тоже) и проверяет `BEGIN/ROLLBACK` (строка не сохраняется),
  `BEGIN/COMMIT` (сохраняется), затем запускает pgbench с `-M simple` на 12
  клиентов при пуле меньше 12 серверных соединений. Инварианты:
  `rollback_discarded`, `commit_persisted`, `multiplex_finished`,
  `multiplex_transactions`, `multiplex_no_failed`. Метрики
  мультиплексирования: `multiplex_tps`, `multiplex_transactions`,
  `multiplex_failed`, `multiplex_p99_ms`.
- `load` — pgbench через сервис экземпляра: суммарный TPS флота генераторов,
  средняя задержка, p50/p95/p99/p99.9 (худший генератор), число
  failed-транзакций, пики подов и узлов по `kubectl top` и список
  `bottlenecks` (пик выше 85 % лимита). Флаг `client_side_limited` отмечает
  упор генераторов в свой лимит: тогда TPS ограничен клиентом, а не базой.
- `load_pooler` — тот же профиль через пулер. Сравнение с `load` показывает
  цену пулера на одном и том же экземпляре; `pooler_mode` в метриках
  показывает, в каком режиме снят замер.

Нагрузка создаёт схему `e2e` и таблицу `e2e.load` в базе `lab` через целевой
под, а генераторы пишут в неё по сети. Генераторы ставятся на узлы без
целевого пода: если узел один, они окажутся рядом с базой, и TPS будет
занижен. Это видно в `load_nodes` и `target_node` отчёта.

## Отчёты

`artifacts/<run_id>/report.json` и `report.md`. В отчёт попадают адреса подов
и узлов, поэтому каталог в `.gitignore`. Для статьи из `report.md` берутся
таблицы: сводка по сценариям и метрики каждого варианта.

## Устройство

```
run.py              сценарии и CLI
lab/cluster.py      обёртка над kubectl без kubernetes-клиента
lab/config.py       параметры прогона из окружения
lab/load.py         нагрузочный профиль pgbench и разбор его лога
lab/poolers.py      внешние пулеры: спецификация, рендер YAML, установка
lab/report.py       JSON и markdown отчёта
variants/vanilla.py три экземпляра PostgreSQL, SQL, готовность и описание
manifests/postgres/ StatefulSet и сервисы (в корне репозитория)
poolers/<имя>/      манифесты пулеров с подстановками (в корне репозитория)
```

Вариант знает про свои поды, сервис, контейнер и секрет с паролем. Сценарии
работают через этот интерфейс, поэтому новый вариант — один файл в
`variants/` и строка в `CLASSES` в `run.py`. Новая реализация пулера — это
`PoolerSpec` и запись в `POOLERS` в `lab/poolers.py` плюс манифест в
`poolers/<имя>/`.

Манифест пулера рендерится простым `str.replace`, а не `string.Template`: в
комментариях есть `$(kubectl ...)`, и `Template` счёл бы это битой
подстановкой. Общие подстановки `${PG_POOL_MODE}` и `${PG_POOL_SIZE}` задают
режим и размер пула; остальные имена у каждой реализации свои и перечислены в
`PoolerSpec.placeholders`; рендер падает, если в манифесте остался
неподставленный `${...}`. Пароль подставляется по-разному: PgDog и PgCat
получают JSON-строку (`json.dumps`, экранирование совпадает с TOML), Odyssey
— строку в двойных кавычках (его лексер не умеет вернуть `"` в значение),
PgDoorman — SCRAM-SHA-256-верификатор, потому что открытый пароль он для
клиента не принимает.
