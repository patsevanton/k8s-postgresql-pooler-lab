"""Нагрузочный под: пишет подтверждённые строки через сервис primary.

Пишем из пода, а не с ноутбука, по двум причинам. Во-первых, клиент видит
настоящий путь приложения: DNS сервиса и его endpoints, которые переключаются
при failover. Во-вторых, исходный IP клиента попадает в pod CIDR, который
разрешён в pg_hba всех вариантов; `kubectl port-forward` пришёл бы с
127.0.0.1 и мог не пройти по правилам pg_hba.

Каждая нить держит одно постоянное соединение `psql` и отправляет в него по
одному INSERT за раз. Это на порядки быстрее подключения на каждый INSERT:
пропадает стоимость TLS, аутентификации и установки сессии, а окно
асинхронной репликации становится измеримым. `seq` растёт только после
успешного коммита, поэтому подтверждённые префиксы непрерывны.

`INSERT ... ON CONFLICT DO NOTHING` нужен для повторов: если соединение
оборвалось после коммита, но до ответа, повтор той же строки не падает с
duplicate key, а возвращает `count(*) = 0`. Такой ответ тоже считается
подтверждением — строка уже лежит в таблице.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from lab.cluster import Kubectl, KubectlError
from lab.rpo import ConfirmedEvent, WriteError, parse_confirmed_events, parse_writer_log

WRITER_SCRIPT = r"""#!/bin/bash
set -u
thread=$1
seq=0
base=$((thread * 1000000000))
err_log=/tmp/writer.$thread.err
read_timeout=${READ_TIMEOUT:-15}

start_psql() {
  coproc PSQL {
    stdbuf -oL -eL psql -X -q -A -t -v ON_ERROR_STOP=1 2>>"$err_log"
  }
}

# Последняя строка stderr psql: по ней classify_error отличает read_only,
# timeout и connection. Без неё в отчёт попадает только «connection lost».
err_text() {
  tail -n 1 "$err_log" 2>/dev/null | tr '\n' ' ' | cut -c1-200
}

stop_psql() {
  local pid="${PSQL_PID:-}"
  if [ -n "$pid" ]; then
    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  fi
  # bash не закрывает fd копроцесса сам: без этого реконнекты текут.
  if [ -n "${PSQL[0]:-}" ]; then eval "exec ${PSQL[0]}<&-" 2>/dev/null || true; fi
  if [ -n "${PSQL[1]:-}" ]; then eval "exec ${PSQL[1]}>&-" 2>/dev/null || true; fi
}

send_insert() {
  printf "with ins as (insert into e2e.writer(thread, seq, payload) values (%d, %d, repeat('x', %d)) on conflict (thread, seq) do nothing returning 1) select extract(epoch from clock_timestamp()), count(*) from ins;\n" \
    "$thread" "$1" "$PAYLOAD_BYTES"
}

start_psql
while [ ! -e /tmp/stop ]; do
  n=$((base + seq))
  if ! send_insert "$n" >&"${PSQL[1]}"; then
    echo "ERROR $thread $n $(date +%s.%N) cannot write to psql"
    stop_psql
    sleep 0.2
    start_psql
    continue
  fi
  if IFS= read -r -t "$read_timeout" line <&"${PSQL[0]}"; then
    echo "CONFIRMED $thread $n ${line%%|*}"
    seq=$((seq + 1))
  else
    rc=$?
    if [ "$rc" -eq 142 ]; then reason="read timeout"; else reason="connection closed"; fi
    detail=$(err_text)
    if [ -n "$detail" ]; then detail=" $detail"; fi
    echo "ERROR $thread $n $(date +%s.%N) $reason:$detail"
    stop_psql
    sleep 0.2
    start_psql
  fi
done
printf '\\q\n' >&"${PSQL[1]}" || true
stop_psql
"""

RUN_SCRIPT = r"""#!/bin/sh
set -u
echo "START $(date +%s.%N)"
i=0
while [ "$i" -lt "$THREADS" ]; do
  /scripts/writer.sh "$i" &
  i=$((i + 1))
done
echo "READY $(date +%s.%N)"
deadline=$(( $(date +%s) + ${WRITE_SECONDS:-180} ))
while [ ! -e /tmp/stop ] && [ "$(date +%s)" -lt "$deadline" ]; do
  sleep 1
done
touch /tmp/stop
wait
echo "STOP $(date +%s.%N)"
"""


@dataclass(frozen=True)
class WorkloadConfig:
    namespace: str = "postgresql-lab"
    name: str = "e2e-client"
    image: str = "postgres:18.7-bookworm"
    threads: int = 4
    payload_bytes: int = 1024
    write_seconds: int = 180
    node_name: str | None = None
    service_host: str = ""
    service_port: int = 5432
    user: str = "lab"
    database: str = "lab"
    password: str = ""


def build_client_manifest(config: WorkloadConfig) -> list[dict[str, Any]]:
    """ConfigMap со скриптами и под-клиент. JSON — это валидный YAML для kubectl."""

    env = [
        {"name": "PGHOST", "value": config.service_host},
        {"name": "PGPORT", "value": str(config.service_port)},
        {"name": "PGUSER", "value": config.user},
        {"name": "PGPASSWORD", "value": config.password},
        {"name": "PGDATABASE", "value": config.database},
        {"name": "PGSSLMODE", "value": "require"},
        {"name": "PGCONNECT_TIMEOUT", "value": "3"},
        {"name": "PGOPTIONS", "value": "-c statement_timeout=5000 -c lock_timeout=5000"},
        {"name": "THREADS", "value": str(config.threads)},
        {"name": "PAYLOAD_BYTES", "value": str(config.payload_bytes)},
        {"name": "WRITE_SECONDS", "value": str(config.write_seconds)},
        {"name": "READ_TIMEOUT", "value": "15"},
    ]
    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "terminationGracePeriodSeconds": 0,
        "containers": [
            {
                "name": "client",
                "image": config.image,
                "imagePullPolicy": "IfNotPresent",
                "command": ["/bin/sh", "/scripts/run.sh"],
                "env": env,
                "resources": {
                    "requests": {"cpu": "200m", "memory": "256Mi"},
                    "limits": {"cpu": "2", "memory": "1Gi"},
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
    if config.node_name:
        pod_spec["nodeName"] = config.node_name
    return [
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": config.name, "namespace": config.namespace},
            "data": {"writer.sh": WRITER_SCRIPT, "run.sh": RUN_SCRIPT},
        },
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": config.name,
                "namespace": config.namespace,
                "labels": {"app.kubernetes.io/name": "e2e-client"},
            },
            "spec": pod_spec,
        },
    ]


@dataclass(frozen=True)
class LogSummary:
    confirmed: dict[int, int]
    errors: tuple[WriteError, ...]
    events: tuple[ConfirmedEvent, ...]
    started_at: float | None
    stopped_at: float | None

    def first_confirmed_after(self, epoch: float) -> ConfirmedEvent | None:
        for event in self.events:
            if event.epoch >= epoch:
                return event
        return None


def parse_markers(lines: Iterable[str]) -> tuple[float | None, float | None]:
    started = stopped = None
    for raw in lines:
        parts = raw.strip().split()
        if len(parts) == 2 and parts[0] == "START":
            started = float(parts[1])
        elif len(parts) == 2 and parts[0] == "STOP":
            stopped = float(parts[1])
    return started, stopped


def summarize_log(lines: Iterable[str]) -> LogSummary:
    materialized = list(lines)
    confirmed, errors = parse_writer_log(materialized)
    started, stopped = parse_markers(materialized)
    return LogSummary(
        confirmed=confirmed,
        errors=errors,
        events=parse_confirmed_events(materialized),
        started_at=started,
        stopped_at=stopped,
    )


class ClientWorkload:
    def __init__(self, kubectl: Kubectl, config: WorkloadConfig):
        self.kubectl = kubectl
        self.config = config

    def create(self, *, timeout: float = 120) -> None:
        self.delete()
        self.kubectl.apply(build_client_manifest(self.config))
        self.kubectl.wait_pod_ready(self.config.name, timeout=timeout)

    def stop(self, *, timeout: float = 60) -> None:
        try:
            self.kubectl.exec(
                self.config.name, ["touch", "/tmp/stop"], timeout=timeout, check=False
            )
        except KubectlError:
            return

    def wait_finished(self, *, timeout: float = 120) -> None:
        def finished() -> bool:
            try:
                pod = self.kubectl.pod(self.config.name)
            except KubectlError:
                return True
            return (pod.raw.get("status") or {}).get("phase") in {"Succeeded", "Failed"}

        self.kubectl.wait_for(finished, timeout=timeout, description="клиент завершился")

    def logs(self) -> str:
        # Лог читается после завершения пода. Через туннель к API server
        # `kubectl logs` изредка отвечает ошибкой, и она превращалась
        # в пустой лог: сценарий rpo отмечался pass с нулём подтверждённых
        # коммитов. Повторяем чтение, чтобы транзиентная ошибка не теряла лог.
        last = ""
        for _ in range(3):
            try:
                last = self.kubectl.logs(self.config.name)
                if last.strip():
                    return last
            except KubectlError:
                pass
            time.sleep(1.0)
        return last

    def summary(self) -> LogSummary:
        return summarize_log(self.logs().splitlines())

    def delete(self) -> None:
        payload = build_client_manifest(self.config)
        try:
            self.kubectl.delete_manifest(payload)
        except KubectlError:
            pass

    def __enter__(self) -> "ClientWorkload":
        self.create()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()
        try:
            self.wait_finished(timeout=30)
        except TimeoutError:
            pass
        self.delete()


def wait_for_first_write(
    summary_provider: Callable[[], LogSummary],
    after: float,
    *,
    timeout: float,
    interval: float = 0.5,
) -> ConfirmedEvent | None:
    """Ждёт первую подтверждённую запись после события, читая лог клиента."""

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        event = summary_provider().first_confirmed_after(after)
        if event is not None:
            return event
        time.sleep(interval)
    return None
