# k8s-postgresql-pooler-lab

Стенд проверяет внешние пулеры PostgreSQL в Kubernetes на нейтральном
upstream. Вместо управляемого кластера с оператором здесь три одинаковых
ванильных PostgreSQL, поднятых обычными YAML-манифестами, и пулер между
клиентом и одним из экземпляров.

Четыре оператора — CloudNativePG, Zalando, Percona и StackGres — из стенда
убраны намеренно. У каждого из них пулер встроенный и всегда pgBouncer:
сравнить на них PgDog, Odyssey или PgDoorman нельзя, потому что оператор не
пустит чужой пулер на место родного и не будет его сопровождать. Без
оператора единственная переменная в замере — сам пулер.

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

Репликации, Patroni и автоfailover здесь нет: каждый экземпляр — отдельная
база со своими данными. Стенд отвечает на вопрос «как ведёт себя пулер», а не
«как оператор переживает отказ». Поэтому пулер по умолчанию смотрит на
`pg-0`; переключить его на другой экземпляр можно флагом `--target pg-1` в
e2e или правкой `${PG_UPSTREAM_HOST}` в манифесте.

Настройки PostgreSQL подобраны под нагрузочный профиль: `max_connections=400`,
`shared_buffers=1GB`, PVC 20 ГиБ. Пулер работает в `session` и держит до 90
серверных соединений на реплику: три реплики пулера и 240 клиентов pgbench
дают запас. Режим `transaction` в стенде не реализован: он мультиплексирует
соединения, но ломает состояние сессии, и для него нужен отдельный сценарий
и другая нагрузка.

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

## Внешний пулер PgDog

Пулер ставится тем же способом — YAML-манифестом
[`poolers/pgdog/pgdog.yaml`](poolers/pgdog/pgdog.yaml). В файле есть
подстановки, потому что upstream, число реплик и пароль зависят от прогона.
e2e рендерит их сам; вручную это делается так:

```bash
export PG_NAMESPACE=postgresql-lab
export PGDOG_IMAGE=ghcr.io/pgdogdev/pgdog:v0.1.63
export PGDOG_REPLICAS=3
export PG_UPSTREAM_HOST=pg-0.postgresql-lab.svc.cluster.local
export PGDOG_USER_CREDENTIAL="$(kubectl -n postgresql-lab get secret pg-lab \
  -o jsonpath='{.data.password}' | base64 -d | jq -Rs .)"
envsubst < poolers/pgdog/pgdog.yaml | kubectl apply -f -
kubectl rollout status deployment/pgdog -n postgresql-lab --timeout=300s
```

`jq -Rs .` превращает пароль в JSON-строку. Экранирование JSON и TOML для
кавычек и обратных косых черт совпадает, поэтому пароль с спецсимволами не
ломает `users.toml`.

Что задано в манифесте и почему:

- `replicas: 3` и `pool_size = 90` — столько же серверных соединений, сколько
  у трёх реплик пулера в остальных стендах;
- `pooler_mode = "session"` — профиль держит постоянные соединения;
- порт `6432`, а не `5432`: у PgDog свой порт, клиент и e2e берут его из
  спецификации пулера;
- `healthcheck_port = 8080` — HTTP-эндпоинт для readiness и liveness; без него
  под готов сразу после старта процесса, хотя пул к PostgreSQL ещё не поднят;
- PDB `maxUnavailable: 1`, чтобы при трёх репликах всегда оставались две;
- `PG_UPSTREAM_HOST` — сервис конкретного экземпляра, а не общий
  балансировщик: иначе замер смешивал бы три разные базы.

Клиент ходит на `pgdog:6432`; прямой путь — на `pg-N:5432`. TLS в стенде не
настроен, клиенты используют `sslmode=disable`.

## E2E-прогон

Сценарии собраны в [`e2e/`](e2e/README.md); зависимостей кроме `kubectl` нет —
стандартная библиотека Python 3.11+. Стенд должен быть поднят заранее.

```bash
cd e2e
python3 run.py install                       # три экземпляра PostgreSQL
python3 run.py install --pooler pgdog        # PostgreSQL и PgDog
python3 run.py pooler  --pooler pgdog        # только пулер и проверка пути
python3 run.py collect --pooler pgdog        # версия, запись, PDB
python3 run.py load    --pooler pgdog        # TPS и перцентили
python3 run.py all     --pooler pgdog        # install + collect
```

`--pooler` ставится на один экземпляр за прогон: пулер смотрит на сервис
`pg-N`, и смешивать в замере несколько upstream нельзя. `install` и `pooler`
ставят пулер; `collect` и `load` только используют уже поставленный.

Путь нагрузки `service` идёт напрямую в `pg-N:5432`, путь `pooler` — через
PgDog. Базовое сравнение: `load` без `--pooler` даёт прямой путь, `load
--pooler pgdog` — путь через пулер. Сценарий `pooler` не меряет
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

## Ограничения

- **Живого прогона ещё не было.** Манифесты и код проверены разбором YAML и
  `py_compile`. Поведение PgDog под нагрузкой и после удаления пода не
  измерено; числа в отчётах появятся после `terraform apply` и прогона.
- **Нет репликации и failover.** Три экземпляра независимы. Смена primary,
  RPO и восстановление кластера здесь не проверяются — для этого нужен стенд
  с оператором или Patroni.
- **Один пулер за прогон.** Сравнение нескольких реализаций — это отдельные
  прогоны на одном и том же экземпляре.
- **Только `session`.** `transaction` даёт мультиплексирование, но ломает
  состояние сессии и подготовленные выражения; для него нужен отдельный
  сценарий и другая нагрузка.
- **Нет TLS.** Клиенты ходят с `sslmode=disable`, сертификаты не
  генерируются: проверяется пулер, а не настройка TLS.
- **Нет read/write split.** PgDog умеет раздавать чтение по репликам, но
  реплик в стенде нет, и все запросы идут в один экземпляр.
- **Генераторы нагрузки делят узлы с базами.** e2e ставит их на узлы без
  целевого пода; если узлов меньше двух, генератор окажется рядом с базой и
  TPS будет занижен.

## Удаление

```bash
# Пулер и PostgreSQL: PVC StatefulSet не удаляет
kubectl delete deployment,service,poddisruptionbudget,configmap \
  -l app.kubernetes.io/name=pgdog -n postgresql-lab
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

- [k8s-postgresql-lab#72](https://github.com/patsevanton/k8s-postgresql-lab/issues/72) —
  исходная матрица альтернатив pgBouncer. Этот репозиторий проверяет ту же
  идею на нейтральном upstream: матрица в
  [`poolers/README.md`](poolers/README.md), установка PgDog в
  [`poolers/pgdog/pgdog.yaml`](poolers/pgdog/pgdog.yaml).
