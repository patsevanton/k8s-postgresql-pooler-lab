# k8s-postgresql-pooler-lab

## Введение

Стенд проверяет внешние пулеры PostgreSQL в Kubernetes на нейтральном
upstream. Вместо управляемого кластера с оператором здесь три одинаковых
ванильных PostgreSQL, поднятых обычными YAML-манифестами, и пулер между
клиентом и одним из экземпляров.

Четыре оператора — CloudNativePG, Zalando, Percona и StackGres — из стенда
убраны намеренно. У каждого из них пулер встроенный и всегда pgBouncer:
сравнить на них PgDog, Odyssey, PgDoorman или PgCat нельзя, потому что
оператор не пустит чужой пулер на место родного и не сопровождает его.
Без оператора единственная переменная в замере — сам пулер.

### Вопросы, на которые отвечает статья

1. **Даёт ли внешний пулер прирост TPS** по сравнению с прямым подключением к
   PostgreSQL?
2. **Что происходит с хвостом задержки** при подключении через пулер?
3. **Во что упирается стенд** — в пулер, в PostgreSQL или в генераторы
   нагрузки?
4. **Различаются ли четыре реализации** между собой?
5. **Что происходит с клиентами**, когда удаляют под пулера?
6. **Одинаковы ли требования** к установке и аутентификации у реализаций?

Ответы — в заключении, после разбора стенда и результатов прогона.

## Что разворачивается

Один StatefulSet `pg` в namespace `postgresql-lab` создаёт три одинаковых
экземпляра `pg-0`, `pg-1`, `pg-2` с образом `postgres:18.7-bookworm` и одними
настройками. У каждого пода свой Service, поэтому пулер подключается к
конкретному экземпляру, а не к балансировщику поверх трёх разных баз.

| Объект | Что это | Адрес |
|---|---|---|
| StatefulSet `pg` | три самостоятельных PostgreSQL, без репликации | поды `pg-0`…`pg-2` |
| Service `pg-0` | конкретный экземпляр для пулера и прямых проверок | `pg-0.postgresql-lab.svc.cluster.local:5432` |
| Service `pg-1`, `pg-2` | остальные экземпляры | `pg-N...:5432` |
| Service `pg-headless` | штатный headless-сервис StatefulSet | DNS подов |
| Deployment `pgdog` | внешний пулер, три реплики | `pgdog.postgresql-lab.svc.cluster.local:6432` |
| Deployment `odyssey` | внешний пулер, три реплики | `odyssey.postgresql-lab.svc.cluster.local:6432` |
| Deployment `pgdoorman` | внешний пулер, три реплики | `pgdoorman.postgresql-lab.svc.cluster.local:6432` |
| Deployment `pgcat` | внешний пулер, три реплики | `pgcat.postgresql-lab.svc.cluster.local:6432` |

В namespace стоит только один из пулеров: реализации не смешиваются, иначе
замер перестаёт быть сравнением на одинаковых условиях.

Репликации, Patroni и автоfailover здесь нет: каждый экземпляр — отдельная
база со своими данными. Стенд отвечает на вопрос «как ведёт себя пулер», а не
«как оператор переживает отказ». Поэтому пулер по умолчанию смотрит на
`pg-0`; переключить его на другой экземпляр можно флагом `--target pg-1` в
e2e или правкой `${PG_UPSTREAM_HOST}` в манифесте.

Настройки PostgreSQL подобраны под нагрузочный профиль: `max_connections=400`,
`shared_buffers=1GB`, PVC 20 ГиБ. По умолчанию пулер работает в `session` и
держит до 90 серверных соединений на реплику: три реплики пулера и 240
клиентов pgbench дают запас. Режим `transaction` включается флагом
`--pooler-mode transaction`, а размер пула — `--pooler-pool-size`: манифесты
получают их через `${PG_POOL_MODE}` и `${PG_POOL_SIZE}`. Сценарий
`transaction` проверяет атомарность транзакций и мультиплексирование на пуле
меньше числа клиентов; отдельного сравнительного замера TPS в этом режиме
пока нет.

## Требования

- Авторизованный `yc` CLI и права создавать сеть, кластер Kubernetes,
  сервисные аккаунты и IAM-привязки в каталоге.
- Terraform 1.5+.
- `kubectl`; Helm для рабочих нагрузок не нужен.
- `envsubst` и `jq` — только для ручной установки пулера по этому README;
  e2e обходится без них.
- Квоты Yandex Cloud на шесть узлов 4 vCPU / 32 ГБ и один мастер Kubernetes.
- Платные ресурсы: узлы, балансировщик, статичный публичный IP и диски
  мониторинга.

## Быстрый старт

```bash
export YC_TOKEN=$(yc iam create-token)
export YC_CLOUD_ID=$(yc config get cloud-id)
export YC_FOLDER_ID=$(yc config get folder-id)

cd terraform
cp terraform.tfvars.example terraform.tfvars
terraform init
terraform plan
terraform apply
```

`terraform.tfvars` в `.gitignore`: там может оказаться `folder_id` и ваш
домашний адрес. Перед применением сузьте `admin_cidrs` до своего IP — по
умолчанию Kubernetes API открыт всему интернету. Имя кластера по умолчанию —
`postgres-pooler-lab`, в примере `terraform.tfvars` — `postgres-pooler-e2e`.

Kubeconfig:

```bash
yc managed-kubernetes cluster get-credentials \
  --id "$(terraform -chdir=terraform output -raw cluster_id)" \
  --external --force
kubectl get nodes -o wide
```

Узлы распределяются по трём зонам, по два в каждой: `terraform` допускает
только `ru-central1-a`, `ru-central1-d` и `ru-central1-e`. Control plane
зональный, поэтому отказ зоны с мастером стенд не покрывает.

## PostgreSQL без оператора

Namespace и пароль создаются один раз. Пароля в манифестах нет:

```bash
kubectl create namespace postgresql-lab
kubectl create secret generic pg-lab -n postgresql-lab \
  --from-literal=username=lab \
  --from-literal=password="$(openssl rand -base64 24)"
```

Затем применяются манифесты:

```bash
kubectl apply -f manifests/postgres/postgres.yaml
kubectl rollout status statefulset/pg -n postgresql-lab --timeout=600s
kubectl get pods,pvc -n postgresql-lab
```

Официальный образ делает пользователя `lab` суперпользователем, поэтому
отдельной роли `postgres` в стенде нет. Все поды стартуют параллельно
(`podManagementPolicy: Parallel`), каждый получает свой PVC `data-pg-N` и
раскладывается в отдельную зону (`topologySpreadConstraints`,
`DoNotSchedule`). Если зона недоступна, под останется `Pending` — это лучше,
чем посадить два экземпляра рядом и потерять площадку.

Проверка прямого пути:

```bash
kubectl exec -n postgresql-lab pg-0 -- \
  psql -U lab -d lab -c 'select version(), inet_server_addr()'
```

## Внешние пулеры

Пулер ставится YAML-манифестом из `poolers/<имя>/`. В каждом файле есть
подстановки, потому что upstream, число реплик и пароль зависят от прогона.
e2e рендерит их сам; вручную это делается через `envsubst`.

| Реализация | Образ | Манифест | Команда e2e |
|---|---|---|---|
| PgDog | `ghcr.io/pgdogdev/pgdog:v0.1.68` | [`poolers/pgdog/pgdog.yaml`](poolers/pgdog/pgdog.yaml) | `--pooler pgdog` |
| Odyssey | `ghcr.io/yandex/odyssey:1.5.5` | [`poolers/odyssey/odyssey.yaml`](poolers/odyssey/odyssey.yaml) | `--pooler odyssey` |
| PgDoorman | `ghcr.io/ozontech/pg_doorman:v3.12.0` | [`poolers/pgdoorman/pgdoorman.yaml`](poolers/pgdoorman/pgdoorman.yaml) | `--pooler pgdoorman` |
| PgCat | `ghcr.io/postgresml/pgcat:v1.2.0` | [`poolers/pgcat/pgcat.yaml`](poolers/pgcat/pgcat.yaml) | `--pooler pgcat` |

### Отличительные характеристики

Основной замер и таблица результатов ниже — в режиме `session`. Для
`transaction` есть отдельный сценарий проверки, но сравнительных чисел по нему
пока нет; отличия ниже собраны из документации проектов, а не из живого
прогона.

| Реализация | Язык | Режимы | Prepared statements в `transaction` | Админка и метрики | Чем выделяется |
|---|---|---|---|---|---|
| PgDog | Rust | `session`, `transaction` | да: глобальный кэш и переименование операторов | admin-БД, OpenMetrics, OTEL | сохраняет `SET` и параметры сессии в `transaction`; балансировка чтения, шардирование, LISTEN/NOTIFY |
| Odyssey | C | `session`, `transaction` | да: `pool_reserve_prepared_statement yes` | консоль `SHOW`/`reload`, Prometheus через отдельный exporter | PAM/LDAP, TLS, online restart, автоматический rollback брошенных транзакций |
| PgDoorman | Rust | `session`, `transaction` | да, включая анонимные с кэшем планов | Prometheus `/metrics`, admin-`SHOW`, web-UI | координатор пула, Patroni fallback, graceful binary upgrade, JWT/PAM |
| PgCat | Rust | `session`, `transaction` | нет: документация советует `SET LOCAL` и `pg_advisory_xact_lock` | admin-БД `pgbouncer`/`pgcat`, Prometheus | read/write split, шардирование и mirroring (experimental); проект заморожен |

Общие параметры по умолчанию одинаковы у всех: три реплики, порт `6432`,
режим `session`, пул 90 серверных соединений на реплику, PDB
`maxUnavailable: 1` и spread по зонам с `matchLabelKeys: [pod-template-hash]`.
Режим и размер пула можно переопределить флагами `--pooler-mode` и
`--pooler-pool-size`. Последнее важно при раскатке: без ключа в расчёт
попадают ещё не удалённые поды старого ReplicaSet, и после их удаления три
реплики остаются в двух зонах (2 + 1 + 0).

Ручная установка на примере PgDog:

```bash
export PG_NAMESPACE=postgresql-lab
export PGDOG_IMAGE=ghcr.io/pgdogdev/pgdog:v0.1.68
export PGDOG_REPLICAS=3
export PG_UPSTREAM_HOST=pg-0.postgresql-lab.svc.cluster.local
export PG_POOL_MODE=session
export PG_POOL_SIZE=90
export PGDOG_USER_CREDENTIAL="$(kubectl -n postgresql-lab get secret pg-lab \
  -o jsonpath='{.data.password}' | base64 -d | jq -Rs .)"
envsubst < poolers/pgdog/pgdog.yaml | kubectl apply -f -
kubectl rollout status deployment/pgdog -n postgresql-lab --timeout=300s
```

У остальных реализаций имена переменных свои (`ODYSSEY_IMAGE`,
`PGDOORMAN_REPLICAS`, `PGCAT_IMAGE` и т.д.) — полный список в шапке каждого
манифеста и в `PoolerSpec.placeholders`. Общие для всех подстановки —
`${PG_NAMESPACE}`, `${PG_UPSTREAM_HOST}`, `${PG_POOL_MODE}` и
`${PG_POOL_SIZE}`. Пароль подставляется по-разному:

- **PgDog и PgCat** — JSON-строкой (`jq -Rs .`). Экранирование JSON и TOML для
  кавычек и обратных косых черт совпадает, поэтому пароль с спецсимволами не
  ломает конфиг.
- **Odyssey** — строкой в двойных кавычках. Лексер Odyssey возвращает `\"`
  как кавычку, но не умеет вернуть двойную кавычку в значение, поэтому пароль
  с `"` или переводом строки не подходит. Стенд генерирует URL-safe пароль, и
  ограничение не мешает.
- **PgDoorman** — SCRAM-SHA-256-верификатором: открытый пароль для клиента он
  не принимает. Верификатор считает e2e из секрета `pg-lab`; при ручной
  установке его нужно посчитать заранее (`e2e/lab/poolers.py`).

Что задано в манифестах и почему:

- `replicas: 3` и `pool_size = 90` — 3 × 90 = 270 серверных соединений на 240
  клиентов pgbench;
- `mode = "session"` — профиль держит постоянные соединения;
- порт `6432`, а не `5432`: клиент и e2e берут его из спецификации пулера;
- readiness/liveness — либо HTTP-эндпоинт (PgDog), либо `pg_isready`/TCP;
- PDB `maxUnavailable: 1`, чтобы при трёх репликах всегда оставались две;
- spread по зонам с `matchLabelKeys: [pod-template-hash]`;
- `${PG_UPSTREAM_HOST}` — сервис конкретного экземпляра, а не общий
  балансировщик: иначе замер смешивал бы три разные базы.

Клиент ходит на `<пулер>:6432`; прямой путь — на `pg-N:5432`. TLS в стенде не
настроен, клиенты используют `sslmode=disable`.

## E2E-прогон

Сценарии собраны в [`e2e/`](e2e/README.md); зависимостей кроме `kubectl` нет —
стандартная библиотека Python 3.11+. Стенд должен быть поднят заранее.

```bash
cd e2e
python3 run.py install                       # три экземпляра PostgreSQL
python3 run.py install --pooler odyssey      # PostgreSQL и Odyssey
python3 run.py pooler  --pooler odyssey      # только пулер и проверка пути
python3 run.py transaction --pooler odyssey \
  --pooler-mode transaction --pooler-pool-size 1   # проверка transaction
python3 run.py collect --pooler odyssey      # версия, запись, PDB
python3 run.py load    --pooler odyssey      # TPS и перцентили
python3 run.py all     --pooler odyssey      # install + collect
```

Вместо `odyssey` подставляется `pgdog`, `pgdoorman` или `pgcat`: команды не
меняются. `--pooler` ставится на один экземпляр за прогон: пулер смотрит на
сервис `pg-N`, и смешивать в замере несколько upstream нельзя. `install` и
`pooler` ставят пулер; `collect` и `load` только используют уже поставленный.
Сценарий `transaction` сам переустанавливает пулер с указанными `--pooler-mode`
и `--pooler-pool-size`, затем проверяет `BEGIN/ROLLBACK`, `BEGIN/COMMIT` и
мультиплексирование: 12 клиентов pgbench при пуле меньше 12 серверных
соединений. Нагрузку в transaction mode можно снять отдельно:
`python3 run.py load --pooler <имя> --pooler-mode transaction --pooler-pool-size 1`
(для PgCat добавьте `--load-protocol simple`: prepared statements в transaction
он не поддерживает).

Путь нагрузки `service` идёт напрямую в `pg-N:5432`, путь `pooler` — через
пулер. Базовое сравнение: `load` без `--pooler` даёт прямой путь, `load
--pooler <имя>` — путь через выбранную реализацию. Сценарий `pooler` не меряет
производительность, а проверяет работоспособность: аутентификацию
пользователем `lab`, `SHOW server_version`, запись и переподключение после
удаления одного пода пулера.

Что попадает в отчёт `load`: TPS, число транзакций, p50/p95/p99/p99.9,
failed-транзакции, `target_host` и `target_port`, `pooler_kind`, пиковое
потребление подов и узлов по `kubectl top`, лимиты и список `bottlenecks` —
поды, у которых пик достиг 85 % лимита CPU или памяти. Флаг
`client_side_limited` отмечает случай, когда в лимит упёрлись генераторы:
тогда TPS ограничен клиентом, а не базой.

Отчёты складываются в `e2e/artifacts/<run_id>/report.json` и `report.md`.
Каталог в `.gitignore`: в отчёт попадают адреса подов и узлов.

## Результаты прогона

Замер проходит на шести узлах (4 vCPU, 32 ГБ) в зонах
`ru-central1-a`, `-d`, `-e`. Условия одинаковые для всех четырёх реализаций:
три PostgreSQL, три реплики пулера, `session`, один upstream `pg-0`, пять
генераторов по 48 клиентов (240 соединений), 600 секунд, INSERT строки
4096 байт. Каждая реализация ставится отдельно — `install --pooler`,
`pooler --pooler`, `load --pooler`; перед следующей предыдущая удаляется,
так что в namespace всегда остаётся ровно один пулер.

| Путь | TPS | p50, мс | p95, мс | p99, мс | Failed |
|---|---|---|---|---|---|
| Сервис `pg-0:5432` (прогон с Odyssey) | 13 841 | 15.7 | 32.5 | 53.8 | 0 |
| Odyssey `odyssey:6432` | 13 597 | 16.6 | 28.9 | 41.1 | 0 |
| Сервис `pg-0:5432` (прогон с PgDoorman) | 14 194 | 15.8 | 32.8 | 50.5 | 0 |
| PgDoorman `pgdoorman:6432` | 13 839 | 16.5 | 29.3 | 40.7 | 0 |
| Сервис `pg-0:5432` (прогон с PgCat) | 13 600 | 16.4 | 35.6 | 55.7 | 0 |
| PgCat `pgcat:6432` | 13 807 | 17.0 | 28.7 | 38.6 | 0 |
| Сервис `pg-0:5432` (прогон с PgDog) | 13 810 | 16.2 | 34.0 | 53.2 | 0 |
| PgDog `pgdog:6432` | 13 807 | 16.6 | 29.1 | 39.5 | 0 |

Подробный отчёт с условиями и проверками — [`report.md`](report.md).

Разница «пулер / прямой путь» — от −2.5 % до +1.5 %, то есть в пределах
разброса между прогонами. Все четыре реализации упираются в CPU самого
`pg-0`: пик 2.8–3.0 ядра при лимите 3, это 94–99 %. Сами пулеры занимают
0.25–0.37 ядра из 1000 m на самой горячей реплике, генераторы — около
0.13 ядра из 2000 m, так что клиент не является ограничением. Ни один пулер не
добавляет пропускной способности: в `session` он не мультиплексирует
соединения, а только пересылает их.

Хвост задержки у пулеров ниже: p99 38.6–41.1 мс против 50.5–55.7 мс на
прямом пути. Соединения клиентов распределены по трём подам пулера, и
обработка входящих подключений не ложится на один `pg-0`; отдельного замера
этого эффекта нет. У Odyssey p99.9 выделяется — 235 мс против 70–92 мс у
остальных, при том же p99. Это единичные всплески в одном прогоне, а не
устойчивое поведение.

Числа — один прогон без повторов; разброс между запусками на этом стенде
доходит до 7 %, поэтому сравнивать реализации стоит по строкам одного
прогона, а не по абсолютным значениям разных прогонов. Удаление пода пулера:
первая успешная запись через 2.8 с у всех четырёх, Deployment возвращается
в готовность сам.

## Заключение: ответы на вопросы

**1. Даёт ли внешний пулер прирост TPS по сравнению с прямым подключением?**

Нет. Разница «пулер / прямой путь» — от −2.5 % до +1.5 %, это меньше разброса
между прогонами (до 7 %). Все восемь замеров — без failed-транзакций.
В режиме `session` пулер не мультиплексирует соединения, а только пересылает
их: 240 клиентов держат 240 серверных соединений, и пропускная способность
остаётся той же.

**2. Что происходит с хвостом задержки?**

Он ниже. p99 через пулер — 38.6–41.1 мс против 50.5–55.7 мс на прямом пути,
p95 — 28.7–29.3 мс против 32.5–35.6 мс: входящие подключения распределены по
трём подам пулера и не обрабатываются одним `pg-0`. Медиана при этом чуть
выше — 16.5–17.0 мс против 15.7–16.4 мс. У Odyssey p99.9 выделяется — 235 мс
против 70–92 мс у остальных при сопоставимом p99, но это единичные всплески
одного прогона, а не устойчивое поведение.

**3. Во что упирается стенд?**

В PostgreSQL. Пик CPU `pg-0` — 2.8–3.0 ядра при лимите 3 (94–99 %) во всех
восьми замерах. Пулеры занимают 0.25–0.37 ядра из 1000 m на самой горячей
реплике, генераторы — около 0.13 ядра из 2000 m, флаг `client_side_limited`
везде `false`. Ограничение — не клиент и не пулер: чтобы сравнивать
реализации дальше, нужен больший лимит CPU у `pg-0` или несколько прогонов.

**4. Различаются ли четыре реализации между собой?**

По пропускной способности — нет: разница укладывается в разброс между
прогонами. Поведение при установке и удалении пода тоже одинаковое.
Отличаются детали конфигурации: PgDoorman принимает только SCRAM-верификатор,
Odyssey не умеет пароль с двойной кавычкой или переводом строки, последний
релиз PgCat — `0.2.5` от 11.11.2024, проект заморожен. Сводка отличий по
документации проектов — в таблице
[«Отличительные характеристики»](#отличительные-характеристики).

**5. Что происходит с клиентами, когда удаляют под пулера?**

Ничего: первая успешная запись проходит через 2.8 с у всех четырёх, а
Deployment возвращается в готовность сам. Три реплики и PDB
`maxUnavailable: 1` оставляют при удалении две живые.

**6. Одинаковы ли требования к установке и аутентификации?**

Установка одинаковая: три реплики, порт `6432`, по умолчанию `session` и 90
серверных соединений на реплику; режим и размер пула задаются флагами
`--pooler-mode` и `--pooler-pool-size`. Аутентификация отличается способом
передачи пароля:
PgDog и PgCat берут JSON-строку, Odyssey — строку в двойных кавычках,
PgDoorman — SCRAM-SHA-256-верификатор.

Границы замера — в разделе [Ограничения](#ограничения): один прогон без
повторов, основной замер только в `session`, без репликации, failover и TLS.

## Ограничения

- **Один прогон, без повторов.** Числа выше показывают, что стенд работает
  и где его потолок, а не заменяют серию замеров; TPS ограничен лимитом CPU
  экземпляра PostgreSQL, поэтому для сравнения пулеров нужен либо больший
  лимит пода, либо несколько прогонов.
- **Нет репликации и failover.** Три экземпляра независимы. Смена primary,
  RPO и восстановление кластера здесь не проверяются — для этого нужен стенд
  с оператором или Patroni.
- **Один пулер за прогон.** Сравнение нескольких реализаций — это отдельные
  прогоны на одном и том же экземпляре.
- **Основной замер — только `session`.** В `transaction` есть сценарий
  проверки атомарности и мультиплексирования, а нагрузку можно запустить
  флагом `--pooler-mode transaction`, но таблица результатов выше — только
  `session`: отдельного сравнительного замера TPS в `transaction` пока нет.
- **Нет TLS.** Клиенты ходят с `sslmode=disable`, сертификаты не
  генерируются: проверяется пулер, а не настройка TLS.
- **Нет read/write split.** PgDog умеет раздавать чтение по репликам, но
  реплик в стенде нет, и все запросы идут в один экземпляр.
- **Генераторы нагрузки делят узлы с базами.** e2e ставит их на узлы без
  целевого пода; если узлов меньше двух, генератор оказывается рядом с базой
  и TPS занижается.

## Обновление компонентов

Версии провайдеров Terraform закреплены в
[`terraform/versions.tf`](terraform/versions.tf), Helm-чартов — в
[`terraform/observability.tf`](terraform/observability.tf), образы пулеров — в
[`e2e/lab/poolers.py`](e2e/lab/poolers.py).

Отдельного внимания требуют CRD оператора VictoriaMetrics: Helm применяет
каталог `crds/` чарта только при `install`, а при `helm upgrade` CRD остаются
прежними. Оператор 0.76.0 из стека 0.100.x требует CRD `VMEstimator` и без
него намеренно завершается на старте с `VMEstimator is missing at Kubernetes
CRDs` — под уходит в `CrashLoopBackOff`, релиз — в `failed`. Поэтому в values
включён штатный хук чарта:

```hcl
victoria-metrics-operator = {
  crds = {
    upgrade = {
      enabled        = true
      forceConflicts = true
    }
  }
}
```

Хук `pre-install,pre-upgrade` запускает Job `vmks-crds-upgrade-crds`: он
распаковывает вшитый в чарт `crd.yaml.bz2` и применяет его через
`kubectl apply --server-side`. Ручной шаг при обновлении не нужен.

`forceConflicts` добавляет к `kubectl apply` флаг `--force-conflicts`. Без
него хук падает с `BackoffLimitExceeded` и ошибкой вида `Apply failed with 1
conflict: conflict with "terraform-provider-helm_v3.3.0_x5" ...
.spec.versions`, если CRD уже кому-то принадлежат по server-side apply.
Владельцем полей в этом случае оказывается провайдер Helm, например когда
CRD ставятся шаблонами релиза (`crds.plain = false`).

Ключи указаны с префиксом сабчарта: в чарте `victoria-metrics-operator` те же
флаги называются `crds.upgrade.enabled` и `crds.upgrade.forceConflicts`, но на
стеке вариант без префикса Helm молча проигнорирует.

Если флаг всё-таки отключён, CRD применяются вручную до `terraform apply`:

```bash
helm pull oci://ghcr.io/victoriametrics/helm-charts/victoria-metrics-k8s-stack \
  --version 0.100.2 --untar --untardir /tmp/vmks
kubectl apply --server-side -f \
  /tmp/vmks/victoria-metrics-k8s-stack/charts/victoria-metrics-operator/crds/crds/crd.yaml
```

## Удаление

```bash
# Пулер и PostgreSQL: PVC StatefulSet не удаляет
for name in pgdog odyssey pgdoorman pgcat; do
  kubectl delete deployment,service,poddisruptionbudget,configmap \
    -l "app.kubernetes.io/name=$name" -n postgresql-lab --ignore-not-found
done
kubectl delete -f manifests/postgres/postgres.yaml
kubectl delete pvc data-pg-0 data-pg-1 data-pg-2 -n postgresql-lab

kubectl delete secret pg-lab -n postgresql-lab
kubectl delete namespace postgresql-lab

cd terraform
terraform destroy
```

Yandex Cloud вместе с сетью создаёт неуправляемую группу безопасности по
умолчанию (`default-sg-<network_id>`) с открытым доступом. В state её нет,
поэтому `terraform destroy` её не удалит, а сеть с висящей группой не
удалится:

```bash
yc vpc security-group delete --id "$(yc vpc security-group list --format json \
  | jq -r '.[] | select(.name | startswith("default-sg-")) | .id')"
```

## Issue

- [k8s-postgresql-pooler-lab#5](https://github.com/patsevanton/k8s-postgresql-pooler-lab/issues/5) —
  добавить в стенд все пулеры из таблицы кандидатов.
- [k8s-postgresql-lab#72](https://github.com/patsevanton/k8s-postgresql-lab/issues/72) —
  исходная матрица альтернатив pgBouncer. Этот репозиторий проверяет ту же
  идею на нейтральном upstream: матрица в
  [`poolers/README.md`](poolers/README.md), манифесты — в
  [`poolers/`](poolers/).
