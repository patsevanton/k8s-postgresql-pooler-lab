# k8s-postgresql-pooler-lab

Стенд проверяет пулеры PostgreSQL в Kubernetes: можно ли заменить родной
pgBouncer оператора на стороннюю реализацию, что для этого нужно и как пулер
переживает смену primary. Основа взята из соседнего стенда
[`patsevanton/k8s-postgresql-lab`](https://github.com/patsevanton/k8s-postgresql-lab):
те же четыре оператора, тот же Terraform и тот же namespace, но нагрузка и
проверки сфокусированы на пулере, а не на сравнении операторов целиком.

Задача сформулирована в [issue #72](https://github.com/patsevanton/k8s-postgresql-lab/issues/72):
у CloudNativePG, Zalando, Percona и StackGres пулер всегда pgBouncer, и
непонятно, что будет, если поставить перед кластером PgDog, Odyssey или
PgDoorman. Стенд отвечает на это по шагам: сначала фиксирует, как отключается
родной пулер у каждого варианта, затем ставит внешний и гоняет через него те же
сценарии, что и через родной.

**Живого прогона пилота ещё не было.** В репозитории нет поднятого стенда,
поэтому манифесты и код проверены статически (`helm template`,
`terraform validate`, `py_compile`, разбор YAML), а не запуском. Числа в разделе
«Результаты» — baseline соседнего стенда от 6 декабря 2026 года, они явно
помечены и к PgDog не относятся. После прогона раздел заполняется замерами
`load` и `failover`.

## Что разворачивается

Четыре варианта — четыре оператора, у каждого свой кластер PostgreSQL 18.x с
автоfailover и родным пулером на pgBouncer. Внешний пулер ставится в тот же
namespace, смотрит на сервис primary выбранного варианта, а родной пулер на
время прогона отключается.

| Вариант | Режим | Поды с данными | Родной пулер | PostgreSQL |
|---|---|---|---|---|
| [`cnpg`](https://github.com/cloudnative-pg/cloudnative-pg) — CloudNativePG 1.30.2 | управляемый кластер, автоfailover | 3 | CR `Pooler`, 3 реплики, сервис `cnpg-pooler:5432` | 18.7 |
| [`zalando`](https://github.com/zalando/postgres-operator) — Zalando 2.0.3, Spilo + Patroni | управляемый кластер, автоfailover | 3 | `connectionPooler`, 3 реплики, сервис `zalando-pooler:5432` | 18.3 |
| [`percona`](https://github.com/percona/percona-postgresql-operator) — Percona 3.1.1, PGO + Patroni | управляемый кластер, автоfailover | 3 | `proxy.pgBouncer`, 3 реплики, сервис `percona-pgbouncer:5432` | 18.7.1 |
| [`stackgres`](https://github.com/ongres/stackgres) — StackGres 1.19.7, Patroni | управляемый кластер, автоfailover | 3 | sidecar `pgbouncer` в поде с базой, отдельных подов нет | 18.7 |

Все родные пулеры работают в режиме `session` и с пулом 90 серверных
соединений на реплику (3 × 90 = 270). Нагрузочный профиль открывает 240
клиентов, и в `session` каждый держит серверное соединение до отключения:
меньший пул давал `query_wait_timeout` и обрывы. `max_connections = 400`
оставляет запас на прямые подключения.

Режим `session` выбран для одинаковых условий: у Zalando в дефолте
`transaction`, у CloudNativePG режим задаётся в CR, PGO собирает
`pgbouncer.ini` с `pool_mode = session`, StackGres получает `pool_mode` через
`SGPoolingConfig`. `transaction` даёт настоящее мультиплексирование, но ломает
состояние сессии и подготовленные выражения — это отдельный сценарий, а не
базовый.

## Какие пулеры проверяются

Состояние проектов — на 2026-12-06, по данным из issue #72. В стенд попадает
только то, что ставится обычным `helm install` или `kubectl apply`, не требует
коммерческого доступа и умеет `session` с собственной аутентификацией и TLS.

| Альтернатива | Образ | Состояние | В стенде |
|---|---|---|---|
| pgBouncer (родной) | образ оператора | baseline | все четыре варианта |
| [PgDog](https://github.com/pgdogdev/pgdog) | `ghcr.io/pgdogdev/pgdog` | активен, есть Helm-чарт `pgdogdev/pgdog` | пилот на `cnpg`, `--pooler pgdog` |
| [Odyssey](https://github.com/yandex/odyssey) | `ghcr.io/yandex/odyssey` | активен, чарта нет | не подключён: следующий на очереди |
| [PgDoorman](https://github.com/ozontech/pg_doorman) | `ghcr.io/ozontech/pg_doorman` | молодой проект, тег `v2.2.1` | не подключён |
| [Supavisor](https://github.com/supabase/supavisor) | `supabase/supavisor:2.10.3` | активен | не подходит: tenant-модель и отдельная PostgreSQL для метаданных |
| [PgCat](https://github.com/postgresml/pgcat) | `ghcr.io/postgresml/pgcat` | заморожен на `0.2.5` | нет: не развивается |
| [Pgpool-II](https://github.com/pgpool/pgpool2) | `pgpool/pgpool` | образ 2023 года при upstream 4.7.3 | нет: свежей официальной сборки нет |
| [pgagroal](https://github.com/pgagroal/pgagroal) | официального нет | активен | нет: образ предлагается собирать самому |

Почему пилот — PgDog: у него есть официальный Helm-чарт, который собирает
`pgdog.toml` и `users.toml` из values и отдаёт Deployment, Service, PDB и
правила раскладки. Свои манифесты пришлось бы догонять вслед за upstream.
PgDog ставится на `cnpg` — первый кандидат из issue и самый простой случай:
родной пулер там отдельный CR, который достаточно не применять.

Подробности по каждой реализации, установка PgDog и таблица отключения
родных пулеров — в [`poolers/README.md`](poolers/README.md).

## Требования

- Авторизованный `yc` CLI и права создавать сеть, кластер Kubernetes,
  сервисные аккаунты и IAM-привязки в каталоге.
- Terraform 1.5+.
- `kubectl` и Helm 3.8+.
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

## Установка вариантов

Рабочие нагрузки кладутся в namespace `postgresql-lab`:

```bash
kubectl create namespace postgresql-lab
```

Паролей в манифестах нет. CloudNativePG читает секрет, созданный один раз:

```bash
kubectl create secret generic cnpg-lab -n postgresql-lab \
  --from-literal=username=lab \
  --from-literal=password="$(openssl rand -base64 24)"
```

Остальные операторы пароли генерируют сами: StackGres кладёт пароль
суперпользователя в секрет `stackgres` (ключ `superuser-password`), Zalando —
в `<user>.<cluster>.credentials.postgresql.acid.zalan.do`, Percona — в
`percona-pguser-<user>`.

### CloudNativePG

```bash
helm repo add cnpg https://cloudnative-pg.github.io/charts
helm repo update
helm install cnpg cnpg/cloudnative-pg \
  --version 0.29.2 -n cnpg-system --create-namespace \
  -f helm/cnpg/values.yaml

kubectl apply -f operators/cnpg/postgres-cluster.yaml
kubectl apply -f operators/cnpg/pooler.yaml
kubectl apply -f operators/cnpg/poddisruptionbudget-pooler.yaml
```

Пулер — отдельный CR `Pooler` (`operators/cnpg/pooler.yaml`): три реплики по
зонам и сервис `cnpg-pooler:5432`, который смотрит на primary. Роль
`cnpg_pooler_pgbouncer`, функцию `user_search` и сертификат для `auth_query`
оператор создаёт сам. PDB для пулера оператор не создаёт, поэтому бюджет
добавлен манифестом (`maxUnavailable: 1`). Подключение — пользователем `lab`
с паролем из секрета `cnpg-lab` и `sslmode=require`.

При внешнем пулере CR `Pooler` не применяется: `e2e install --pooler pgdog`
пропускает его, а оставшийся от прошлого прогона удаляет.

### Zalando

```bash
helm repo add postgres-operator-charts \
  https://opensource.zalando.com/postgres-operator/charts/postgres-operator
helm repo update
helm install postgres-operator postgres-operator-charts/postgres-operator \
  --version 2.0.3 -n postgres-operator --create-namespace \
  -f helm/zalando/values.yaml

kubectl apply -f operators/zalando/postgres-cluster.yaml
kubectl apply -f operators/zalando/poddisruptionbudget-pooler.yaml
```

Пулер включён секцией `connectionPooler`: три реплики, сервис
`zalando-pooler:5432`, режим `session`. Оператор сам создаёт роль `pooler` и
схему `pooler` с функцией `user_lookup` в базе `lab`. PDB для пулера оператор
не создаёт: `enable_pod_disruption_budget` относится только к подам Spilo,
поэтому бюджет добавлен отдельным манифестом. При внешнем пулере CR патчится
`spec.enableConnectionPooler: false`.

### Percona

```bash
helm repo add percona https://percona.github.io/perco
helm repo update
helm install pg-operator percona/pg-operator \
  --version 3.1.1 -n percona --create-namespace \
  -f helm/percona/values.yaml

kubectl apply -f operators/percona/postgres-cluster.yaml
```

pgBouncer задан в CR секцией `proxy.pgBouncer`: три реплики, PDB
`minAvailable: 2` (вытесняется только один под), образ
`percona-pgbouncer:1.26.1-2`. В `config.global` стоит
`server_login_retry: "1"`: с дефолтом 15 с запись через пулер после смены
лидера встаёт намного позже, чем напрямую (Percona issue #1850). При внешнем
пулере CR патчится `spec.proxy.pgBouncer.replicas: 0`.

### StackGres

```bash
helm repo add stackgres-charts \
  https://stackgres.io/downloads/stackgres-k8s/stackgres/helm/
helm repo update
helm install stackgres-operator stackgres-charts/stackgres-operator \
  --version 1.19.7 -n stackgres --create-namespace \
  -f helm/stackgres/values.yaml
kubectl rollout status deployment/stackgres-operator -n stackgres --timeout=300s

kubectl apply -f operators/stackgres/pooling-config.yaml
kubectl apply -f operators/stackgres/postgres-cluster.yaml
kubectl apply -f operators/stackgres/poddisruptionbudget.yaml
```

PgBouncer у StackGres — sidecar: сервис primary на порту 5432 идёт через
Envoy в пулер того же пода, отдельного хоста пулера нет. Поэтому путь
`pooler` в нагрузочном профиле здесь совпадает с `service` и пропускается, а
внешний пулер выключает sidecar полем `spec.pods.disableConnectionPooling:
true`.

## Внешний пулер PgDog

Установка — Helm-чартом из values в репозитории. Пароль пользователя `lab`
берётся из секрета CloudNativePG, поэтому в values его нет:

```bash
helm repo add pgdogdev https://helm.pgdog.dev
helm repo update
LAB_PW="$(kubectl get secret cnpg-lab -n postgresql-lab \
  -o jsonpath='{.data.password}' | base64 -d)"
helm upgrade --install pgdog pgdogdev/pgdog \
  --version v0.99 -n postgresql-lab \
  -f poolers/pgdog/values.yaml \
  --set-string users[0].password="$LAB_PW"
kubectl get pods -n postgresql-lab -l app.kubernetes.io/name=pgdog
```

Что задано в [`poolers/pgdog/values.yaml`](poolers/pgdog/values.yaml) и почему:

- `replicas: 3` и `defaultPoolSize: 90` — как у родных пулеров: 3 × 90 = 270
  серверных соединений на 240 клиентов профиля;
- `poolerMode: session` — одинаковый режим с остальными вариантами;
- `port: 6432` — у PgDog порт не совпадает с PostgreSQL, в отличие от
  pgBouncer; e2e берёт порт из пулера, а не зашивает 5432;
- `tlsGenerateSelfSignedCert: true` — клиенты стенда ходят с
  `sslmode=require`, сертификат генерирует чарт и монтирует в под;
- PDB `maxUnavailable: 1` и жёсткий зональный spread, а не дефолты чарта;
  чарт добавляет своё мягкое правило, наше идёт следом с `DoNotSchedule`;
- `databases[0].host` и `users[0]` подставляет установка: upstream — сервис
  primary варианта, пользователь и пароль — те же, что у кластера.

Перед установкой родной пулер гасится, иначе два пулера смотрят на один
сервис primary:

| Вариант | Родной пулер | Как отключается |
|---|---|---|
| `cnpg` | CR `Pooler` | CR не применяется, существующий удаляется |
| `zalando` | `connectionPooler` | патч CR: `spec.enableConnectionPooler: false` |
| `percona` | `proxy.pgBouncer` | патч CR: `spec.proxy.pgBouncer.replicas: 0` |
| `stackgres` | sidecar | патч CR: `spec.pods.disableConnectionPooling: true` |

В e2e это делает `variant.disable_builtin_pooler()`, а
`variant.wait_builtin_pooler_gone()` ждёт, пока оператор снимет поды. У
CloudNativePG метод удаляет CR пулера, у остальных патчит живой CR, поэтому
вызывается после установки варианта.

## E2E-прогон

Сценарии собраны в `e2e/`; зависимостей кроме `kubectl` и `helm` нет —
стандартная библиотека Python 3.11+. Стенд должен быть поднят заранее, имя
кластера по умолчанию `postgres-pooler-e2e`, namespace `postgresql-lab`.

```bash
cd e2e
python3 run.py install --variants cnpg --pooler pgdog  # вариант + внешний пулер
python3 run.py pooler  --variants cnpg --pooler pgdog  # только пулер и проверка пути
python3 run.py collect --variants cnpg --pooler pgdog  # версии, запись, PDB
python3 run.py load    --variants cnpg --pooler pgdog  # TPS, перцентили, лаг
python3 run.py failover --variants cnpg --pooler pgdog # переподключение после отказа
```

`--pooler` ставится на один вариант за прогон: внешний пулер смотрит на
сервис primary одного кластера, и с несколькими `--variants` сценарий
отклоняется. `install` и `pooler` ставят пулер и гасят родной; `collect`,
`load` и `failover` только используют уже поставленный.

Путь нагрузки `pooler` работает и для родного pgBouncer, и для внешней
реализации: хост и порт берутся из варианта. Порядок сравнения:

1. baseline: `load --variants cnpg` без `--pooler` — путь через pgBouncer и
   прямой путь через сервис primary;
2. пилот: `load --variants cnpg --pooler pgdog` — путь через PgDog;
3. отказ: `failover --variants cnpg` и `--pooler pgdog` — окно записи через
   пулер после удаления primary.

Сценарий `pooler` не меряет производительность, а проверяет работоспособность
пути: `SHOW server_version` и запись через пулер. Один `psql` покрывает сразу
три требования issue — аутентификацию пользователем варианта, TLS и
маршрутизацию на primary; запись проверяется отдельно, потому что `SELECT`
прошёл бы и на реплике. В отчёт попадают `install_s`, `pods`, `zones`,
`builtin_pooler_pods` и инварианты `ready`, `pods_expected`, `builtin_absent`,
`auth_tls`, `write`.

Что попадает в отчёт `load`: TPS, число транзакций, p50/p95/p99/p99.9,
failed-транзакции, `target_host` и `target_port`, `pooler_kind`, пиковое
потребление подов и узлов по `kubectl top`, лимиты, максимальный лаг
репликации и список `bottlenecks` — поды, у которых пик достиг 85 % лимита
CPU или памяти. Флаг `client_side_limited` отмечает случай, когда в лимит
упёрлись генераторы: тогда TPS ограничен клиентом, а не базой.

`failover` удаляет под primary без grace-периода и замеряет время до первой
записи через сервис primary и через пулер (`t_first_write_pooler_s`). Для
внешнего пулера это главный замер: оператор его не сопровождает, и
переподключение к новому primary — ответственность самого пулера.

Подробности, переменные окружения и таблица сценариев — в
[`e2e/README.md`](e2e/README.md).

## Chaos Mesh

Ручные сценарии зависят от человека; [Chaos Mesh](https://github.com/chaos-mesh/chaos-mesh)
делает отказы воспроизводимыми. Values и обёртка — в [`chaos/`](chaos/README.md).

```bash
helm repo add chaos-mesh https://charts.chaos-mesh.org
helm repo update
helm install chaos-mesh chaos-mesh/chaos-mesh \
  --version 2.8.9 -n chaos-mesh --create-namespace \
  -f chaos/values.yaml
```

Для пулера добавлен отдельный сценарий:

```bash
./chaos/run.sh pooler-kill pgdog    # внешний пулер
./chaos/run.sh pooler-kill cnpg     # родной pgBouncer CloudNativePG
./chaos/run.sh pooler-kill zalando
./chaos/run.sh pooler-kill percona
```

Он убивает один под пулера по меткам (у PgDog —
`app.kubernetes.io/name=pgdog`), не трогая базу. Проверяется, что клиенты
переподключаются на другую реплику пулера и не получают ошибок дольше
пересоздания пода. У StackGres pgBouncer — sidecar, отдельного пода нет: там
пулер падает вместе с базой, и это проверяет `pod-kill stackgres`.

## Результаты

**Прогона пилота не было.** Ниже — только baseline соседнего стенда
[`k8s-postgresql-lab`](https://github.com/patsevanton/k8s-postgresql-lab) от
6 декабря 2026 года, снятый на пути через родной pgBouncer. Он нужен, чтобы
после прогона было с чем сравнивать, и чтобы не путать его с результатами
PgDog: цифр PgDog в репозитории пока нет.

Условия baseline: кластер `postgres-lab-e2e`, Kubernetes 1.35.1, шесть узлов
4 vCPU / 32 ГБ в трёх зонах, 240 клиентов (48 на каждом из пяти генераторов,
12 потоков), 600 секунд, payload 4096 байт, `session` и пул 270 серверных
соединений.

| Вариант | Путь | TPS | p50, мс | p95, мс | p99, мс |
|---|---|---|---|---|---|
| `cnpg` | сервис primary | 7 827,0 | 26,8 | 40,5 | 58,2 |
| `cnpg` | pgBouncer | 7 943,8 | 27,7 | 40,8 | 55,4 |
| `zalando` | сервис primary | 9 152,7 | 23,2 | 32,4 | 42,9 |
| `zalando` | pgBouncer | 8 926,2 | 25,4 | 35,7 | 45,2 |
| `percona` | сервис primary | 7 823,8 | 26,6 | 38,4 | 53,0 |
| `percona` | pgBouncer | 8 136,3 | 26,6 | 37,5 | 49,0 |
| `stackgres` | только sidecar | 8 856,1 | 24,0 | 34,8 | 45,8 |

Вывод baseline: на этом профиле пулер не добавляет пропускной способности.
Разница между путями — 1,5–4 %, у Zalando путь через пулер даже медленнее на
2,5 %; узкое место — процессор пода с primary, а не пулер. Именно это и
проверяет пилот PgDog: не «быстрее ли», а «держится ли тот же уровень и
переживает ли смену primary без оператора».

Что должно появиться после прогона:

- таблица `service` / `pooler` для `cnpg` с PgDog в тех же колонках;
- `t_first_write_pooler_s` и `pooler_kind` из `failover`;
- `pods`, `zones` и `builtin_pooler_pods` из `pooler` — подтверждение, что
  родной pgBouncer отключён, а PgDog разложен по зонам;
- пики `kubectl top` по пулеру и флаг `client_side_limited`.

Пока этих чисел нет, любые выводы о PgDog были бы выдумкой. Раздел
заполняется после `terraform apply` и прогона из «E2E-прогон».

## Ограничения

- **Живого прогона не было.** Манифесты и код проверены `helm template`,
  `terraform validate`, `py_compile` и разбором YAML. Поведение PgDog под
  нагрузкой и после failover не измерено.
- **Один внешний пулер за прогон.** Он смотрит на сервис primary одного
  кластера; сравнение нескольких реализаций — это отдельные прогоны.
- **Только `session`.** `transaction` даёт мультиплексирование, но ломает
  состояние сессии и подготовленные выражения; для него нужен отдельный
  сценарий и другая нагрузка.
- **Нет read/write split.** PgDog умеет раздавать чтение по репликам, но в
  стенде все запросы идут на primary: вторая переменная сделала бы сравнение
  пулеров нечестным.
- **PgDog enterprise не используется.** Только открытая часть: публичный чарт
  и образ `ghcr.io/pgdogdev/pgdog`.
- **Остальные альтернативы не подключены.** Odyssey и PgDoorman требуют
  собственных манифестов; Supavisor, PgCat, Pgpool-II и pgagroal исключены по
  причинам из таблицы выше.
- **Нагрузочный профиль — один вариант за прогон.** Несколько вариантов
  одновременно делят CPU узлов и искажают сравнение.
- **RPO через пулер не меряется.** Сценарий `rpo` пишет напрямую в сервис
  primary: он проверяет потери подтверждённых строк кластером, а не пулером.
  Окно записи через пулер после отказа даёт `failover`.

## Какие проекты не тестируются и почему

Отбор механический: проект без коммитов за последние 12 месяцев в охват не
входит; из оставшихся берутся решения, которые ставятся в обычный кластер
через `helm install` или `kubectl apply`, не требуют коммерческого доступа и
не повторяют уже измеренный профиль.

[Supavisor](https://github.com/supabase/supavisor) — это пулер Supabase с
tenant-моделью: ему нужна отдельная PostgreSQL для метаданных и своя схема
управления tenants. Для одного кластера из трёх подов это больше
инфраструктуры, чем сам стенд.

[PgCat](https://github.com/postgresml/pgcat) заморожен: последний релиз
`0.2.5` вышел в ноябре 2024, коммитов с февраля 2025 нет. Ставить его в
сравнение активных проектов смысла нет.

[Pgpool-II](https://github.com/pgpool/pgpool2) — не только пулер, но и
middleware с балансировкой и переключением. Официальный образ на Docker Hub
собран в 2023 году при upstream 4.7.3, свежей сборки нет; кроме того, он
добавил бы к сравнению вторую функцию — маршрутизацию чтения.

[pgagroal](https://github.com/pgagroal/pgagroal) активен, но официального
образа не публикует: в upstream предлагают собирать
`contrib/docker/Dockerfile.alpine` самому. Для стенда это отдельная
ответственность за сборку и обновление.

[Bitnami](https://github.com/bitnami/containers) и чарты на его образах
исключены из-за `latest`-образов. Коммерческие PGO и KubeDB — из-за доступа
и лицензий. Juju-чарты и платформенные каталоги не ставятся в обычный кластер.

## Удаление

```bash
# Сначала пулер и CR: операторы сами уберут поды, а StackGres диски
# оставляет, иначе финализаторы висят
helm uninstall pgdog -n postgresql-lab 2>/dev/null
kubectl delete -f operators/cnpg/pooler.yaml --ignore-not-found
kubectl delete -f operators/cnpg/postgres-cluster.yaml
kubectl delete -f operators/zalando/postgres-cluster.yaml
kubectl delete -f operators/percona/postgres-cluster.yaml
kubectl delete -f operators/stackgres/postgres-cluster.yaml

# Затем релизы Helm и namespace
helm uninstall cnpg -n cnpg-system 2>/dev/null
helm uninstall postgres-operator -n postgres-operator 2>/dev/null
helm uninstall pg-operator -n percona 2>/dev/null
helm uninstall stackgres-operator -n stackgres 2>/dev/null
kubectl delete namespace postgresql-lab

cd terraform
terraform destroy
```

Пулер CloudNativePG — отдельный CR, и удаление кластера его не убирает,
поэтому в блоке он идёт первым. StackGres PVC не удаляет: после
`kubectl delete sgcluster` поды и StatefulSet уходят, а диски остаются — их
удаляют отдельно, с проверкой reclaim policy у PV.

Yandex Cloud вместе с сетью создаёт неуправляемую группу безопасности по
умолчанию (`default-sg-<network_id>`) с открытым доступом. В state её нет,
поэтому `terraform destroy` её не удалит, а сеть с висящей группой не
удалится:

```bash
yc vpc security-group delete --id "$(yc vpc security-group list --format json \
  | jq -r '.[] | select(.name | startswith("default-sg-")) | .id')"
```

## Issue

- [k8s-postgresql-lab#72](https://github.com/patsevanton/k8s-postgresql-lab/issues/72) —
  матрица альтернатив, отключение родного пулера и точки в e2e. Этот
  репозиторий — её реализация: матрица в `poolers/README.md`, отключение в
  `e2e/variants/*.py`, пилот PgDog в `poolers/pgdog/values.yaml`.
- [Percona#1850](https://github.com/percona/percona-postgresql-operator/issues/1850) —
  pgBouncer ждёт `server_login_retry` после смены лидера. Обойдено настройкой
  `server_login_retry: "1"`; относится к родному пулеру Percona, не к
  внешним.
