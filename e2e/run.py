#!/usr/bin/env python3
"""E2E-прогон стенда: ванильный PostgreSQL и внешний пулер.

Запуск из каталога e2e:

    python3 run.py install                    # три экземпляра PostgreSQL
    python3 run.py install --pooler pgdog     # PostgreSQL и PgDog
    python3 run.py pooler --pooler pgdog      # только пулер и проверка пути
    python3 run.py transaction --pooler pgdog --pooler-mode transaction \
        --pooler-pool-size 1                  # transaction mode
    python3 run.py collect --pooler pgdog     # версии, запись, PDB
    python3 run.py load --pooler pgdog        # TPS и перцентили
    python3 run.py all --pooler pgdog         # install + collect

KUBECONFIG берётся из окружения, namespace — postgresql-lab.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

E2E_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(E2E_DIR))

from lab.cluster import Kubectl, KubectlError
from lab.config import Config
from lab.load import LoadClient, LoadConfig
from lab.poolers import POOLERS, ExternalPooler, build_pooler
from lab.report import RunReport, utc_now
from variants.vanilla import VanillaPostgres

CLASSES = {"vanilla": VanillaPostgres}

# Столько клиентов запускает проверка мультиплексирования transaction mode.
# Пул на все реплики должен быть меньше, чтобы в session mode клиенты
# упёрлись в нехватку серверных соединений, а в transaction — разделили их.
TRANSACTION_CLIENTS = 12
TRANSACTION_LOAD_SECONDS = 5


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

    secret = variant.kubectl.secret_value(
        variant.secret_name, variant.secret_key
    )
    command = [
        "env",
        "PGPASSWORD=" + secret,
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
            if sql != "SELECT 1" or value == "1":
                return time.monotonic() - started, ""
        time.sleep(0.5)
    return -1.0, last


def functional(variant, report: RunReport) -> None:
    name = variant.name
    description = variant.describe()
    report.add_description(name, description)
    print(f"[{name}] {json.dumps(description, ensure_ascii=False)[:400]}")

    ready = 0
    for pod in variant.data_pods():
        try:
            ready += int(variant.kubectl.pod_is_ready(pod))
        except KubectlError:
            pass
    invariants = {
        "server_version": bool(description.get("server_version"))
        and not str(description.get("server_version")).startswith("error"),
        "instances_ready": ready == len(variant.data_pods()),
        "zones": len(description.get("zones") or []) >= 3,
    }

    metrics: dict[str, Any] = {"ready_instances": ready}
    try:
        variant.psql(
            "CREATE TABLE IF NOT EXISTS e2e_check "
            "(id serial primary key, v text, ts timestamptz default now())",
            database=variant.database,
        )
        variant.psql(
            "INSERT INTO e2e_check(v) VALUES ('direct')",
            database=variant.database,
        )
        metrics["direct_select"] = variant.psql(
            "SELECT count(*) FROM e2e_check", database=variant.database
        ).strip()
        invariants["direct_write"] = int(metrics["direct_select"]) >= 1
    except (KubectlError, TimeoutError, ValueError) as exc:
        invariants["direct_write"] = False
        metrics["direct_error"] = str(exc)[:300]

    try:
        service_probe(
            variant,
            sql="CREATE TABLE IF NOT EXISTS e2e_service "
            "(id serial primary key, v text)",
        )
        service_probe(variant, sql="INSERT INTO e2e_service(v) VALUES ('service')")
        metrics["service_select"] = service_probe(
            variant, sql="SELECT count(*) FROM e2e_service"
        ).strip()
        invariants["service_write"] = int(metrics["service_select"]) >= 1
    except (KubectlError, TimeoutError, ValueError) as exc:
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
    try:
        pdbs = variant.pdb_info()
    except (KubectlError, TimeoutError) as exc:
        report.add_scenario(
            variant.name,
            "pdb",
            "fail",
            metrics={"error": str(exc)[:300]},
        )
        return
    report.add_scenario(
        variant.name,
        "pdb",
        "pass",
        metrics={"pdbs": pdbs},
    )


def pooler_scenario(
    variant, pooler: ExternalPooler, report: RunReport, config: Config
) -> None:
    """Ставит пулер и проверяет клиентский путь через него.

    Проверяются аутентификация пользователем lab, маршрутизация на выбранный
    экземпляр и запись. Отдельно убивается один под пулера: клиент должен
    переподключиться на другую реплику, не дожидаясь человека.
    """

    name = variant.name
    metrics: dict[str, Any] = {
        "pooler": pooler.name,
        "mode": pooler.mode,
        "variant": name,
        "upstream": variant.service_host,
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
    # Пулер, как и PostgreSQL, должен занимать разные зоны: две реплики в
    # одной зоне теряются вместе с ней.
    pooler_zones = {
        zone
        for zone in (metrics["describe"].get("zones") or {}).values()
        if zone
    }
    invariants["zones"] = len(pooler_zones) >= min(3, config.pooler_replicas)

    try:
        metrics["server_version"] = service_probe(
            variant,
            host=pooler.host,
            port=pooler.port,
            sql="SHOW server_version",
        ).strip()
        invariants["auth"] = bool(metrics["server_version"])
    except (KubectlError, TimeoutError) as exc:
        invariants["auth"] = False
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

    # Один под пулера удаляется без grace-периода: проверяется, что клиент
    # переподключается на другую реплику, а не ждёт человека.
    killed = (pooler.pods() or [""])[0]
    metrics["killed_pod"] = killed
    if killed:
        try:
            variant.kubectl.delete_pod(killed, wait=False)
            elapsed, error = wait_service_write(
                variant,
                host=pooler.host,
                port=pooler.port,
                timeout=config.ready_timeout,
                sql="INSERT INTO e2e_pooler(v) VALUES ('after-kill')",
            )
            metrics["t_write_after_kill_s"] = (
                round(elapsed, 2) if elapsed >= 0 else None
            )
            invariants["write_after_kill"] = elapsed >= 0
            if error:
                metrics["after_kill_error"] = error[:300]
            try:
                pooler.wait_ready()
                invariants["pooler_ready_after_kill"] = True
            except TimeoutError:
                invariants["pooler_ready_after_kill"] = False
        except (KubectlError, TimeoutError) as exc:
            invariants["write_after_kill"] = False
            metrics["after_kill_error"] = str(exc)[:300]

    report.add_scenario(
        name,
        "pooler",
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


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
    """Текущее потребление подов по `kubectl top`."""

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


def pod_limits(
    kubectl: Kubectl, *, prefixes: tuple[str, ...]
) -> dict[str, dict[str, int]]:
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
    """Поды, которые подошли к своему лимиту CPU или памяти."""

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


def pg_settings(variant) -> dict[str, str]:
    keys = ("max_connections", "shared_buffers", "work_mem", "wal_level")
    settings: dict[str, str] = {}
    for key in keys:
        try:
            settings[key] = variant.psql(f"SHOW {key}", database="postgres").strip()
        except (KubectlError, TimeoutError):
            settings[key] = "unavailable"
    return settings


def prepare_load_table(variant) -> None:
    """Создаёт схему и таблицу нагрузки через прямой путь к экземпляру."""

    variant.wait_ready()
    database = variant.database
    variant.psql("CREATE SCHEMA IF NOT EXISTS e2e", database=database)
    variant.psql(
        "CREATE TABLE IF NOT EXISTS e2e.load ("
        "id bigserial primary key, client int not null, payload text, "
        "ts timestamptz default now())",
        database=database,
    )
    variant.psql("TRUNCATE e2e.load", database=database)
    try:
        variant.psql(
            f"GRANT ALL ON TABLE e2e.load TO {variant.user}", database=database
        )
        variant.psql(
            f"GRANT USAGE, CREATE ON SCHEMA e2e TO {variant.user}", database=database
        )
        variant.psql(
            f"GRANT ALL ON SEQUENCE e2e.load_id_seq TO {variant.user}",
            database=database,
        )
    except KubectlError:
        pass


def load_placement(
    variant, config: Config
) -> tuple[str | None, tuple[str, ...], int]:
    """Узлы для генераторов и их число: без узла целевого экземпляра."""

    try:
        target_node = variant.kubectl.pod_node(variant.target_pod())
    except (KubectlError, TimeoutError):
        target_node = None
    load_nodes = [
        node.name for node in variant.kubectl.nodes() if node.name != target_node
    ]
    if load_nodes:
        generators = min(config.load_generators or len(load_nodes), len(load_nodes))
        return target_node, tuple(load_nodes[:generators]), generators
    return target_node, (), config.load_generators or 1


def load(
    variant, report: RunReport, config: Config, path: str = "service"
) -> None:
    """Нагрузочный профиль pgbench: TPS, перцентили и пики ресурсов.

    Путь `service` идёт напрямую в сервис pg-N, путь `pooler` — через
    внешний пулер. Хост и порт берутся из варианта: у PgDog порт 6432, а не
    5432, поэтому порт нельзя зашивать в генератор.
    """

    prepare_load_table(variant)
    target_node, nodes, generators = load_placement(variant, config)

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

    settings = pg_settings(variant)
    client = LoadClient(
        variant.kubectl,
        LoadConfig(
            namespace=config.namespace,
            name=pod_name,
            clients=config.load_clients,
            jobs=config.load_jobs,
            seconds=int(config.load_seconds),
            payload_bytes=config.load_payload_bytes,
            generators=generators,
            nodes=nodes,
            service_host=host,
            service_port=port,
            user=variant.user,
            database=variant.database,
            secret=variant.credential(),
            sslmode=variant.sslmode,
            protocol=config.load_protocol,
        ),
    )
    client.create()
    limits = {
        **pod_limits(variant.kubectl, prefixes=variant.usage_prefixes()),
        **pod_limits(variant.kubectl, prefixes=tuple(client.pods)),
    }
    started = time.monotonic()
    usage_peaks: dict[str, dict[str, int]] = {}
    node_peaks: dict[str, dict[str, float]] = {}
    finished = False
    try:
        while time.monotonic() - started < config.load_seconds + 180:
            merge_usage(usage_peaks, top_usage(variant.kubectl))
            merge_node_usage(node_peaks, node_usage(variant.kubectl))
            if client.finished():
                finished = True
                break
            time.sleep(5)
    finally:
        result = client.result()
        client.delete()

    generator_pods = set(client.pods)
    generator_peaks = {
        pod: usage for pod, usage in usage_peaks.items() if pod in generator_pods
    }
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
        "pooler_mode": (
            variant.external_pooler.mode
            if path == "pooler" and variant.external_pooler is not None
            else "direct"
        ),
        "load_protocol": config.load_protocol,
        "clients": config.load_clients,
        "jobs": config.load_jobs,
        "clients_total": config.load_clients * result.generators,
        "payload_bytes": config.load_payload_bytes,
        "target_node": target_node,
        "load_nodes": list(nodes),
        "pod_peak_usage": variant_usage,
        "generator_peak_usage": generator_peaks,
        "node_peak_usage": node_peaks,
        "pg_settings": settings,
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


def transaction_checks(
    variant, pooler: ExternalPooler, report: RunReport, config: Config
) -> None:
    """Проверяет transaction mode: атомарность и мультиплексирование.

    Атомарность проверяется через BEGIN/ROLLBACK и BEGIN/COMMIT. Затем
    запускается pgbench с числом клиентов больше суммарного размера пула:
    в transaction mode клиенты делят серверные соединения между
    транзакциями, а в session mode упёрлись бы в checkout timeout.
    """

    metrics: dict[str, Any] = {
        "pooler": pooler.name,
        "mode": pooler.mode,
        "pool_size": config.pooler_pool_size,
        "replicas": config.pooler_replicas,
        "transaction_clients": TRANSACTION_CLIENTS,
    }
    invariants: dict[str, bool] = {}

    def query(sql: str) -> str:
        return service_probe(
            variant, host=pooler.host, port=pooler.port, sql=sql
        ).strip()

    try:
        query("DROP TABLE IF EXISTS e2e_tx")
        query("CREATE TABLE e2e_tx (id serial primary key, v text)")
        query("BEGIN; INSERT INTO e2e_tx(v) VALUES ('rollback'); ROLLBACK;")
        rolled_back = int(query("SELECT count(*) FROM e2e_tx WHERE v = 'rollback'"))
        metrics["rollback_rows"] = rolled_back
        invariants["rollback_discarded"] = rolled_back == 0
        query("BEGIN; INSERT INTO e2e_tx(v) VALUES ('commit'); COMMIT;")
        committed = int(query("SELECT count(*) FROM e2e_tx WHERE v = 'commit'"))
        metrics["commit_rows"] = committed
        invariants["commit_persisted"] = committed == 1
    except (KubectlError, TimeoutError, ValueError) as exc:
        invariants["rollback_discarded"] = False
        invariants["commit_persisted"] = False
        metrics["transaction_error"] = str(exc)[:300]

    try:
        prepare_load_table(variant)
    except (KubectlError, TimeoutError) as exc:
        metrics["multiplex_error"] = str(exc)[:300]
        invariants["multiplex_finished"] = False
        invariants["multiplex_transactions"] = False
        invariants["multiplex_no_failed"] = False
    else:
        _, load_nodes, _ = load_placement(variant, config)
        # Один генератор на узле без целевого экземпляра: клиенты не делят
        # CPU с PostgreSQL, а весь пул доступен им одним.
        nodes = tuple(load_nodes[:1]) if load_nodes else ()
        metrics["load_node"] = nodes[0] if nodes else None
        client = LoadClient(
            variant.kubectl,
            LoadConfig(
                namespace=config.namespace,
                name="e2e-tx-load",
                clients=TRANSACTION_CLIENTS,
                jobs=min(config.load_jobs, TRANSACTION_CLIENTS),
                seconds=TRANSACTION_LOAD_SECONDS,
                payload_bytes=64,
                generators=1,
                nodes=nodes,
                service_host=pooler.host,
                service_port=pooler.port,
                user=variant.user,
                database=variant.database,
                secret=variant.credential(),
                sslmode=variant.sslmode,
                protocol="simple",
            ),
        )
        try:
            client.create()
            client.wait_finished(timeout=90)
            result = client.result()
            result_data = result.to_dict()
            metrics["multiplex_tps"] = result_data.get("tps")
            metrics["multiplex_transactions"] = result_data.get("transactions")
            metrics["multiplex_failed"] = result_data.get("failed")
            metrics["multiplex_rc"] = result_data.get("rc")
            metrics["multiplex_p99_ms"] = result_data.get("p99_ms")
            invariants["multiplex_finished"] = result.rc == 0
            invariants["multiplex_transactions"] = bool(result.transactions)
            invariants["multiplex_no_failed"] = (
                result.failed in {0, None} and result.transactions is not None
            )
        except (KubectlError, TimeoutError) as exc:
            metrics["multiplex_error"] = str(exc)[:300]
            logs = client.logs()
            if logs:
                metrics["multiplex_log_tail"] = logs[-500:]
            invariants["multiplex_finished"] = False
            invariants["multiplex_transactions"] = False
            invariants["multiplex_no_failed"] = False
        finally:
            client.delete()

    report.add_scenario(
        variant.name,
        "transaction",
        "pass" if invariants and all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=["install", "collect", "pooler", "transaction", "load", "all"],
    )
    parser.add_argument("--variants", default="")
    parser.add_argument(
        "--pooler",
        choices=sorted(POOLERS),
        default="",
        help="внешний пулер (poolers/README.md)",
    )
    parser.add_argument(
        "--pooler-replicas",
        type=int,
        default=0,
        help="реплик внешнего пулера (по умолчанию 3)",
    )
    parser.add_argument(
        "--pooler-mode",
        choices=["session", "transaction"],
        default="",
        help="режим пулинга (по умолчанию session)",
    )
    parser.add_argument(
        "--pooler-pool-size",
        type=int,
        default=0,
        help="серверных соединений на реплику пулера (по умолчанию 90)",
    )
    parser.add_argument(
        "--target",
        default="",
        help="экземпляр, к которому подключён пулер (по умолчанию pg-0)",
    )
    parser.add_argument("--no-install", action="store_true")
    parser.add_argument("--load-clients", type=int, default=0)
    parser.add_argument("--load-jobs", type=int, default=0)
    parser.add_argument("--load-seconds", type=int, default=0)
    parser.add_argument("--load-payload-bytes", type=int, default=0)
    parser.add_argument(
        "--load-generators",
        type=int,
        default=-1,
        help="число подов-генераторов; 0 — по одному на узел без target",
    )
    parser.add_argument(
        "--load-paths",
        default="",
        help="пути нагрузки через запятую: service,pooler",
    )
    parser.add_argument(
        "--load-protocol",
        choices=["simple", "extended", "prepared"],
        default="",
        help="протокол pgbench (по умолчанию prepared)",
    )
    args = parser.parse_args()

    config = Config.from_env()
    if args.pooler_replicas:
        config = replace(config, pooler_replicas=args.pooler_replicas)
    if args.pooler_mode:
        config = replace(config, pooler_mode=args.pooler_mode)
    if args.pooler_pool_size:
        config = replace(config, pooler_pool_size=args.pooler_pool_size)
    if args.target:
        config = replace(config, target=args.target)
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
    if args.load_protocol:
        config = replace(config, load_protocol=args.load_protocol)
    selected = tuple(v.strip() for v in args.variants.split(",") if v.strip()) or None
    report = RunReport(
        run={
            "started_at": utc_now(),
            "namespace": config.namespace,
            "cluster_name": config.cluster_name,
            "variants": list(selected or config.variants),
            "target": config.target,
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
                "--pooler ставится на один вариант за прогон: пулер смотрит "
                "на сервис одного экземпляра"
            )
        owner = next(iter(variants.values()))
        pooler = build_pooler(pooler_name, owner)
        report.run["pooler"] = pooler.name
        report.run["pooler_port"] = pooler.port
        report.run["pooler_mode"] = pooler.mode
        report.run["pooler_pool_size"] = config.pooler_pool_size
        owner.external_pooler = pooler

    if args.command == "transaction":
        if pooler is None:
            parser.error("команда transaction требует --pooler <имя>")
        if config.pooler_mode != "transaction":
            parser.error("команда transaction требует --pooler-mode transaction")
        if config.pooler_pool_size * config.pooler_replicas >= TRANSACTION_CLIENTS:
            parser.error(
                "для проверки мультиплексирования пул должен быть меньше "
                f"{TRANSACTION_CLIENTS} серверных соединений: "
                "--pooler-pool-size * --pooler-replicas < "
                f"{TRANSACTION_CLIENTS}"
            )

    if args.command in {"install", "all"} and not args.no_install:
        for variant in variants.values():
            print(f"[{variant.name}] install")
            variant.install()
        if pooler is not None:
            print(f"[{pooler.variant.name}] внешний пулер {pooler.name}: установка")
            pooler.install()
            pooler.wait_ready()

    if args.command == "pooler":
        if pooler is None:
            parser.error("команда pooler требует --pooler <имя>")
        variant = next(iter(variants.values()))
        pooler_scenario(variant, pooler, report, config)

    if args.command == "transaction":
        assert pooler is not None
        variant = next(iter(variants.values()))
        pooler_scenario(variant, pooler, report, config)
        transaction_checks(variant, pooler, report, config)

    if args.command in {"collect", "all"}:
        for variant in variants.values():
            functional(variant, report)
            collect(variant, report)

    if args.command in {"install", "all"}:
        for variant in variants.values():
            variant.wait_ready()

    if args.command == "load":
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

    report.run["finished_at"] = utc_now()
    report_dir = config.report_dir / (config.run_id or time.strftime("%Y%m%d-%H%M%S"))
    json_path, md_path = report.write(report_dir)
    print(f"report: {json_path} {md_path}")
    print(report.to_markdown())
    failed = any(
        result.status == "fail"
        for variant_report in report.variants.values()
        for result in variant_report.scenarios.values()
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
