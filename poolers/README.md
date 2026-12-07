# Внешние пулеры

Стенд отвечает на вопрос [issue #72](https://github.com/patsevanton/k8s-postgresql-lab/issues/72):
можно ли заменить родной пулер оператора на стороннюю реализацию и что для
этого нужно. Родной пулер у каждого варианта свой — CR `Pooler` у
CloudNativePG, секция `connectionPooler` у Zalando, `proxy.pgBouncer` у
Percona и sidecar у StackGres, — и все четыре работают на pgBouncer.

Ни один из четырёх операторов не поддерживает не-PgBouncer нативно: они не
переключают внешний пулер за primary, не создают ему пользователей и не
обновляют конфиг. Значит, внешний пулер ставится отдельным
Deployment/StatefulSet и Service, а всё остальное — забота его собственной
конфигурации. Это и проверяют сценарии.

## Что должен уметь пулер, чтобы заменить pgBouncer в стенде

- **`session`.** Клиентский трафик в стенде идёт в session-режиме: нагрузочный
  профиль держит постоянные соединения, и в `session` каждое занимает
  серверное соединение до отключения. `transaction` — отдельный сценарий: он
  даёт настоящее мультиплексирование, но ломает состояние сессии и
  подготовленные выражения.
- **Своя аутентификация.** CloudNativePG создаёт роль `cnpg_pooler_pgbouncer`
  и функцию `user_search`, Zalando — роль `pooler` и `user_lookup`, Percona
  собирает конфиг и секреты pgBouncer, StackGres берёт `pgbouncer.ini` из
  `SGPoolingConfig`. Внешнему пулеру нужен свой `users.toml`/`userlist` или
  `auth_query`; иначе клиент не пройдёт аутентификацию.
- **TLS для клиентов.** У Zalando пулер принимает клиентов только по TLS, и
  клиенты стенда ходят с `sslmode=require`. Внешнему пулеру нужен свой
  сертификат, иначе придётся менять `sslmode` в тестах.
- **Переподключение после смены primary.** Оператор внешний пулер не
  сопровождает: пулер должен сам заметить, что сервис primary теперь ведёт на
  другой под, и открыть новые серверные соединения. Это замеряет сценарий
  `failover`.

## Альтернативы

Состояние проектов — на 2026-12-06, по данным из issue #72.

| Альтернатива | Образ | Состояние | В стенде |
|---|---|---|---|
| pgBouncer (родной) | образ оператора | baseline стенда | все четыре варианта |
| [PgDog](https://github.com/pgdogdev/pgdog) | `ghcr.io/pgdogdev/pgdog` | активен: push 2026-12-04, 5.7k★; есть Helm-чарт `pgdogdev/pgdog` | пилот на `cnpg`: `poolers/pgdog/values.yaml`, `--pooler pgdog` |
| [Odyssey](https://github.com/yandex/odyssey) | `ghcr.io/yandex/odyssey` | активен: push 2026-12-03, 3.6k★; теги `master-*` и `edge` | не подключён: чарта нет, нужен Deployment с конфигом; следующий на очереди |
| [PgDoorman](https://github.com/ozontech/pg_doorman) | `ghcr.io/ozontech/pg_doorman` | новый: 301★, тег `v2.2.1` | не подключён: проект молодой, проверять после PgDog |
| [Supavisor](https://github.com/supabase/supavisor) | `supabase/supavisor:2.10.3` | активен: push 2026-12-04 | не подходит: tenant-модель и отдельная PostgreSQL для метаданных — для одного кластера избыточно |
| [PgCat](https://github.com/postgresml/pgcat) | `ghcr.io/postgresml/pgcat` | заморожен: релиз `0.2.5` (2024-11-11), push 2025-02-27 | нет: проект не развивается |
| [Pgpool-II](https://github.com/pgpool/pgpool2) | `pgpool/pgpool` | образ 2023 года при upstream 4.7.3 (2026-09-29) | нет: свежей официальной сборки нет; это ещё и middleware с балансировкой |
| [pgagroal](https://github.com/pgagroal/pgagroal) | официального нет | активен: push 2026-12-04 | нет: образ предлагается собирать из `contrib/docker/Dockerfile.alpine` |

## PgDog: пилот

Установка — Helm-чартом: он собирает `pgdog.toml` и `users.toml` из values,
отдаёт Deployment, Service, PDB и правила раскладки. Свои манифесты пришлось
бы догонять вслед за upstream.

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

Что задано в [values](pgdog/values.yaml) и почему:

- три реплики, `poolerMode: session`, `defaultPoolSize: 90` — как у pgBouncer
  в CR операторов: 3 × 90 = 270 серверных соединений на 240 клиентов
  нагрузочного профиля;
- `port: 6432` — у PgDog порт не совпадает с PostgreSQL, в отличие от
  pgBouncer; клиентский хост и порт в e2e берутся из пулера, а не зашиты;
- `tlsGenerateSelfSignedCert: true` — клиенты стенда ходят с
  `sslmode=require`, сертификат генерирует чарт;
- PDB `maxUnavailable: 1` и жёсткий зональный spread из values, а не дефолты
  чарта;
- `databases[0].host` — сервис primary варианта. Пользователь и пароль — те
  же, что у варианта: `--set-string` подставляет пароль из секрета, поэтому
  отдельная учётка для пулера не нужна.

Перед установкой родной пулер гасится, иначе два пулера смотрят на один
сервис primary:

| Вариант | Родной пулер | Как отключается |
|---|---|---|
| `cnpg` | CR `Pooler` | CR не применяется, существующий удаляется |
| `zalando` | `connectionPooler` | `kubectl patch` CR: `spec.enableConnectionPooler: false` |
| `percona` | `proxy.pgBouncer` | `kubectl patch` CR: `spec.proxy.pgBouncer.replicas: 0` |
| `stackgres` | sidecar | `kubectl patch` CR: `spec.pods.disableConnectionPooling: true` |

В e2e это делает `variant.disable_builtin_pooler()`; у CloudNativePG метод
удаляет CR пулера, у остальных патчит живой CR, поэтому вызывается после
установки варианта. Следом `variant.wait_builtin_pooler_gone()` ждёт, пока
оператор снимет поды: удаление CR возвращается раньше, чем поды исчезают, и
иначе проверка «родного пулера нет» увидела бы ещё живой pgBouncer.

## Прогон

```bash
cd e2e
python3 run.py install  --variants cnpg --pooler pgdog
python3 run.py collect  --variants cnpg --pooler pgdog
python3 run.py load     --variants cnpg --pooler pgdog
python3 run.py failover --variants cnpg --pooler pgdog
```

`--pooler` ставится на один вариант за прогон: внешний пулер смотрит на
сервис primary одного кластера. `install` и `pooler` ставят пулер и гасят
родной; `collect`, `load` и `failover` только используют уже поставленный.

Порядок прогона для сравнения:

1. baseline: `load --variants cnpg` без `--pooler` — путь через родной
   pgBouncer и путь через сервис primary;
2. пилот: `load --variants cnpg --pooler pgdog` — путь через PgDog;
3. отказ: `failover --variants cnpg` и `--pooler pgdog` — окно записи через
   пулер после удаления primary;
4. в отчёте сравниваются TPS, p50/p95/p99, failed-транзакции и
   `t_first_write_pooler_s`.

## Как добавить следующую реализацию

1. Положить values или манифесты в `poolers/<имя>/`.
2. Добавить `PoolerSpec` в `POOLERS` в `e2e/lab/poolers.py`: чарт или
   манифесты, версия, порт, режим, селектор подов.
3. Прогнать `run.py pooler`, `load` и `failover` с `--pooler <имя>`.
4. Записать результат и ограничения в корневой README.

Если у реализации нет Helm-чарта (Odyssey, PgDoorman), понадобится
`ExternalPooler`-наследник, который применяет манифесты: конфиг с
пользователем, Deployment с TLS и Service. Место для него — тот же
`e2e/lab/poolers.py`.

## Ограничения

- Живого прогона ещё не было: в репозитории нет поднятого стенда, поэтому
  values и код проверены `helm template` и разбором, а не запуском. Числа в
  корневом README появятся после прогона.
- PgDog сравнивается на одном адресе — primary. Read/write split и раздача
  чтения по репликам в стенде не включены: они добавили бы вторую переменную
  к сравнению пулеров.
- `session`-режим у всех: `transaction` — отдельный сценарий, он ломает
  состояние сессии и подготовленные выражения.
- У PgDog есть enterprise-редакция. В стенде используется только открытая
  часть: чарт и образ из публичных источников.
