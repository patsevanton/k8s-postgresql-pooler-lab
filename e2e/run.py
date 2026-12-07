#!/usr/bin/env python3
"""E2E-прогон стенда PostgreSQL в Kubernetes.

Запуск из каталога e2e:

    python3 run.py install          # поставить все варианты
    python3 run.py pooler --pooler pgdog   # внешний пулер вместо pgBouncer
    python3 run.py collect          # функциональные проверки, PDB и версии
    python3 run.py drain            # реально вытеснить поды с каждого узла
    python3 run.py failover         # удалить primary у автоfailover-вариантов
    python3 run.py sync-failover    # удалить sync-реплику и проверить переезд
    python3 run.py sync-commit      # показать обход sync через synchronous_commit
    python3 run.py rpo              # запись + отказ + подсчёт потерь
    python3 run.py load             # pgbench: TPS, перцентили, лаг
    python3 run.py backup           # бэкап в Object Storage и восстановление
    python3 run.py all              # всё подряд

KUBECONFIG берётся из окружения, namespace — postgresql-lab.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

E2E_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(E2E_DIR))

from lab.backup import BackupError, BackupScenario  # noqa: E402
from lab.cluster import Kubectl, KubectlError  # noqa: E402
from lab.config import Config  # noqa: E402
from lab.load import LoadClient  # noqa: E402
from lab.pg import LAG_SQL, replication_lag  # noqa: E402
from lab.poolers import POOLERS, ExternalPooler, build_pooler  # noqa: E402
from lab.report import RunReport, utc_now  # noqa: E402
from lab.workload import ClientWorkload  # noqa: E402
from variants.cnpg import CloudNativePG  # noqa: E402
from variants.percona import Percona  # noqa: E402
from variants.stackgres import StackGres  # noqa: E402
from variants.zalando import Zalando  # noqa: E402

CLASSES = {
    "cnpg": CloudNativePG,
    "zalando": Zalando,
    "percona": Percona,
    "stackgres": StackGres,
}


def kube(config: Config) -> Kubectl:
    return Kubectl(namespace=config.namespace, kubeconfig=config.kubeconfig)


def build_variants(config: Config, selected: tuple[str, ...] | None = None):
    kubectl = kube(config)
    names = selected or config.variants
    return {name: CLASSES[name](kubectl, config) for name in names}


def ensure_namespace(kubectl: Kubectl) -> None:
    completed = kubectl.run(
        ["create", "namespace", kubectl.namespace, "--dry-run=client", "-o", "yaml"],
        check=False,
    )
    if completed.returncode == 0:
        kubectl.run(["apply", "-f", "-"], input_text=completed.stdout)


def service_probe(
    variant,
    *,
    host: str | None = None,
    port: int = 5432,
    user: str | None = None,
    database: str | None = None,
    sql: str = "SELECT 1",
    timeout: float = 15.0,
) -> str:
    """psql из пода с данными в сервис — настоящий клиентский путь."""

    target = None
    for name in variant.data_pods():
        try:
            if variant.kubectl.pod_is_ready(name):
                target = name
                break
        except KubectlError:
            continue
    if target is None:
        raise KubectlError(["get", "pods"], 1, "нет готового пода с данными")

    password = variant.password()
    command = [
        "env",
        "PGPASSWORD=" + password,
        f"PGSSLMODE={variant.sslmode}",
        "PGCONNECT_TIMEOUT=5",
        "psql",
        "-X",
        "-q",
        "-A",
        "-t",
        "-v",
        "ON_ERROR_STOP=1",
        "-h",
        host or variant.service_host,
        "-p",
        str(port),
        "-U",
        user or variant.user,
        "-d",
        database or variant.database,
        "-c",
        sql,
    ]
    return variant.kubectl.exec(
        target,
        command,
        container=variant.container,
        timeout=timeout,
    )


def wait_service_write(
    variant,
    *,
    timeout: float,
    host: str | None = None,
    port: int = 5432,
    started: float | None = None,
    sql: str = "SELECT 1",
) -> tuple[float, str]:
    started = time.monotonic() if started is None else started
    last = ""
    while time.monotonic() - started < timeout:
        try:
            value = service_probe(variant, host=host, port=port, sql=sql).strip()
        except (KubectlError, TimeoutError) as exc:
            last = str(exc)
        else:
            # INSERT не печатает результат: успешный запуск уже означает,
            # что коммит прошёл. У SELECT проверяем само значение.
            if sql != "SELECT 1" or value == "1":
                return time.monotonic() - started, ""
        time.sleep(0.5)
    return -1.0, last


def functional(variant, report: RunReport) -> None:
    name = variant.name
    description = variant.describe()
    report.add_description(name, description)
    print(f"[{name}] {json.dumps(description, ensure_ascii=False)[:400]}")

    health = description.get("health") or {}
    separation = variant.sync_zone_report()
    invariants = {
        "server_version": bool(description.get("server_version")),
        "replicas_expected": health.get("streaming_replicas", 0)
        >= variant.expected_replicas,
        "synchronous_expected": health.get("synchronous_replicas", 0)
        == variant.expected_synchronous,
        "sync_zone_separated": bool(separation.get("separated")),
        "all_zones": len(description.get("zones") or []) == 3,
    }

    metrics = {"sync_zone": separation}
    try:
        variant.psql(
            "CREATE TABLE IF NOT EXISTS e2e_check (id serial primary key, v text, ts timestamptz default now())",
            database="postgres",
        )
        variant.psql("INSERT INTO e2e_check(v) VALUES ('direct')", database="postgres")
        metrics["direct_select"] = variant.psql(
            "SELECT count(*) FROM e2e_check", database="postgres"
        ).strip()
        invariants["direct_write"] = int(metrics["direct_select"]) >= 1
    except (KubectlError, TimeoutError) as exc:
        invariants["direct_write"] = False
        metrics["direct_error"] = str(exc)[:300]

    try:
        service_probe(
            variant,
            sql="CREATE TABLE IF NOT EXISTS e2e_service (id serial primary key, v text)",
        )
        service_probe(variant, sql="INSERT INTO e2e_service(v) VALUES ('service')")
        metrics["service_select"] = service_probe(
            variant, sql="SELECT count(*) FROM e2e_service"
        ).strip()
        invariants["service_write"] = int(metrics["service_select"]) >= 1
    except (KubectlError, TimeoutError) as exc:
        invariants["service_write"] = False
        metrics["service_error"] = str(exc)[:300]

    pooler_host = variant.pooler_host()
    if pooler_host:
        try:
            service_probe(
                variant, host=pooler_host, port=variant.pooler_port, sql="SELECT 1"
            )
            invariants["pooler"] = True
        except (KubectlError, TimeoutError) as exc:
            invariants["pooler"] = False
            metrics["pooler_error"] = str(exc)[:300]

    report.add_scenario(
        name,
        "functional",
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def collect(variant, report: RunReport) -> None:
    report.add_scenario(
        variant.name,
        "pdb",
        "pass",
        metrics={"pdbs": variant.pdb_info()},
    )


def drain(kubectl: Kubectl, variants, report: RunReport, config: Config) -> None:
    """Реально вытесняет поды с каждого узла и возвращает узел в строй.

    В отличие от проверки одного PDB, `kubectl drain` без `--dry-run`
    действительно выселяет поды: видно, какие поды переехали, а где
    вытеснение встало на бюджете (например, на primary). После каждого узла
    узел возвращается через `uncordon`, дожидаемся Ready и готовности
    вариантов — иначе следующий drain работал бы на полуразобранном стенде.
    """

    nodes: dict[str, Any] = {}
    for node in kubectl.nodes():
        name = node.name
        before = kubectl.pods_on_node(name)
        started = time.monotonic()
        try:
            ok, output = kubectl.drain(name, timeout=config.drain_timeout)
        except KubectlError as exc:
            ok, output = False, str(exc)
        finally:
            # Даже если drain встал на PDB или по таймауту, узел уже
            # переведён в cordon: без uncordon стенд остаётся полуживым.
            kubectl.uncordon(name)
        elapsed = round(time.monotonic() - started, 1)
        after = kubectl.pods_on_node(name)
        restored = True
        try:
            kubectl.wait_node_ready(name, timeout=config.recovery_timeout)
        except TimeoutError:
            restored = False
        for variant in variants.values():
            try:
                variant.wait_healthy(timeout=config.recovery_timeout)
            except TimeoutError:
                restored = False
        nodes[name] = {
            "ok": ok,
            "elapsed_s": elapsed,
            "evicted": sorted(set(before) - set(after)),
            "restored": restored,
            "output": output[-400:],
        }

    report.add_scenario(
        "cluster",
        "drain",
        "pass" if all(node["restored"] for node in nodes.values()) else "fail",
        metrics={"nodes": nodes},
    )


def failover(variant, report: RunReport, config: Config) -> None:
    """Удаляет под текущего primary и меряет окно недоступности записи.

    Главная метрика — время до первой успешной записи через сервис primary:
    именно её видит приложение. Смена имени primary фиксируется отдельно:
    StatefulSet успевает пересоздать под раньше, чем истечёт лидерский ключ,
    и тогда Patroni возвращает лидерство тому же поду — это не ошибка, а
    отсутствие простоя.
    """

    old = variant.primary_pod()
    metrics = {"old_primary": old}
    try:
        resource = variant.kubectl.pod(old)
        metrics["old_node"] = variant.kubectl.pod_node(resource)
        metrics["old_zone"] = variant.kubectl.pod_zone(resource)
    except KubectlError:
        pass

    pooler_host = variant.pooler_host()
    pooler_port = variant.pooler_port

    started = time.monotonic()
    variant.kubectl.delete_pod(old, wait=False)

    direct_elapsed, error = wait_service_write(
        variant, timeout=config.failover_timeout, started=started
    )
    metrics["t_first_write_s"] = round(direct_elapsed, 2) if direct_elapsed >= 0 else None
    if error:
        metrics["write_error"] = error[:300]

    changed_at = None
    try:
        new = variant.wait_for_new_primary(old, timeout=15)
        changed_at = round(time.monotonic() - started, 2)
    except TimeoutError:
        try:
            new = variant.primary_pod()
        except (KubectlError, TimeoutError):
            new = None
    metrics["new_primary"] = new
    metrics["primary_changed"] = new is not None and new != old
    metrics["t_primary_changed_s"] = changed_at

    # Замер через пулер идёт от того же удаления: у Percona пулер переживает
    # смену лидера хуже прямого сервиса (issue #1850). Для внешнего пулера
    # это главный замер: оператор его не сопровождает, и переподключение к
    # новому primary — ответственность самого пулера (issue #72).
    if pooler_host:
        elapsed, error = wait_service_write(
            variant,
            host=pooler_host,
            port=pooler_port,
            timeout=config.failover_timeout,
            started=started,
        )
        metrics["t_first_write_pooler_s"] = round(elapsed, 2) if elapsed >= 0 else None
        metrics["pooler_kind"] = variant.pooler_kind
        if error:
            metrics["pooler_write_error"] = error[:300]

    try:
        variant.wait_healthy(timeout=config.recovery_timeout)
        metrics["t_healthy_s"] = round(time.monotonic() - started, 2)
        healthy = True
    except TimeoutError:
        healthy = False
    report.add_scenario(
        variant.name,
        "failover",
        "pass" if healthy and direct_elapsed >= 0 else "fail",
        metrics=metrics,
        invariants={"single_primary": not variant.split_brain()},
    )


def sync_failover(variant, report: RunReport, config: Config) -> None:
    """Удаляет под sync-реплики и проверяет переезд синхронности.

    Требование к режиму: одна реплика `sync`, вторая `async`. После удаления
    sync-пода вторая должна стать `sync`, а кластер — снова сойтись к одной
    sync-реплике. Кто её держит после возврата пода, зависит от оператора:
    Patroni оставляет sync на выжившей реплике, CloudNativePG возвращает её
    первой по приоритету (по имени) готовой реплике. При строгом режиме
    запись в это время стоит, поэтому отдельно меряется время до первой
    успешной записи через сервис primary.
    """

    name = variant.name
    metrics: dict[str, Any] = {}
    invariants: dict[str, bool] = {}

    before = variant.sync_zone_report()
    metrics["sync_before"] = before
    sync_before = list(before.get("sync_pods") or [])
    invariants["sync_found"] = len(sync_before) == variant.expected_synchronous
    invariants["separated_before"] = bool(before.get("separated"))
    if len(sync_before) != variant.expected_synchronous:
        report.add_scenario(
            name, "sync_failover", "fail", metrics=metrics, invariants=invariants
        )
        return

    victim = sync_before[0]
    metrics["victim"] = victim

    # Таблица для измерения окна записи: SELECT 1 проходит и при
    # заблокированных коммитах, поэтому нужна настоящая запись в WAL.
    try:
        variant.psql("CREATE SCHEMA IF NOT EXISTS e2e", database=variant.database)
        variant.psql(
            "CREATE TABLE IF NOT EXISTS e2e.sync_probe (ts timestamptz default now())",
            database=variant.database,
        )
        variant.psql(
            f"GRANT ALL ON TABLE e2e.sync_probe TO {variant.user}",
            database=variant.database,
        )
        variant.psql(
            f"GRANT USAGE ON SCHEMA e2e TO {variant.user}",
            database=variant.database,
        )
        probe = "INSERT INTO e2e.sync_probe DEFAULT VALUES"
    except (KubectlError, TimeoutError) as exc:
        metrics["probe_error"] = str(exc)[:300]
        probe = "SELECT 1"

    started = time.monotonic()
    variant.kubectl.delete_pod(victim, wait=False)

    # Наблюдаем за сменой sync-реплики в фоне, пока меряем окно записи.
    # Patroni отдаёт sync обратно вернувшемуся поду через несколько секунд,
    # поэтому проверка `moved()` в основном потоке после записи может этот
    # момент пропустить. Смена sync — наблюдаемый факт, а не требование:
    # контракт держится на том, что запись возобновилась и sync-реплика одна.
    observed: list[str] = []
    stop_watch = threading.Event()

    def watch_sync() -> None:
        while not stop_watch.is_set():
            try:
                pods = variant.synchronous_pods()
            except (KubectlError, TimeoutError):
                pods = []
            if len(pods) == variant.expected_synchronous and victim not in pods:
                observed.append(pods[0])
                return
            time.sleep(0.5)

    watcher = threading.Thread(target=watch_sync, daemon=True)
    watcher.start()
    elapsed, error = wait_service_write(
        variant,
        timeout=config.failover_timeout,
        started=started,
        sql=probe,
    )
    stop_watch.set()
    watcher.join(timeout=10)

    invariants["write_resumed"] = elapsed >= 0
    metrics["t_first_write_s"] = round(elapsed, 2) if elapsed >= 0 else None
    metrics["sync_moved_observed"] = observed[0] if observed else None
    if error:
        metrics["write_error"] = error[:300]

    try:
        variant.kubectl.wait_pod_ready(victim, timeout=config.recovery_timeout)
        invariants["victim_ready"] = True
        metrics["t_victim_ready_s"] = round(time.monotonic() - started, 2)
    except TimeoutError:
        invariants["victim_ready"] = False

    # Кластер должен снова сойтись к одной sync-реплике. Кто именно её
    # держит — зависит от оператора: Patroni оставляет sync на выжившей
    # реплике, CloudNativePG возвращает её первой по приоритету (по имени)
    # готовой реплике, поэтому вернувшаяся может снова стать sync.
    def sync_restored() -> dict[str, str] | None:
        states = variant.replication_states_by_pod()
        sync_pods = [
            pod for pod, state in states.items() if state in {"sync", "quorum"}
        ]
        if len(sync_pods) == variant.expected_synchronous:
            return states
        return None

    try:
        states_after = variant.kubectl.wait_for(
            sync_restored,
            timeout=config.recovery_timeout,
            interval=1,
            description=f"{name}: снова {variant.expected_synchronous} sync-реплика",
        )
        invariants["sync_restored"] = True
        metrics["t_sync_restored_s"] = round(time.monotonic() - started, 2)
    except TimeoutError:
        invariants["sync_restored"] = False
        try:
            states_after = variant.replication_states_by_pod()
        except (KubectlError, TimeoutError):
            states_after = {}
    metrics["sync_state_by_pod_after"] = states_after
    metrics["victim_state_after"] = states_after.get(victim)

    after_report = variant.sync_zone_report()
    metrics["sync_after_report"] = after_report
    invariants["sync_count_after"] = (
        len(after_report.get("sync_pods") or []) == variant.expected_synchronous
    )
    invariants["separated_after"] = bool(after_report.get("separated"))

    invariants["healthy"] = True
    try:
        variant.wait_healthy(timeout=config.recovery_timeout)
        metrics["t_healthy_s"] = round(time.monotonic() - started, 2)
    except TimeoutError:
        invariants["healthy"] = False

    report.add_scenario(
        name,
        "sync_failover",
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def lag_snapshot(variant) -> dict:
    """Снимок лага репликации; ошибка не должна ронять сценарий."""

    try:
        payload = variant.sql_json(LAG_SQL)
    except (KubectlError, TimeoutError, ValueError):
        return {}
    return replication_lag(payload or {})


def _cpu_millicores(value: str) -> int:
    if value.endswith("m"):
        return int(float(value[:-1]))
    return int(float(value) * 1000)


def _memory_mi(value: str) -> int:
    if value.endswith("Mi"):
        return int(float(value[:-2]))
    if value.endswith("Gi"):
        return int(float(value[:-2]) * 1024)
    if value.endswith("Ki"):
        return int(float(value[:-2]) / 1024)
    return int(float(value) / (1024 * 1024))


def top_usage(
    kubectl: Kubectl, *, prefixes: tuple[str, ...] = (), names: tuple[str, ...] = ()
) -> dict[str, dict[str, int]]:
    """Текущее потребление подов по `kubectl top`.

    Без фильтров возвращает все поды namespace: для нагрузки нужны и поды
    варианта, и генераторы, иначе узкое место клиента выглядит как узкое
    место базы.
    """

    try:
        completed = kubectl.run(
            ["top", "pods", "--no-headers"],
            namespace=kubectl.namespace,
            check=False,
            timeout=30,
        )
    except (KubectlError, TimeoutError):
        return {}
    wanted = set(names)
    usage: dict[str, dict[str, int]] = {}
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        name, cpu, memory = parts[0], parts[1], parts[2]
        if wanted:
            if name not in wanted:
                continue
        elif prefixes and not name.startswith(prefixes):
            continue
        try:
            usage[name] = {
                "cpu_m": _cpu_millicores(cpu),
                "memory_mi": _memory_mi(memory),
            }
        except ValueError:
            continue
    return usage


def node_usage(kubectl: Kubectl) -> dict[str, dict[str, float]]:
    """CPU и память узлов: на шести узлах 4 vCPU общий потолок виден сразу."""

    try:
        completed = kubectl.run(
            ["top", "nodes", "--no-headers"], check=False, timeout=30
        )
    except (KubectlError, TimeoutError):
        return {}
    usage: dict[str, dict[str, float]] = {}
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        name, cpu, cpu_percent, memory = parts[0], parts[1], parts[2], parts[3]
        try:
            usage[name] = {
                "cpu_m": float(_cpu_millicores(cpu)),
                "cpu_percent": float(cpu_percent.rstrip("%")),
                "memory_mi": float(_memory_mi(memory)),
                "memory_percent": float(parts[4].rstrip("%")) if len(parts) > 4 else 0.0,
            }
        except ValueError:
            continue
    return usage


def pod_limits(kubectl: Kubectl, *, prefixes: tuple[str, ...]) -> dict[str, dict[str, int]]:
    """Суммарные лимиты контейнеров пода: без них `kubectl top` не говорит,
    упёрся под в потолок или просто работал."""

    limits: dict[str, dict[str, int]] = {}
    for pod in kubectl.pods():
        if prefixes and not pod.name.startswith(prefixes):
            continue
        cpu_m = 0
        memory_mi = 0
        spec = pod.raw.get("spec") or {}
        for container in spec.get("containers") or []:
            resources = (container.get("resources") or {}).get("limits") or {}
            try:
                cpu_m += _cpu_millicores(str(resources.get("cpu") or "0"))
                memory_mi += _memory_mi(str(resources.get("memory") or "0"))
            except ValueError:
                continue
        limits[pod.name] = {"cpu_m": cpu_m, "memory_mi": memory_mi}
    return limits


def merge_usage(
    peaks: dict[str, dict[str, int]], snapshot: dict[str, dict[str, int]]
) -> None:
    for pod, values in snapshot.items():
        current = peaks.setdefault(pod, {"cpu_m": 0, "memory_mi": 0})
        current["cpu_m"] = max(current["cpu_m"], values["cpu_m"])
        current["memory_mi"] = max(current["memory_mi"], values["memory_mi"])


def merge_node_usage(
    peaks: dict[str, dict[str, float]], snapshot: dict[str, dict[str, float]]
) -> None:
    for node, values in snapshot.items():
        current = peaks.setdefault(
            node,
            {"cpu_m": 0.0, "cpu_percent": 0.0, "memory_mi": 0.0, "memory_percent": 0.0},
        )
        for key, value in values.items():
            current[key] = max(current.get(key, 0.0), value)


def bottleneck(
    usage: dict[str, dict[str, int]],
    limits: dict[str, dict[str, int]],
    *,
    threshold: float = 0.85,
) -> list[dict[str, Any]]:
    """Поды, которые подошли к своему лимиту CPU или памяти.

    Список отсортирован по доле лимита: первый элемент — самый вероятный
    ограничитель, из-за которого TPS перестал расти. Именно это и нужно
    предлагать в PR — поднять лимит или добавить реплик, а не гадать.
    """

    items: list[dict[str, Any]] = []
    for pod, peak in usage.items():
        limit = limits.get(pod) or {}
        for resource, peak_key, limit_key in (
            ("cpu", "cpu_m", "cpu_m"),
            ("memory", "memory_mi", "memory_mi"),
        ):
            peak_value = peak.get(peak_key) or 0
            limit_value = limit.get(limit_key) or 0
            if not limit_value:
                continue
            ratio = peak_value / limit_value
            items.append(
                {
                    "pod": pod,
                    "resource": resource,
                    "peak": peak_value,
                    "limit": limit_value,
                    "ratio": round(ratio, 3),
                    "at_limit": ratio >= threshold,
                }
            )
    return sorted(items, key=lambda item: item["ratio"], reverse=True)


def merge_lag(samples: list[dict]) -> dict:
    merged: dict[str, float | int | None] = {}
    for key, aggregate in (
        ("max_write_lag_s", max),
        ("max_flush_lag_s", max),
        ("max_replay_lag_s", max),
        ("streaming", min),
        ("synchronous", min),
    ):
        values = [sample[key] for sample in samples if sample.get(key) is not None]
        merged[key] = aggregate(values) if values else None
    return merged


def pg_sync_settings(variant) -> dict[str, str]:
    """Настройки WAL/репликации с primary: без них TPS несравним между прогонами."""

    keys = (
        "synchronous_commit",
        "synchronous_standby_names",
        "max_connections",
        "shared_buffers",
        "work_mem",
        "wal_level",
    )
    settings: dict[str, str] = {}
    for key in keys:
        try:
            settings[key] = variant.psql(f"SHOW {key}", database="postgres").strip()
        except (KubectlError, TimeoutError):
            settings[key] = "unavailable"
    return settings


def _wait_setting(variant, key: str, expected: str, timeout: float = 15) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if variant.psql(f"SHOW {key}", database="postgres").strip() == expected:
                return True
        except (KubectlError, TimeoutError):
            pass
        time.sleep(0.5)
    return False


def sync_commit(variant, report: RunReport, config: Config) -> None:
    """Показывает, что RPO 0 держится на договорённости клиента, а не на кластере.

    Сильная проверка подменяет `synchronous_standby_names` именем
    несуществующей реплики: сессия с `synchronous_commit = on` не может
    подтвердить COMMIT и упирается в `statement_timeout`, а сессия с
    `synchronous_commit = local` коммитит сразу. Строка `local` есть на
    primary, но не подтверждена ни одной репликой и потеряется при его
    отказе; настройка восстанавливается в `finally`.

    Подмена идёт через `ALTER SYSTEM`, но CloudNativePG запускает PostgreSQL
    с `allow_alter_system = off` и отвечает `ALTER SYSTEM is not allowed in
    this environment`. Для такого варианта остаётся слабая проверка: сервер
    принимает `SET synchronous_commit = local` в сессии при кластерном
    дефолте `on`, то есть клиент может понизить гарантию, но показать
    остановку записи без правки конфигурации оператора нельзя. Это не отказ
    кластера, а демонстрация границы гарантии (issue #66).
    """

    name = variant.name
    metrics: dict[str, Any] = {}
    invariants: dict[str, bool] = {}
    original = variant.psql("SHOW synchronous_standby_names", database="postgres").strip()
    metrics["synchronous_standby_names_original"] = original
    # Пустое значение — strict sync не настроен, проверять нечего.
    if not original:
        report.add_scenario(
            name,
            "sync_commit",
            "skip",
            metrics=metrics,
            invariants=invariants,
            note="synchronous_standby_names пуст: strict sync не настроен",
        )
        return

    variant.psql("CREATE SCHEMA IF NOT EXISTS e2e", database=variant.database)
    variant.psql(
        "CREATE TABLE IF NOT EXISTS e2e.sync_commit_probe ("
        "id bigserial primary key, tag text, ts timestamptz default now())",
        database=variant.database,
    )
    variant.psql(
        "DELETE FROM e2e.sync_commit_probe WHERE tag IN "
        "('local', 'default', 'after')",
        database=variant.database,
    )

    bogus = "e2e_sync_commit_absent"
    block_ms = int(config.sync_commit_block_seconds * 1000)
    metrics["bogus_standby"] = bogus
    changed = False
    try:
        try:
            variant.psql(
                f"ALTER SYSTEM SET synchronous_standby_names = '{bogus}'",
                database="postgres",
            )
            variant.psql("SELECT pg_reload_conf()", database="postgres")
            changed = _wait_setting(
                variant, "synchronous_standby_names", bogus, timeout=15
            )
        except (KubectlError, TimeoutError) as exc:
            metrics["alter_system_error"] = str(exc)[:300]
            changed = False
        metrics["sync_check_scope"] = "cluster" if changed else "session"

        if changed:
            # Сессия обходит sync: COMMIT возвращается, не дожидаясь реплики.
            local_started = time.monotonic()
            try:
                variant.psql(
                    f"SET statement_timeout = {block_ms}; "
                    "SET synchronous_commit = local; "
                    "INSERT INTO e2e.sync_commit_probe(tag) VALUES ('local')",
                    database=variant.database,
                    timeout=config.sync_commit_block_seconds + 30,
                )
                invariants["local_committed"] = True
            except (KubectlError, TimeoutError) as exc:
                invariants["local_committed"] = False
                metrics["local_error"] = str(exc)[:300]
            metrics["local_commit_s"] = round(time.monotonic() - local_started, 3)

            # Дефолтная сессия ждёт несуществующую sync-реплику. Клиентский
            # таймаут не рвёт COMMIT на сервере, поэтому ждём появление
            # бэкенда в wait_event=SyncRep и снимаем его сами.
            default_started = time.monotonic()
            blocked: dict[str, Any] = {}

            def _blocked_insert() -> None:
                try:
                    variant.psql(
                        "INSERT INTO e2e.sync_commit_probe(tag) "
                        "VALUES ('default')",
                        database=variant.database,
                        timeout=25,
                    )
                    blocked["committed"] = True
                except (KubectlError, TimeoutError) as exc:
                    blocked["error"] = str(exc)[:300]

            thread = threading.Thread(target=_blocked_insert, daemon=True)
            thread.start()
            blocked_pid = None
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    raw = variant.psql(
                        "SELECT pid FROM pg_stat_activity "
                        "WHERE wait_event = 'SyncRep' "
                        "AND query LIKE '%sync_commit_probe%' "
                        "AND pid <> pg_backend_pid() LIMIT 1",
                        database="postgres",
                    ).strip()
                except (KubectlError, TimeoutError):
                    raw = ""
                if raw:
                    blocked_pid = int(raw)
                    break
                time.sleep(0.25)
            invariants["default_blocked"] = blocked_pid is not None
            metrics["default_wait_s"] = round(time.monotonic() - default_started, 3)
            if blocked_pid is not None:
                try:
                    variant.psql(
                        f"SELECT pg_terminate_backend({blocked_pid})",
                        database="postgres",
                    )
                except (KubectlError, TimeoutError) as exc:
                    metrics["terminate_error"] = str(exc)[:300]
            thread.join(timeout=15)
            # Клиент почти всегда видит ошибку: мы снимаем бэкенд сами.
            # Фактический COMMIT проверяем по строке ниже: Patroni может
            # вернуть synchronous_standby_names, пока бэкенд ещё ждёт.
            metrics["client_saw_error"] = bool(blocked.get("error"))
            if "error" in blocked:
                metrics["default_error"] = blocked["error"]
            # Убираем возможную строку, чтобы следующий прогон считал честно.
            try:
                leftover = variant.psql(
                    "SELECT count(*) FROM e2e.sync_commit_probe "
                    "WHERE tag = 'default'",
                    database=variant.database,
                ).strip()
                if leftover and int(leftover) > 0:
                    metrics["default_rows_left"] = int(leftover)
                    variant.psql(
                        "DELETE FROM e2e.sync_commit_probe "
                        "WHERE tag = 'default'",
                        database=variant.database,
                    )
            except (KubectlError, TimeoutError):
                pass
        else:
            # ALTER SYSTEM запрещён (CloudNativePG). Проверяем контракт
            # сессии: сервер принимает local при дефолте on.
            try:
                accepted = variant.psql(
                    "SET synchronous_commit = local; "
                    "INSERT INTO e2e.sync_commit_probe(tag) VALUES ('local'); "
                    "SHOW synchronous_commit",
                    database=variant.database,
                ).strip()
                invariants["local_accepted"] = accepted == "local"
                invariants["local_committed"] = True
            except (KubectlError, TimeoutError) as exc:
                invariants["local_accepted"] = False
                metrics["local_error"] = str(exc)[:300]
            metrics["mode_note"] = (
                "ALTER SYSTEM запрещён оператором: проверен только контракт "
                "сессии, без остановки записи."
            )
    finally:
        # Восстановление обязательно, если конфигурация всё-таки менялась.
        if changed:
            restored = False
            try:
                variant.psql(
                    "ALTER SYSTEM SET synchronous_standby_names = "
                    f"$e2e${original}$e2e$",
                    database="postgres",
                )
                variant.psql("SELECT pg_reload_conf()", database="postgres")
                restored = _wait_setting(
                    variant, "synchronous_standby_names", original, timeout=30
                )
            except (KubectlError, TimeoutError) as exc:
                metrics["restore_error"] = str(exc)[:300]
            invariants["settings_restored"] = restored
            metrics["synchronous_standby_names_restored"] = original

    # Без подмены обычная запись должна проходить: стенд не сломан.
    try:
        variant.psql(
            "INSERT INTO e2e.sync_commit_probe(tag) VALUES ('after')",
            database=variant.database,
        )
        invariants["write_resumed"] = True
    except (KubectlError, TimeoutError) as exc:
        invariants["write_resumed"] = False
        metrics["write_after_error"] = str(exc)[:300]

    # local-строка уже видна на primary, но не подтверждена ни одной репликой:
    # после failover её может не оказаться ни на ком другом. Считаем, сколько
    # таких строк осталось в таблице, чтобы отчёт не был голословным.
    try:
        rows = variant.psql(
            "SELECT tag || ':' || count(*) FROM e2e.sync_commit_probe "
            "WHERE tag IN ('local', 'default', 'after') GROUP BY tag ORDER BY tag",
            database=variant.database,
        )
        metrics["probe_rows"] = rows.strip()
        invariants["blocked_row_absent"] = "default:" not in rows
    except (KubectlError, TimeoutError):
        pass
    metrics["bypass_note"] = (
        "Строка tag=local записана с synchronous_commit=local: она есть на "
        "primary, но не гарантирована ни на одной реплике и может пропасть "
        "при отказе primary."
    )
    report.add_scenario(
        name,
        "sync_commit",
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def load(variant, report: RunReport, config: Config, path: str = "service") -> None:
    """Нагрузочный профиль pgbench: TPS, перцентили и лаг репликации.

    Это не отказ, а baseline: сколько вариант держит на постоянных
    соединениях. Запускать по одному варианту за прогон — четыре варианта
    одновременно делят CPU узлов и искажают сравнение. Путь `pooler`
    отдельно показывает потолок пулера: в session-режиме каждый клиент
    занимает серверное соединение до конца сессии.

    Путь `pooler` работает и для родного pgBouncer, и для внешней реализации:
    хост и порт берутся из варианта, а не из константы. У PgDog порт 6432,
    у pgBouncer — 5432, поэтому порт нельзя зашивать в генератор.
    """

    # Сценарий rpo только что переключил primary. Если стартовать генераторы
    # сразу, часть клиентов не подключится к ещё не готовому кластеру, и TPS
    # с перцентилями будут занижены. Ждём готовности явно.
    variant.wait_ready()

    variant.psql("CREATE SCHEMA IF NOT EXISTS e2e", database=variant.database)
    variant.psql(
        "CREATE TABLE IF NOT EXISTS e2e.load ("
        "id bigserial primary key, client int not null, payload text, "
        "ts timestamptz default now())",
        database=variant.database,
    )
    # Чистый старт: иначе диск заполнится прошлыми прогонами, а TPS будет
    # падать на autovacuum.
    variant.psql("TRUNCATE e2e.load", database=variant.database)
    try:
        variant.psql(f"GRANT ALL ON TABLE e2e.load TO {variant.user}", database=variant.database)
        variant.psql(f"GRANT USAGE, CREATE ON SCHEMA e2e TO {variant.user}", database=variant.database)
        variant.psql(f"GRANT ALL ON SEQUENCE e2e.load_id_seq TO {variant.user}", database=variant.database)
    except KubectlError:
        pass

    primary_node = None
    try:
        primary_node = variant.kubectl.pod_node(variant.primary_pod())
    except (KubectlError, TimeoutError):
        pass
    # Генератор на узле с primary делил бы CPU с базой, поэтому нагрузка
    # идёт с остальных узлов. Автоматически — по одному поду на узел.
    load_nodes = [
        node.name for node in variant.kubectl.nodes() if node.name != primary_node
    ]
    if load_nodes:
        generators = min(config.load_generators or len(load_nodes), len(load_nodes))
        nodes: tuple[str, ...] = tuple(load_nodes[:generators])
    else:
        generators = config.load_generators or 1
        nodes = ()

    if path == "pooler":
        host = variant.pooler_host()
        if not host:
            print(f"[{variant.name}] пулера нет, путь pooler пропущен")
            return
        port = variant.pooler_port
        pod_name = "e2e-load-pooler"
        scenario = "load_pooler"
    else:
        host = variant.service_host
        port = 5432
        pod_name = "e2e-load"
        scenario = "load"

    sync_settings = pg_sync_settings(variant)
    client = LoadClient(
        variant.kubectl,
        variant.load_config(
            generators=generators,
            nodes=nodes,
            host=host,
            port=port,
            name=pod_name,
            sync_commit=config.load_sync_commit,
        ),
    )
    client.create()
    # Поды внешнего пулера считаются частью стенда варианта: он стоит в
    # namespace рядом и его пик тоже нужен в отчёте.
    limits = {
        **pod_limits(variant.kubectl, prefixes=variant.usage_prefixes()),
        **pod_limits(variant.kubectl, prefixes=tuple(client.pods)),
    }
    started = time.monotonic()
    samples: list[dict] = []
    usage_peaks: dict[str, dict[str, int]] = {}
    node_peaks: dict[str, dict[str, float]] = {}
    finished = False
    try:
        while time.monotonic() - started < config.load_seconds + 180:
            samples.append(lag_snapshot(variant))
            merge_usage(usage_peaks, top_usage(variant.kubectl))
            merge_node_usage(node_peaks, node_usage(variant.kubectl))
            if client.finished():
                finished = True
                break
            time.sleep(5)
    finally:
        result = client.result()
        client.delete()

    # Генераторы — тоже часть стенда: если они упёрлись в свой лимит CPU,
    # TPS ограничен клиентом, а не PostgreSQL, и вывод про узкое место базы
    # делать нельзя.
    generator_pods = set(client.pods)
    generator_peaks = {
        pod: usage for pod, usage in usage_peaks.items() if pod in generator_pods
    }
    # В namespace стоят все четыре варианта: без фильтра по префиксу в отчёт
    # попадут поды соседних кластеров и размоют картину узкого места.
    variant_usage = {
        pod: usage
        for pod, usage in usage_peaks.items()
        if pod.startswith(variant.usage_prefixes()) and pod not in generator_pods
    }
    bottlenecks = bottleneck(variant_usage, limits)
    client_limited = any(
        item["at_limit"] for item in bottleneck(generator_peaks, limits)
    )

    metrics = {
        **result.to_dict(),
        "path": path,
        "target_host": host,
        "target_port": port,
        "pooler_kind": variant.pooler_kind,
        "clients": config.load_clients,
        "jobs": config.load_jobs,
        "clients_total": config.load_clients * result.generators,
        "payload_bytes": config.load_payload_bytes,
        "primary_node": primary_node,
        "load_nodes": list(nodes),
        "lag_samples": len(samples),
        "replication_lag": merge_lag(samples),
        "pod_peak_usage": variant_usage,
        "generator_peak_usage": generator_peaks,
        "node_peak_usage": node_peaks,
        "sync_commit": config.load_sync_commit or "cluster-default",
        "pg_settings": sync_settings,
        "pod_limits": limits,
        "bottlenecks": bottlenecks[:8],
        "client_side_limited": client_limited,
    }
    invariants = {
        "finished": finished,
        "no_failed_transactions": result.failed in {0, None},
        "throughput_measured": result.tps is not None,
    }
    report.add_scenario(
        variant.name,
        scenario,
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def pooler_scenario(
    variant, pooler: ExternalPooler, report: RunReport, config: Config
) -> None:
    """Ставит внешний пулер и проверяет клиентский путь через него.

    Один psql через пулер проверяет сразу три требования issue #72:
    аутентификацию (пользователь и пароль варианта, а не отдельная учётка),
    TLS (клиенты ходят с sslmode=require) и маршрутизацию на primary. Запись
    проверяется отдельно: SELECT прошёл бы и при подключении к реплике,
    которую пулер считает доступной только для чтения.

    Меряется не производительность, а работоспособность пути: TPS даёт
    сценарий `load`, переподключение после смены primary — `failover`.
    """

    name = variant.name
    metrics: dict[str, Any] = {
        "pooler": pooler.name,
        "mode": pooler.mode,
        "variant": name,
        "builtin_pooler_host": variant.builtin_pooler_host(),
    }
    invariants: dict[str, bool] = {}

    started = time.monotonic()
    try:
        pooler.install()
        pooler.wait_ready()
        metrics["install_s"] = round(time.monotonic() - started, 1)
        invariants["ready"] = True
    except (KubectlError, TimeoutError) as exc:
        invariants["ready"] = False
        metrics["install_error"] = str(exc)[:500]
    metrics["describe"] = pooler.describe()
    metrics["pods"] = pooler.pods()
    invariants["pods_expected"] = len(pooler.pods()) >= config.pooler_replicas

    # Родной пулер должен уйти: иначе клиенты могли бы попасть на него через
    # его сервис и замер «через пулер» был бы не про эту реализацию.
    builtin_pods = variant.builtin_pooler_pods()
    metrics["builtin_pooler_pods"] = builtin_pods
    if variant.builtin_pooler_labels:
        # У StackGres пулер — sidecar, отдельных подов нет: проверять нечего,
        # и «отсутствие подов» там ничего не доказывает.
        invariants["builtin_absent"] = not builtin_pods

    try:
        metrics["server_version"] = service_probe(
            variant,
            host=pooler.host,
            port=pooler.port,
            sql="SHOW server_version",
        ).strip()
        invariants["auth_tls"] = bool(metrics["server_version"])
    except (KubectlError, TimeoutError) as exc:
        invariants["auth_tls"] = False
        metrics["auth_error"] = str(exc)[:300]

    try:
        service_probe(
            variant,
            host=pooler.host,
            port=pooler.port,
            sql="CREATE TABLE IF NOT EXISTS e2e_pooler "
            "(id serial primary key, v text)",
        )
        service_probe(
            variant,
            host=pooler.host,
            port=pooler.port,
            sql="INSERT INTO e2e_pooler(v) VALUES ('pooler')",
        )
        rows = service_probe(
            variant,
            host=pooler.host,
            port=pooler.port,
            sql="SELECT count(*) FROM e2e_pooler",
        ).strip()
        metrics["rows"] = int(rows)
        invariants["write"] = int(rows) >= 1
    except (KubectlError, TimeoutError, ValueError) as exc:
        invariants["write"] = False
        metrics["write_error"] = str(exc)[:300]

    report.add_scenario(
        name,
        "pooler",
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def backup(variant, report: RunReport, config: Config) -> None:
    """Бэкап в Object Storage и восстановление в новый кластер.

    Сценарий прогоняется по одному варианту: оператор получает патч на живой
    CR, снимает бэкап, пишет контрольную строку после точки восстановления и
    поднимает клон из хранилища. Проверяется, что маркер вернулся, а запись
    после точки восстановления — нет. Замеров RTO/RPO нет: это отдельная
    задача, а не проверка корректности.
    """

    try:
        metrics, invariants, error = BackupScenario(variant, config).run()
    except BackupError as exc:
        report.add_scenario(
            variant.name,
            "backup",
            "fail",
            metrics={"error": str(exc)[:500]},
            note="нет ConfigMap/Secret pg-backup-s3: сценарий не запускался",
        )
        return
    if error:
        metrics["error"] = error[:500]
    report.add_scenario(
        variant.name,
        "backup",
        "pass" if not error and all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def rpo(variant, report: RunReport, config: Config) -> None:
    name = variant.name
    variant.psql("CREATE SCHEMA IF NOT EXISTS e2e", database=variant.database)
    variant.psql(
        "CREATE TABLE IF NOT EXISTS e2e.writer ("
        "thread int not null, seq bigint not null, payload text, "
        "ts timestamptz default now(), primary key (thread, seq))",
        database=variant.database,
    )
    try:
        # Чистый старт: иначе writer с seq=0 упирается в уже записанные
        # строки и ни одна запись не подтверждается.
        variant.psql("TRUNCATE e2e.writer", database=variant.database)
    except KubectlError:
        pass
    try:
        variant.psql(f"GRANT ALL ON TABLE e2e.writer TO {variant.user}", database=variant.database)
    except KubectlError:
        pass
    try:
        variant.psql(f"GRANT USAGE, CREATE ON SCHEMA e2e TO {variant.user}", database=variant.database)
    except KubectlError:
        pass

    workload = ClientWorkload(
        variant.kubectl,
        variant.client_config(
            threads=config.threads,
            payload_bytes=config.payload_bytes,
            write_seconds=int(config.write_seconds),
        ),
    )
    workload.create()
    time.sleep(config.warmup_seconds)
    lag_before = lag_snapshot(variant)

    old = variant.primary_pod()
    started = time.monotonic()
    variant.kubectl.delete_pod(old, wait=False)
    # Ждём восстановление записи, а не смену имени primary: StatefulSet может
    # вернуть тот же под, и тогда ожидание имени съедает таймаут впустую.
    write_elapsed, write_error = wait_service_write(
        variant, timeout=config.failover_timeout, started=started
    )
    failover_ok = write_elapsed >= 0
    try:
        variant.wait_healthy(timeout=config.recovery_timeout)
        time.sleep(5)
    except TimeoutError:
        pass

    workload.stop()
    try:
        workload.wait_finished(timeout=config.recovery_timeout)
    except TimeoutError:
        pass
    summary = workload.summary()
    workload.delete()

    present: dict[int, int] = {}
    try:
        raw = variant.psql(
            "SELECT thread || ':' || max(seq) FROM e2e.writer GROUP BY thread",
            database=variant.database,
        )
        for line in raw.splitlines():
            if ":" in line:
                thread, seq = line.strip().split(":", 1)
                present[int(thread)] = int(seq)
    except (KubectlError, TimeoutError):
        pass

    from lab.rpo import compute_loss

    loss = compute_loss(summary.confirmed, present, summary.errors)
    elapsed = time.monotonic() - started
    confirmed_total = loss.confirmed_total
    # Критерий валидности RPO — не маркеры START/STOP, а подтверждённый
    # префикс: если клиент подтвердил хотя бы одну строку, потери считаются
    # по непрерывному префиксу seq и результат достоверен. Маркеры нужны
    # только для скорости записи; при чтении большого лога через туннель
    # они иногда теряются, и это ошибочно валило прогон.
    writer_ok = confirmed_total > 0
    markers_ok = summary.started_at is not None and summary.stopped_at is not None
    # Скорость считаем по времени жизни писателя, а не по всему сценарию:
    # в elapsed входит ожидание failover и восстановления.
    write_duration = None
    if markers_ok:
        write_duration = summary.stopped_at - summary.started_at
    elif summary.events:
        # На длинном логе kubectl logs иногда отдаёт его частями, и маркеры
        # START/STOP теряются, хотя подтверждённые события на месте. Скорость
        # тогда считаем по времени между первым и последним подтверждением —
        # иначе confirmed_per_s остаётся None при валидном результате.
        write_duration = summary.events[-1].epoch - summary.events[0].epoch
    report.add_scenario(
        name,
        "rpo",
        "pass" if (failover_ok and writer_ok) else "fail",
        metrics={
            "old_primary": old,
            "t_first_write_s": round(write_elapsed, 2) if write_elapsed >= 0 else None,
            "write_error": write_error[:300] if write_error else "",
            "duration_s": round(elapsed, 2),
            "write_duration_s": round(write_duration, 2) if write_duration else None,
            "writer_log": "ok" if writer_ok else "empty",
            "writer_markers": "ok" if markers_ok else "missing",
            "threads_configured": config.threads,
            "payload_bytes": config.payload_bytes,
            "confirmed_per_s": (
                round(confirmed_total / write_duration, 1)
                if write_duration and write_duration > 0
                else None
            ),
            "replication_lag_before": lag_before,
            **loss.to_dict(),
        },
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=[
            "install",
            "collect",
            "drain",
            "failover",
            "sync-failover",
            "sync-commit",
            "rpo",
            "load",
            "pooler",
            "backup",
            "all",
        ],
    )
    parser.add_argument("--variants", default="")
    parser.add_argument(
        "--pooler",
        choices=sorted(POOLERS),
        default="",
        help="внешний пулер вместо родного pgBouncer (poolers/README.md)",
    )
    parser.add_argument(
        "--pooler-replicas",
        type=int,
        default=0,
        help="реплик внешнего пулера (по умолчанию 3, как подов с данными)",
    )
    parser.add_argument("--no-install", action="store_true")
    parser.add_argument(
        "--load-clients",
        type=int,
        default=0,
        help="клиентов pgbench на генератор (по умолчанию из E2E_LOAD_CLIENTS)",
    )
    parser.add_argument(
        "--load-jobs",
        type=int,
        default=0,
        help="потоков pgbench на генератор (по умолчанию из E2E_LOAD_JOBS)",
    )
    parser.add_argument(
        "--load-seconds",
        type=int,
        default=0,
        help="длительность нагрузки, секунды (по умолчанию из E2E_LOAD_SECONDS)",
    )
    parser.add_argument(
        "--load-payload-bytes",
        type=int,
        default=0,
        help="размер строки нагрузки (по умолчанию из E2E_LOAD_PAYLOAD_BYTES)",
    )
    parser.add_argument(
        "--load-generators",
        type=int,
        default=-1,
        help="число подов-генераторов; 0 — по одному на узел без primary",
    )
    parser.add_argument(
        "--load-paths",
        default="",
        help="пути нагрузки через запятую: service,pooler",
    )
    parser.add_argument(
        "--sync-commit",
        choices=["", "on", "remote_apply", "remote_write", "local", "off"],
        default="",
        help="synchronous_commit клиентской сессии нагрузки (issue #65)",
    )
    parser.add_argument(
        "--cnpg-plugin",
        choices=["barman", "walg"],
        default="",
        help="плагин бэкапов CloudNativePG (по умолчанию barman или E2E_CNPG_PLUGIN)",
    )
    args = parser.parse_args()

    config = Config.from_env()
    if args.pooler_replicas:
        config = replace(config, pooler_replicas=args.pooler_replicas)
    if args.cnpg_plugin:
        config = replace(config, cnpg_plugin=args.cnpg_plugin)
    if args.load_clients:
        config = replace(config, load_clients=args.load_clients)
    if args.load_jobs:
        config = replace(config, load_jobs=args.load_jobs)
    if args.load_seconds:
        config = replace(config, load_seconds=float(args.load_seconds))
    if args.load_payload_bytes:
        config = replace(config, load_payload_bytes=args.load_payload_bytes)
    if args.load_generators >= 0:
        config = replace(config, load_generators=args.load_generators)
    if args.load_paths:
        paths = tuple(p.strip() for p in args.load_paths.split(",") if p.strip())
        unknown = sorted(set(paths) - {"service", "pooler"})
        if unknown:
            parser.error(f"неизвестные пути нагрузки: {', '.join(unknown)}")
        config = replace(config, load_paths=paths)
    if args.sync_commit:
        config = replace(config, load_sync_commit=args.sync_commit)
    selected = tuple(v.strip() for v in args.variants.split(",") if v.strip()) or None
    report = RunReport(
        run={
            "started_at": utc_now(),
            "namespace": config.namespace,
            "cluster_name": config.cluster_name,
            "variants": list(selected or config.variants),
        }
    )
    kubectl = kube(config)
    ensure_namespace(kubectl)
    variants = build_variants(config, selected)

    pooler: ExternalPooler | None = None
    pooler_name = args.pooler or config.pooler
    if pooler_name:
        if len(variants) != 1:
            parser.error(
                "--pooler ставится на один вариант за прогон: внешний пулер "
                "смотрит на сервис primary одного кластера"
            )
        owner = next(iter(variants.values()))
        pooler = build_pooler(pooler_name, owner)
        report.run["pooler"] = pooler.name
        report.run["pooler_port"] = pooler.port
        if args.command in {"install", "all"} and not args.no_install:
            # Установка варианта не должна ждать внешний пулер: wait_ready
            # смотрит на хост пулера, а того ещё нет. Поэтому пулер
            # подключается после своей установки, а до неё лишь запрещаем
            # варианту создавать родной (у CloudNativePG это отдельный CR).
            owner.builtin_pooler_enabled = False
        else:
            owner.external_pooler = pooler

    if args.command in {"install", "all"} and not args.no_install:
        for variant in variants.values():
            print(f"[{variant.name}] install")
            variant.install()
        if pooler is not None:
            # Родной пулер гасим после установки варианта: у Zalando, Percona
            # и StackGres переключатель живёт в CR кластера, а CR появляется
            # только на этом шаге. У CloudNativePG метод удаляет CR пулера.
            print(f"[{pooler.variant.name}] внешний пулер {pooler.name}: установка")
            pooler.variant.disable_builtin_pooler()
            pooler.variant.wait_builtin_pooler_gone()
            pooler.install()
            pooler.wait_ready()
            # Теперь wait_ready варианта может проверять и внешний пулер.
            pooler.variant.external_pooler = pooler

    if args.command in {"install", "all"}:
        for variant in variants.values():
            print(f"[{variant.name}] wait ready")
            variant.wait_ready()

    if args.command in {"collect", "all"}:
        for variant in variants.values():
            functional(variant, report)
            collect(variant, report)

    if args.command == "pooler":
        if pooler is None:
            parser.error("команда pooler требует --pooler <имя>")
        variant = next(iter(variants.values()))
        variant.disable_builtin_pooler()
        variant.wait_builtin_pooler_gone()
        pooler_scenario(variant, pooler, report, config)

    if args.command == "drain":
        drain(kubectl, variants, report, config)

    if args.command in {"failover", "all"}:
        for variant in variants.values():
            if not variant.auto_failover:
                continue
            failover(variant, report, config)

    if args.command in {"sync-failover", "all"}:
        for variant in variants.values():
            sync_failover(variant, report, config)

    if args.command == "sync-commit":
        for variant in variants.values():
            sync_commit(variant, report, config)

    if args.command == "rpo":
        for variant in variants.values():
            if variant.auto_failover:
                rpo(variant, report, config)

    if args.command == "load":
        if len(variants) > 1:
            print(
                "предупреждение: нагрузочный профиль лучше гонять по одному "
                "варианту (--variants), иначе варианты делят CPU узлов",
                file=sys.stderr,
            )
        for variant in variants.values():
            seen_hosts: set[tuple[str, int]] = set()
            for path in config.load_paths:
                host = (
                    variant.pooler_host()
                    if path == "pooler"
                    else variant.service_host
                )
                port = variant.pooler_port if path == "pooler" else 5432
                if host is None or (host, port) in seen_hosts:
                    continue
                seen_hosts.add((host, port))
                load(variant, report, config, path=path)

    if args.command == "backup":
        if len(variants) > 1:
            print(
                "предупреждение: сценарий backup лучше гонять по одному "
                "варианту (--variants): каждый прогон создаёт клон в хранилище",
                file=sys.stderr,
            )
        for variant in variants.values():
            backup(variant, report, config)

    report.run["finished_at"] = utc_now()
    report_dir = config.report_dir / (config.run_id or time.strftime("%Y%m%d-%H%M%S"))
    json_path, md_path = report.write(report_dir)
    print(f"report: {json_path} {md_path}")
    print(report.to_markdown())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
