# Chaos Mesh на стенде

Раздел «Отказ пода, узла и зоны» в корневом README описывает отказы вручную.
Chaos Mesh делает их воспроизводимыми: эксперимент — это CR с selector,
duration и статусом, а не последовательность команд в терминале. Здесь
лежат значения Helm и обёртка `run.sh`; сами сценарии остаются в статье,
потому что их результат — часть сравнения вариантов.

## Что ставится

```bash
helm repo add chaos-mesh https://charts.chaos-mesh.org
helm repo update
helm install chaos-mesh chaos-mesh/chaos-mesh \
  --version 2.8.9 -n chaos-mesh --create-namespace \
  -f chaos/values.yaml
kubectl -n chaos-mesh rollout status deployment/chaos-mesh-controller-manager
kubectl -n chaos-mesh get pods
```

`values.yaml` включает namespace-scoped режим: `clusterScoped: false`,
`controllerManager.targetNamespace: postgresql-lab`. Controller-manager видит
только namespace стенда, dashboard и DNS-сервер выключены, `chaos-daemon`
настроен на containerd. ClusterRole чарт всё равно создаёт: заменить его на
Role он не умеет, это ограничение самого чарта, а не стенда.

Проверка, что daemon поднялся на всех узлах:

```bash
kubectl -n chaos-mesh get daemonset chaos-daemon
kubectl -n chaos-mesh get pods -l app.kubernetes.io/component=chaos-daemon -o wide
```

## Запуск

```bash
./chaos/run.sh help
./chaos/run.sh pod-kill cnpg
./chaos/run.sh pod-failure zalando 60s
./chaos/run.sh zone-partition ru-central1-a 120s
./chaos/run.sh primary-partition percona 120s
./chaos/run.sh delay percona 50ms 120s
./chaos/run.sh stress cnpg 120s
./chaos/run.sh status
./chaos/run.sh cleanup
```

Перед `pod-kill`, `primary-partition` и `zone-partition` скрипт печатает
таблицу «под → узел → зона → роль» и отказывается запускать эксперимент,
если у primary нет реплики в другой зоне: иначе изоляция проверяет весь
кластер сразу, а не отказоустойчивость. Для `zone-partition` проверяется,
что изолируемая зона не содержит все поды варианта. Осознанный обход —
флаг `--force`:

```bash
./chaos/run.sh primary-partition cnpg 10s --force
```

Скрипт отказывается работать, если `kubectl config current-context` не
заканчивается на `-e2e`: эксперименты разрушительные. Суффикс можно
переопределить через `CHAOS_CONTEXT_SUFFIX`, namespace — через
`CHAOS_NAMESPACE`.

Длительность принимает `60s`, `2m`, `1h`; число без единицы считается
секундами. После `apply` скрипт ждёт фазу `Finished` у эксперимента, поэтому
команда блокируется на duration плюс запас. Для `pod-kill` ждать почти
нечего: под убивается сразу, дальше скрипт только проверяет статус.

## Сценарии

| Сценарий | Что делает | Что проверять |
|---|---|---|
| `pod-kill <вариант>` | убивает под primary через `PodChaos` `pod-kill` | новый primary, время до первой записи через сервис и пулер, нет двух primary |
| `pod-failure <вариант> [длит.]` | под primary остаётся, но контейнеры заменены на pause | readiness, Lease/Patroni DCS, поведение пулера, возврат после duration |
| `primary-partition <вариант> [длит.]` | изолирует primary от реплик данных и реплики от S3, API server доступен | деградация sync-режима, лаг, `pg_stat_wal_receiver`, остаётся ли один primary |
| `zone-partition <зона> [длит.]` | изолирует сеть подов стенда в зоне от подов в остальных зонах и от S3 | потерю связи primary с репликами, кворум, окно записи, `receive_lsn`/`replay_lsn`, возврат после duration; это **не** отказ зоны |
| `delay <вариант> [задержка] [длит.]` | добавляет latency на всех подах данных варианта | p50/p99 коммита, очередь pgBouncer, таймауты клиентов |
| `stress <вариант> [длит.]` | грузит CPU на primary | троттлинг, продление Lease, ложный failover |
| `pooler-kill <пулер>` | убивает один под пулера: `pgdog` (внешний), `cnpg`, `zalando`, `percona` | ошибки клиентов на время пересоздания пода, переподключение на другую реплику пулера, возврат к тому же пулу |

Под пулера убивается так же, как под primary, — явным списком имён:
`run.sh` берёт поды по меткам пулера и передаёт их в эксперимент. У
StackGres pgBouncer — sidecar в поде с базой, отдельного пода нет: там пулер
падает вместе с базой, и это проверяет `pod-kill stackgres`. Для внешнего
PgDog селектор — `app.kubernetes.io/name=pgdog` (метки его Helm-чарта).

Селекторы primary различаются: у CloudNativePG это `status.currentPrimary`,
у Zalando — метка `spilo-role=master`, у Percona — метка `role=primary`,
у StackGres — метка `role=primary` (в старых версиях Patroni — `role=master`). `run.sh` резолвит
их сам и передаёт в эксперимент явные имена подов, поэтому подмена пода во
время эксперимента не расширяет область поражения.

### WAL-архив и «отставшая» реплика

Если у реплики остаётся доступ к объектному хранилищу, она продолжает
получать WAL через `restore_command`, даже когда streaming-соединение с
primary разорвано. `pg_last_wal_replay_lsn()` при этом растёт, replay lag
около нуля, а `pg_stat_wal_receiver` пуст — проверка «реплика отстала»
врёт. Поэтому `primary-partition` и `zone-partition` дополнительно режут
трафик изолированных подов к S3 отдельным `NetworkChaos` с
`externalTargets`; адрес задаётся `CHAOS_S3_ENDPOINT` (по умолчанию
`storage.yandexcloud.net`) и резолвится в IPv4 перед запуском, потому что
`externalTargets` принимает IP и CIDR, а не hostname. В отчёте фиксируйте оба LSN — `receive_lsn` и
`replay_lsn`, а не только replay lag.

### `zone-partition` — это не отказ зоны

`NetworkChaos partition` меняет только сетевые правила между подами. Узлы
зоны продолжают работать, kubelet продлевает аренды, API server отвечает, а
диски с данными остаются на месте. Поэтому сценарий отвечает на вопрос
«что будет, если primary потеряет связь с репликами в других зонах», а не
«что будет, если зона выключится целиком».

Разница принципиальная:

- Patroni у Zalando и Percona продолжает держать лидерский ключ в
  Kubernetes, поэтому повышения может не быть;
- CloudNativePG видит primary через API и тоже не повышает реплику.

Отказ зоны как железа проверяется отдельно: `yc compute instance stop` с
выключенным `auto_repair`, чтобы узел не пересоздался автоматически. Только
тогда под с зональным PVC останется `Pending`, а кластер потеряет и узел, и
kubelet, и доступ к диску. Результаты этих двух сценариев нельзя смешивать.

## Чего эти эксперименты не проверяют

- **Отказ зоны как железа.** `NetworkChaos` изолирует сеть, но диски, узлы,
  kubelet и API server остаются на месте. `zone-partition` — это проверка
  сетевой изоляции, а не отказа зоны. Потерю зоны проверяет
  `yc compute instance stop` с выключенным `auto_repair`: под с зональным PVC
  останется `Pending`, пока зона не вернётся.
- **Потерю диска.** Ни `PodChaos`, ни `NetworkChaos` не удаляют данные;
  сценарий с потерей диска требует отдельного стенда и бэкапов.
- **Fencing при split-brain.** `primary-partition` рвёт связь primary с
  репликами и S3, но не с API server. Чтобы проверить, что потерявший Lease
  primary действительно останавливает PostgreSQL, нужно дополнительно
  изолировать под от API server или остановить kubelet (issue #59).
- **Отказ control plane.** Мастер Kubernetes зональный в `ru-central1-d`.
  Если узел зоны `d` выключится, вместе с ним уйдёт API server: это уже
  проверка отказа control plane, а не кворума данных, и автоматического
  повышения в ней не будет. `zone-partition` зоны `d` такого не проверяет:
  он изолирует поды зоны от подов других зон, но API server остаётся
  доступен.

`NetworkChaos` работает через `tc` в network namespace пода. На Cilium в
туннельном режиме VxLAN правила надо проверить отдельно: если `tc` не
видит трафик до инкапсуляции, остаётся cloud-level остановка узла. Для
`pod-failure` нужен доступный pause-образ; в `values.yaml` указан
`registry.k8s.io/pause:3.10`.

## Что записывать в отчёт

До эксперимента и после него снимите одинаковый набор:

```bash
# размещение подов и зоны
kubectl -n postgresql-lab get pods -o wide

# лаг и sync-состояние на primary (подставьте свой вариант)
kubectl -n postgresql-lab exec <primary> -c postgres -- \
  psql -U postgres -c \
  'SELECT client_addr, state, sync_state, write_lag, flush_lag, replay_lag FROM pg_stat_replication;'

# текущий LSN до отказа
kubectl -n postgresql-lab exec <primary> -c postgres -- \
  psql -U postgres -Atc 'SELECT pg_current_wal_lsn();'
```

Для RPO нужен непрерывный писатель с монотонным `seq`: подтверждённый
клиентом максимум сравнивается с фактическим после восстановления. Отдельно
считайте записи, на которые клиент получил ошибку: они не подтверждены, но
могли попасть в WAL. Метрики latency и ошибок снимайте на клиенте, а не на
primary: иначе в них попадёт только серверная часть.

Нагрузочный профиль удобнее снимать до Chaos-эксперимента и повторять его
под тем же экспериментом: `python3 e2e/run.py load --variants <вариант>`
даёт TPS, p50/p95/p99 и лаг, а `chaos/run.sh delay` или `stress` — условия,
в которых эти числа получены. Смешивать baseline без нагрузки с выводом о
p99 под задержкой нельзя.

Готового сборщика метрик в `run.sh` нет: слой Chaos Mesh отвечает за
воспроизводимость отказа, а измерения остаются за `e2e/` и внешним
нагрузочным клиентом. Это сознательно: `PodChaos` не должен зависеть от
формата отчёта.

## Уборка

```bash
./chaos/run.sh cleanup
kubectl -n postgresql-lab get podchaos,networkchaos,stresschaos
```

Завершённые CR остаются в namespace до `cleanup` — по ним видно, что именно
применялось. Удаление Chaos Mesh (`helm uninstall chaos-mesh -n chaos-mesh`)
эксперименты не отменяет, поэтому сначала `cleanup`, потом uninstall.
