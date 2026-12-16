"""Нагрузочный профиль pgbench через сервис экземпляра или пулер.

Профиль отвечает на вопрос «что стенд держит на нагрузке», а не «переживает
ли он отказ»: репликации и failover в этом стенде нет. pgbench держит
постоянные соединения, использует выбранный протокол (`simple`, `extended`
или `prepared`) и пишет один INSERT на транзакцию, поэтому TPS и перцентили
отражают настоящий клиентский путь, а не стоимость нового подключения.

Один под-генератор упирается в собственный CPU раньше, чем в PostgreSQL,
поэтому нагрузка раздаётся несколькими подами — по одному на каждый узел,
где нет целевого экземпляра. Каждый под пишет свой лог и считает свои
перцентили, а итоговые TPS и число транзакций складываются. Перцентиль
флота — худший из генераторов: склеить выборки после завершения пода уже
нельзя, а среднее по перцентилям занижает хвост.

pgbench пишет по строке на транзакцию в лог: `<client> <trx> <latency_us>
<script> <epoch> <us>`. Перцентили считаются по третьей колонке уже в поде
(`sort -n`), поэтому наружу не тащится файл: под завершается и
`kubectl exec` в него уже не работает.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from lab.cluster import Kubectl, KubectlError

LOAD_SCRIPT = r"""#!/bin/bash
set -u
log_prefix=/tmp/pgbench
# Без очистки pgbench дописывает в старые файлы, и перцентили смешиваются
# с прошлым прогоном.
rm -f "$log_prefix".*
echo "START $(date +%s.%N)"
pgbench -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$PGDATABASE" \
  -n -c "$CLIENTS" -j "$JOBS" -T "$DURATION" -M "$PROTOCOL" \
  --progress=30 \
  -l --log-prefix="$log_prefix" \
  -f /scripts/load.sql
rc=$?
echo "STOP $(date +%s.%N) RC $rc"

awk '{print $3}' "$log_prefix".* 2>/dev/null | sort -n -S 256M > /tmp/latency.txt
total=$(wc -l < /tmp/latency.txt)
if [ "$total" -gt 0 ]; then
  p50=$(sed -n "$(( (total * 50 + 99) / 100 ))p" /tmp/latency.txt)
  p95=$(sed -n "$(( (total * 95 + 99) / 100 ))p" /tmp/latency.txt)
  p99=$(sed -n "$(( (total * 99 + 99) / 100 ))p" /tmp/latency.txt)
  p999=$(sed -n "$(( (total * 999 + 999) / 1000 ))p" /tmp/latency.txt)
  max=$(tail -1 /tmp/latency.txt)
  echo "LATENCY count=$total p50_us=$p50 p95_us=$p95 p99_us=$p99 p999_us=$p999 max_us=$max"
fi
exit "$rc"
"""


@dataclass(frozen=True)
class LoadConfig:
    namespace: str = "postgresql-lab"
    name: str = "e2e-load"
    image: str = "postgres:18.7-bookworm"
    # clients/jobs — на один генератор, а не на весь флот.
    clients: int = 48
    jobs: int = 12
    seconds: int = 600
    payload_bytes: int = 4096
    generators: int = 1
    nodes: tuple[str, ...] = ()
    node_name: str | None = None
    service_host: str = ""
    service_port: int = 5432
    user: str = "lab"
    database: str = "lab"
    secret: str = ""
    # Ванильный PostgreSQL в стенде без TLS.
    sslmode: str = "disable"
    # Протокол pgbench: simple, extended или prepared. В transaction mode
    # PgCat не поддерживает prepared statements, поэтому для него нужен simple.
    protocol: str = "prepared"
    # Режим synchronous_commit для клиентской сессии (issue #65). Пустая
    # строка — дефолт кластера; on/remote_apply/remote_write/local — явный
    # выбор для сравнения стоимости режимов.
    sync_commit: str = ""


@dataclass(frozen=True)
class LoadResult:
    rc: int
    started_at: float | None
    stopped_at: float | None
    tps: float | None
    latency_avg_ms: float | None
    latency_stddev_ms: float | None
    transactions: int | None
    failed: int | None
    latency_count: int | None
    p50_us: int | None
    p95_us: int | None
    p99_us: int | None
    max_us: int | None
    progress: tuple[dict[str, float], ...]
    p999_us: int | None = None
    generators: int = 1
    per_generator: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rc": self.rc,
            "tps": _round(self.tps, 2),
            "latency_avg_ms": _round(self.latency_avg_ms, 3),
            "latency_stddev_ms": _round(self.latency_stddev_ms, 3),
            "transactions": self.transactions,
            "failed": self.failed,
            "p50_ms": _round(_us_to_ms(self.p50_us), 3),
            "p95_ms": _round(_us_to_ms(self.p95_us), 3),
            "p99_ms": _round(_us_to_ms(self.p99_us), 3),
            "p999_ms": _round(_us_to_ms(self.p999_us), 3),
            "max_ms": _round(_us_to_ms(self.max_us), 3),
            "latency_samples": self.latency_count,
            "duration_s": _round(
                None
                if self.started_at is None or self.stopped_at is None
                else self.stopped_at - self.started_at,
                2,
            ),
            "generators": self.generators,
            "progress": list(self.progress),
            "per_generator": list(self.per_generator),
        }


def _round(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits)


def _us_to_ms(value: int | None) -> float | None:
    return None if value is None else value / 1000.0


def pod_names(config: LoadConfig) -> list[str]:
    """Имена подов-генераторов. При одном генераторе под называется `e2e-load`."""

    count = max(config.generators, len(config.nodes), 1)
    if count == 1:
        return [config.name]
    return [f"{config.name}-{index}" for index in range(count)]


def _node_for(config: LoadConfig, index: int) -> str | None:
    if index < len(config.nodes):
        return config.nodes[index]
    return config.node_name


def _pg_options(config: LoadConfig) -> str:
    options = "-c statement_timeout=30000 -c lock_timeout=5000"
    if config.sync_commit:
        options += f" -c synchronous_commit={config.sync_commit}"
    return options


def build_load_manifests(config: LoadConfig) -> list[dict[str, Any]]:
    load_sql = (
        "INSERT INTO e2e.load(client, payload) "
        f"VALUES (:client_id, repeat('x', {config.payload_bytes}));\n"
    )
    env = [
        {"name": "PGHOST", "value": config.service_host},
        {"name": "PGPORT", "value": str(config.service_port)},
        {"name": "PGUSER", "value": config.user},
        {"name": "PGPASSWORD", "value": config.secret},
        {"name": "PGDATABASE", "value": config.database},
        {"name": "PGSSLMODE", "value": config.sslmode},
        {"name": "PGCONNECT_TIMEOUT", "value": "3"},
        {"name": "PGOPTIONS", "value": _pg_options(config)},
        {"name": "CLIENTS", "value": str(config.clients)},
        {"name": "JOBS", "value": str(config.jobs)},
        {"name": "DURATION", "value": str(config.seconds)},
        {"name": "PROTOCOL", "value": config.protocol},
    ]
    manifests: list[dict[str, Any]] = [
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": config.name, "namespace": config.namespace},
            "data": {"load.sql": load_sql, "run.sh": LOAD_SCRIPT},
        }
    ]
    for index, name in enumerate(pod_names(config)):
        pod_spec: dict[str, Any] = {
            "restartPolicy": "Never",
            "terminationGracePeriodSeconds": 0,
            "containers": [
                {
                    "name": "client",
                    "image": config.image,
                    "imagePullPolicy": "IfNotPresent",
                    "command": ["/bin/bash", "/scripts/run.sh"],
                    "env": env,
                    "resources": {
                        # Генератор не должен делить CPU с PostgreSQL: на
                        # узле 4 vCPU лимит 2 оставляет половину узла, а на
                        # узле с целевым экземпляром генератор не запускается.
                        "requests": {"cpu": "1", "memory": "512Mi"},
                        "limits": {"cpu": "2", "memory": "2Gi"},
                    },
                    "volumeMounts": [{"name": "scripts", "mountPath": "/scripts"}],
                }
            ],
            "volumes": [
                {
                    "name": "scripts",
                    "configMap": {"name": config.name, "defaultMode": 0o755},
                }
            ],
        }
        node = _node_for(config, index)
        if node:
            pod_spec["nodeName"] = node
        manifests.append(
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {
                    "name": name,
                    "namespace": config.namespace,
                    "labels": {"app.kubernetes.io/name": "e2e-load"},
                },
                "spec": pod_spec,
            }
        )
    return manifests


def build_load_manifest(config: LoadConfig) -> list[dict[str, Any]]:
    """Совместимое имя: манифест — это ConfigMap и поды, поэтому список."""

    return build_load_manifests(config)


TOTAL_RE = re.compile(r"number of transactions actually processed:\s+(\d+)")
FAILED_RE = re.compile(r"number of failed transactions:\s+(\d+)")
TPS_RE = re.compile(r"^tps = ([0-9.]+)", re.MULTILINE)
LAT_AVG_RE = re.compile(r"^latency average = ([0-9.]+) ms", re.MULTILINE)
LAT_STD_RE = re.compile(r"^latency stddev = ([0-9.]+) ms", re.MULTILINE)
LATENCY_RE = re.compile(
    r"^LATENCY count=(\d+) p50_us=(\d+) p95_us=(\d+) p99_us=(\d+) "
    r"p999_us=(\d+) max_us=(\d+)",
    re.MULTILINE,
)
PROGRESS_RE = re.compile(
    r"^progress: ([0-9.]+) s, ([0-9.]+) tps, lat ([0-9.]+) ms stddev ([0-9.]+)",
    re.MULTILINE,
)
MARKER_RE = re.compile(r"^(START|STOP) ([0-9.]+)(?: RC (\d+))?$", re.MULTILINE)


def parse_load_log(text: str) -> LoadResult:
    markers = {name: float(value) for name, value, _ in MARKER_RE.findall(text)}
    rc_match = re.search(r"^STOP [0-9.]+ RC (\d+)$", text, re.MULTILINE)
    total = TOTAL_RE.search(text)
    failed = FAILED_RE.search(text)
    tps = TPS_RE.search(text)
    avg = LAT_AVG_RE.search(text)
    std = LAT_STD_RE.search(text)
    lat = LATENCY_RE.search(text)
    return LoadResult(
        rc=int(rc_match.group(1)) if rc_match else 0,
        started_at=markers.get("START"),
        stopped_at=markers.get("STOP"),
        tps=float(tps.group(1)) if tps else None,
        latency_avg_ms=float(avg.group(1)) if avg else None,
        latency_stddev_ms=float(std.group(1)) if std else None,
        transactions=int(total.group(1)) if total else None,
        failed=int(failed.group(1)) if failed else None,
        latency_count=int(lat.group(1)) if lat else None,
        p50_us=int(lat.group(2)) if lat else None,
        p95_us=int(lat.group(3)) if lat else None,
        p99_us=int(lat.group(4)) if lat else None,
        p999_us=int(lat.group(5)) if lat else None,
        max_us=int(lat.group(6)) if lat else None,
        progress=tuple(
            {
                "seconds": float(seconds),
                "tps": float(tps_value),
                "latency_ms": float(latency),
                "stddev_ms": float(stddev),
            }
            for seconds, tps_value, latency, stddev in PROGRESS_RE.findall(text)
        ),
    )


def _sum_all(values: Sequence[float | int | None]) -> float | None:
    """Сумма только когда известны все слагаемые.

    Частичная сумма выдала бы неполный TPS за полный и завысила бы
    результат отказавшего генератора.
    """

    if not values or any(value is None for value in values):
        return None
    return sum(value for value in values if value is not None)


def _max_all(values: Sequence[int | None]) -> int | None:
    if not values or any(value is None for value in values):
        return None
    return max(value for value in values if value is not None)


def _weighted_average(
    values: Sequence[float | None], weights: Sequence[int | None]
) -> float | None:
    pairs = [
        (value, weight)
        for value, weight in zip(values, weights)
        if value is not None and weight is not None and weight > 0
    ]
    if not pairs:
        return None
    total = sum(weight for _, weight in pairs)
    return sum(value * weight for value, weight in pairs) / total


def aggregate_results(results: Sequence[LoadResult]) -> LoadResult:
    """Складывает TPS и транзакции, перцентиль берёт худший по флоту."""

    if not results:
        raise ValueError("нет результатов нагрузки")
    if len(results) == 1:
        single = results[0]
        return LoadResult(
            **{
                **single.__dict__,
                "generators": 1,
                "per_generator": (single.to_dict(),),
            }
        )

    starts = [r.started_at for r in results if r.started_at is not None]
    stops = [r.stopped_at for r in results if r.stopped_at is not None]
    transactions = [r.transactions for r in results]
    return LoadResult(
        rc=max(r.rc for r in results),
        started_at=min(starts) if starts else None,
        stopped_at=max(stops) if stops else None,
        tps=_sum_all([r.tps for r in results]),
        latency_avg_ms=_weighted_average(
            [r.latency_avg_ms for r in results], transactions
        ),
        latency_stddev_ms=_weighted_average(
            [r.latency_stddev_ms for r in results], transactions
        ),
        transactions=_sum_all(transactions),
        failed=_sum_all([r.failed for r in results]),
        latency_count=_sum_all([r.latency_count for r in results]),
        p50_us=_max_all([r.p50_us for r in results]),
        p95_us=_max_all([r.p95_us for r in results]),
        p99_us=_max_all([r.p99_us for r in results]),
        p999_us=_max_all([r.p999_us for r in results]),
        max_us=_max_all([r.max_us for r in results]),
        progress=(),
        generators=len(results),
        per_generator=tuple(r.to_dict() for r in results),
    )


class LoadClient:
    """Флот генераторов: один под в простом режиме, несколько по узлам."""

    def __init__(self, kubectl: Kubectl, config: LoadConfig):
        self.kubectl = kubectl
        self.config = config

    @property
    def pods(self) -> list[str]:
        return pod_names(self.config)

    def _phase(self, name: str) -> str:
        try:
            pod = self.kubectl.pod(name)
        except KubectlError:
            return "Gone"
        return (pod.raw.get("status") or {}).get("phase") or ""

    def create(self, *, timeout: float = 180) -> None:
        self.delete()
        self.kubectl.apply(build_load_manifests(self.config))
        for name in self.pods:
            # Генератор без readiness probe может завершиться с ошибкой
            # подключения раньше, чем станет Ready. Это валидный результат
            # провала пулера, а не повод ронять весь прогон: ждём либо
            # готовности, либо терминальной фазы и отдаём лог сценарию.
            self._wait_started(name, timeout=timeout)

    def _wait_started(self, name: str, *, timeout: float) -> None:
        def started() -> bool:
            try:
                pod = self.kubectl.pod(name)
            except KubectlError:
                return True
            phase = (pod.raw.get("status") or {}).get("phase") or ""
            return phase in {"Succeeded", "Failed"} or self.kubectl.pod_is_ready(pod)

        self.kubectl.wait_for(
            started, timeout=timeout, description=f"генератор {name} стартовал"
        )

    def finished(self) -> bool:
        return all(self._phase(name) in {"Succeeded", "Failed", "Gone"} for name in self.pods)

    def wait_finished(self, *, timeout: float = 120) -> None:
        self.kubectl.wait_for(
            self.finished, timeout=timeout, description="нагрузка завершилась"
        )

    def logs(self, pod: str | None = None) -> str:
        try:
            return self.kubectl.logs(pod or self.pods[0])
        except KubectlError:
            return ""

    def results(self) -> list[LoadResult]:
        return [parse_load_log(self.logs(name)) for name in self.pods]

    def result(self) -> LoadResult:
        return aggregate_results(self.results())

    def delete(self) -> None:
        try:
            self.kubectl.delete_manifest(build_load_manifests(self.config))
        except KubectlError:
            pass
