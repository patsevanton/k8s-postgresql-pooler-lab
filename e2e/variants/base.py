"""Общий интерфейс варианта и всё, что не зависит от конкретного чарта."""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Sequence

from lab.cluster import Kubectl, KubectlError, Resource, selector
from lab.config import Config, REPO_ROOT
from lab.load import LoadConfig
from lab.pg import HEALTH_SQL, ReplicationHealth, replication_health, split_brain
from lab.workload import WorkloadConfig

if TYPE_CHECKING:  # pragma: no cover - только для подсказок типов
    from lab.poolers import ExternalPooler


@dataclass(frozen=True)
class PgNode:
    pod: str
    node: str
    zone: str
    role: str

    def to_dict(self) -> dict[str, str]:
        return {"pod": self.pod, "node": self.node, "zone": self.zone, "role": self.role}


class Variant(ABC):
    """Один способ поставки PostgreSQL.

    Сценарии знают только об этом интерфейсе: кто primary, какие поды с
    данными, как выполнить SQL и как выглядит health. Всё, что различается
    (лейблы, имена сервисов, контейнер, суперпользователь, TLS), — поля
    класса или переопределённые методы.
    """

    name: str
    family: str
    chart: str
    image: str
    mode: str
    user: str = "lab"
    database: str = "lab"
    superuser: str = "postgres"
    container: str = "postgres"
    sslmode: str = "require"
    expected_replicas: int = 2
    expected_synchronous: int = 1
    auto_failover: bool = True
    durable: bool = True
    service_name: str = ""
    password_secret: str = ""
    password_key: str = "password"
    # Селектор подов родного пулера. Нужен, чтобы отчёт показал: при внешнем
    # пулере родные поды действительно ушли, а не остались вторым путём.
    # У StackGres пулер — sidecar, отдельных подов нет, селектор пуст.
    builtin_pooler_labels: str = ""

    def __init__(self, kubectl: Kubectl, config: Config):
        self.kubectl = kubectl
        self.config = config
        # Внешний пулер вместо родного: его ставит lab/poolers.py, а вариант
        # только отдаёт на него клиентов и гасит встроенный.
        self.external_pooler: "ExternalPooler | None" = None
        self.builtin_pooler_enabled = True

    # -- установка -------------------------------------------------------

    @abstractmethod
    def install(self) -> None:
        raise NotImplementedError

    @abstractmethod
    def uninstall(self) -> None:
        raise NotImplementedError

    # -- поды ------------------------------------------------------------

    @abstractmethod
    def data_pods(self) -> list[str]:
        """Имена подов с PostgreSQL, без пулеров и служебных контейнеров."""

    @abstractmethod
    def primary_pod(self) -> str:
        raise NotImplementedError

    def replicas(self) -> list[str]:
        primary = self.primary_pod()
        return [pod for pod in self.data_pods() if pod != primary]

    def pod_role(self, pod: str) -> str:
        try:
            value = self.psql("SELECT pg_is_in_recovery()", pod=pod).strip()
        except (KubectlError, TimeoutError):
            return "unavailable"
        if value == "t":
            return "replica"
        if value == "f":
            return "primary"
        return "unknown"

    def nodes(self) -> list[PgNode]:
        result: list[PgNode] = []
        for pod in self.data_pods():
            try:
                resource = self.kubectl.pod(pod)
                node = self.kubectl.pod_node(resource)
                zone = self.kubectl.node_zone(node)
            except KubectlError:
                continue
            result.append(
                PgNode(pod=pod, node=node, zone=zone, role=self.pod_role(pod))
            )
        return result

    # -- SQL -------------------------------------------------------------

    def psql(
        self,
        sql: str,
        *,
        pod: str | None = None,
        user: str | None = None,
        database: str | None = None,
        container: str | None = None,
        timeout: float = 60,
    ) -> str:
        target = pod or self.primary_pod()
        command = [
            "psql",
            "-X",
            "-q",
            "-A",
            "-t",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            user or self.superuser,
            "-d",
            database or "postgres",
            "-c",
            sql,
        ]
        return self.kubectl.exec(
            target,
            command,
            container=container or self.container,
            timeout=timeout,
        )

    def sql_json(self, sql: str, *, pod: str | None = None, timeout: float = 60) -> Any:
        import json

        raw = self.psql(sql, pod=pod, timeout=timeout).strip()
        if not raw:
            return None
        return json.loads(raw)

    def health(self, *, pod: str | None = None) -> ReplicationHealth:
        import json

        raw = self.psql(HEALTH_SQL, pod=pod).strip()
        payload = json.loads(raw) if raw else {}
        return replication_health(payload)

    def replication_states_by_pod(self) -> dict[str, str]:
        """Состояние репликации по подам: имя → `sync_state`.

        `client_addr` в `pg_stat_replication` — это IP реплики, поэтому имя
        пода ищется по `status.podIP`, а не по `application_name`: у разных
        операторов имя приложения может не совпадать с именем пода. Поды без
        IP (удалённые, ещё не запущенные) в результат не попадают.
        """

        health = self.health()
        data_pods = set(self.data_pods())
        by_ip: dict[str, str] = {}
        for resource in self.kubectl.pods():
            ip = (resource.raw.get("status") or {}).get("podIP")
            if ip and resource.name in data_pods:
                by_ip[ip] = resource.name
        states: dict[str, str] = {}
        for replica in health.replicas:
            name = by_ip.get(replica.client_addr or "")
            if name is None:
                candidate = replica.application_name or ""
                name = candidate if candidate in data_pods else None
            if name:
                states[name] = replica.sync_state
        return states

    def synchronous_pods(self) -> list[str]:
        """Поды, которые primary считает синхронными репликами."""

        return sorted(
            pod
            for pod, state in self.replication_states_by_pod().items()
            if state in {"sync", "quorum"}
        )

    def sync_zone_report(self) -> dict[str, Any]:
        """Где primary и sync-реплика и разнесены ли они по зонам."""

        try:
            primary = self.primary_pod()
            primary_zone = self.kubectl.pod_zone(primary)
        except (KubectlError, TimeoutError) as exc:
            return {"error": str(exc)[:300], "separated": False}
        sync_pods = self.synchronous_pods()
        sync_zones: dict[str, str] = {}
        for pod in sync_pods:
            try:
                sync_zones[pod] = self.kubectl.pod_zone(pod)
            except (KubectlError, TimeoutError):
                sync_zones[pod] = ""
        return {
            "primary": primary,
            "primary_zone": primary_zone,
            "sync_pods": sync_pods,
            "sync_zones": sync_zones,
            "separated": bool(sync_pods)
            and all(zone and zone != primary_zone for zone in sync_zones.values()),
        }

    def replication_states(self) -> dict[str, bool | None]:
        states: dict[str, bool | None] = {}
        for pod in self.data_pods():
            try:
                value = self.psql("SELECT pg_is_in_recovery()", pod=pod, timeout=15).strip()
            except (KubectlError, TimeoutError):
                states[pod] = None
                continue
            states[pod] = value == "t" if value in {"t", "f"} else None
        return states

    def split_brain(self) -> list[str]:
        return split_brain(self.replication_states())

    def server_version(self) -> str:
        return self.psql("SHOW server_version").strip()

    # -- готовность ------------------------------------------------------

    def wait_ready(self, timeout: float | None = None) -> None:
        timeout = timeout or self.config.ready_timeout

        def ready() -> bool:
            pods = {pod.name: pod for pod in self.kubectl.pods()}
            for name in self.data_pods():
                pod = pods.get(name)
                if pod is None or not self.kubectl.pod_is_ready(pod):
                    return False
            pooler = self.pooler_host()
            if pooler:
                # И родной пулер, и внешний — Deployment с именем, равным
                # первому сегменту DNS-имени (cnpg-pooler, pgdog, ...).
                try:
                    deployment = self.kubectl.get(
                        "deployment", pooler.split(".")[0]
                    )
                except KubectlError:
                    return False
                spec = deployment.raw.get("spec") or {}
                status = deployment.raw.get("status") or {}
                desired = spec.get("replicas") or 1
                if (status.get("readyReplicas") or 0) < desired:
                    return False
            try:
                health = self.health()
            except (KubectlError, TimeoutError):
                return False
            return (
                health.streaming >= self.expected_replicas
                and health.synchronous >= self.expected_synchronous
            )

        self.kubectl.wait_for(
            ready, timeout=timeout, interval=3, description=f"{self.name}: кластер готов"
        )

    def restart_pod(self, pod: str, *, force: bool = False) -> None:
        if force:
            self.kubectl.run(["delete", "pod", pod, "--grace-period=0", "--force"])
        else:
            self.kubectl.delete_pod(pod)

    # -- клиент ----------------------------------------------------------

    def password(self) -> str:
        return self.kubectl.secret_value(self.password_secret, self.password_key)

    def ensure_secret(self, name: str, key: str, value: str | None = None) -> str:
        """Создаёт секрет один раз и возвращает пароль.

        Повторный install не должен менять пароль: иначе старые данные
        останутся, а приложение перестанет подключаться.
        """

        import secrets

        try:
            return self.kubectl.secret_value(name, key)
        except KubectlError:
            generated = value or secrets.token_urlsafe(24)
            self.kubectl.apply_secret(name, {key: generated})
            return generated

    @property
    def service_host(self) -> str:
        return f"{self.service_name}.{self.config.namespace}.svc.cluster.local"

    def builtin_pooler_host(self) -> str | None:
        """Хост родного пулера оператора, если вариант его разворачивает."""
        return None

    def builtin_pooler_pods(self) -> list[str]:
        if not self.builtin_pooler_labels:
            return []
        return sorted(
            pod.name for pod in self.kubectl.pods(selector=self.builtin_pooler_labels)
        )

    def pooler_host(self) -> str | None:
        """Хост пулера, через который идут клиенты: внешний или родной."""

        if self.external_pooler is not None:
            return self.external_pooler.host
        if not self.builtin_pooler_enabled:
            return None
        return self.builtin_pooler_host()

    @property
    def pooler_port(self) -> int:
        """Порт клиентского пулер-пути.

        У pgBouncer он совпадает с PostgreSQL (5432), у PgDog — 6432, поэтому
        порт берётся из пулера, а не зашит в код сценария.
        """

        if self.external_pooler is not None:
            return self.external_pooler.port
        return 5432

    @property
    def pooler_kind(self) -> str:
        if self.external_pooler is not None:
            return self.external_pooler.name
        if self.builtin_pooler_enabled:
            return "pgbouncer"
        return "none"

    def usage_prefixes(self) -> tuple[str, ...]:
        """Префиксы имён подов варианта для `kubectl top`.

        Без внешнего пулера в namespace лежат поды соседних кластеров: фильтр
        по префиксу не даёт им размыть картину узкого места.
        """

        prefixes = (self.name,)
        if self.external_pooler is not None:
            prefixes = prefixes + (self.external_pooler.release,)
        return prefixes

    def wait_builtin_pooler_gone(self, timeout: float = 180) -> None:
        """Ждёт, пока поды родного пулера исчезнут.

        Удаление CR или патч возвращаются раньше, чем оператор снимает поды.
        Без ожидания сценарий `pooler` увидел бы ещё живой pgBouncer и решил,
        что родной пулер не отключён. Таймаут не фатален: отчёт всё равно
        покажет оставшиеся поды в `builtin_pooler_pods`.
        """

        if not self.builtin_pooler_labels:
            return
        try:
            self.kubectl.wait_for(
                lambda: not self.builtin_pooler_pods(),
                timeout=timeout,
                interval=3,
                description=f"{self.name}: родной пулер удалён",
            )
        except TimeoutError:
            pass

    def disable_builtin_pooler(self) -> None:
        """Гасит родной пулер варианта перед установкой внешнего.

        По умолчанию достаточно флага: CloudNativePG создаёт пулер отдельным
        CR и его просто не применяют. Операторы, у которых пулер задан в CR
        кластера, переопределяют метод патчем живой CR.
        """

        self.builtin_pooler_enabled = False

    def client_config(
        self,
        *,
        threads: int | None = None,
        payload_bytes: int | None = None,
        write_seconds: int | None = None,
        node_name: str | None = None,
    ) -> WorkloadConfig:
        secret = self.password()
        return WorkloadConfig(
            namespace=self.config.namespace,
            threads=threads or self.config.threads,
            payload_bytes=payload_bytes or self.config.payload_bytes,
            write_seconds=write_seconds or int(self.config.write_seconds),
            node_name=node_name,
            service_host=self.service_host,
            service_port=5432,
            user=self.user,
            database=self.database,
            password=secret,
        )

    def load_config(
        self,
        *,
        clients: int | None = None,
        jobs: int | None = None,
        seconds: int | None = None,
        payload_bytes: int | None = None,
        generators: int | None = None,
        nodes: Sequence[str] = (),
        node_name: str | None = None,
        host: str | None = None,
        port: int | None = None,
        name: str = "e2e-load",
        sync_commit: str = "",
    ) -> LoadConfig:
        secret = self.password()
        return LoadConfig(
            namespace=self.config.namespace,
            name=name,
            clients=clients or self.config.load_clients,
            jobs=jobs or self.config.load_jobs,
            seconds=seconds or int(self.config.load_seconds),
            payload_bytes=payload_bytes or self.config.load_payload_bytes,
            generators=self.config.load_generators if generators is None else generators,
            nodes=tuple(nodes),
            node_name=node_name,
            service_host=host or self.service_host,
            service_port=port or 5432,
            user=self.user,
            database=self.database,
            password=secret,
            sync_commit=sync_commit,
        )

    # -- описание --------------------------------------------------------

    def describe(self) -> dict[str, Any]:
        nodes = self.nodes()
        try:
            health = self.health()
            health_dict = health.to_dict()
        except (KubectlError, TimeoutError) as exc:
            health_dict = {"error": str(exc)}
        return {
            "family": self.family,
            "chart": self.chart,
            "image": self.image,
            "mode": self.mode,
            "server_version": self._safe(self.server_version),
            "service": self.service_host,
            "pooler": self.pooler_host(),
            "pooler_kind": self.pooler_kind,
            "pooler_port": self.pooler_port,
            "auto_failover": self.auto_failover,
            "durable": self.durable,
            "expected_replicas": self.expected_replicas,
            "expected_synchronous": self.expected_synchronous,
            "nodes": [node.to_dict() for node in nodes],
            "zones": sorted({node.zone for node in nodes}),
            "health": health_dict,
        }

    @staticmethod
    def _safe(function: Callable[[], Any]) -> Any:
        try:
            return function()
        except Exception as exc:  # noqa: BLE001 - отчёт не должен падать
            return f"error: {exc}"

    # -- helm / kubectl ---------------------------------------------------

    def repo_path(self, relative: str) -> Path:
        return REPO_ROOT / relative

    def helm_repo_add(self, name: str, url: str) -> None:
        self.kubectl.run(["helm", "repo", "add", name, url, "--force-update"], timeout=120)

    def helm_repo_update(self) -> None:
        self.kubectl.run(["helm", "repo", "update"], timeout=180)

    def helm_upgrade(
        self,
        release: str,
        chart: str,
        *,
        version: str | None = None,
        values: Sequence[str] = (),
        sets: Sequence[str] = (),
        set_strings: Sequence[str] = (),
        namespace: str | None = None,
        create_namespace: bool = False,
    ) -> None:
        command = [
            "helm",
            "upgrade",
            "--install",
            release,
            chart,
            "-n",
            namespace or self.config.namespace,
            # У pre-install hook свой таймаут, независимый от timeout
            # subprocess: дефолтные 5 минут не хватает, когда образ хука
            # (quay.io/ongres/kubectl) тянется впервые. StackGres на первом
            # прогоне упирался в это и релиз оставался в статусе failed.
            "--timeout",
            "15m",
        ]
        if create_namespace:
            command.append("--create-namespace")
        if version:
            command.extend(["--version", version])
        for value in values:
            command.extend(["-f", str(self.repo_path(value))])
        for item in sets:
            command.extend(["--set", item])
        # --set-string не пытается угадать тип: пароль из секрета может
        # начинаться с цифры или содержать запятую, и --set его испортит.
        for item in set_strings:
            command.extend(["--set-string", item])
        # helm — не kubectl, но обёртка даёт таймаут и понятную ошибку.
        self.kubectl.run(command, timeout=900)

    def helm_uninstall(self, *releases: str, namespace: str | None = None) -> None:
        for release in releases:
            self.kubectl.run(
                [
                    "helm",
                    "uninstall",
                    release,
                    "-n",
                    namespace or self.config.namespace,
                    "--ignore-not-found",
                ],
                timeout=300,
                check=False,
            )

    def apply_file(self, relative: str, timeout: float = 300) -> None:
        self.kubectl.run(
            ["apply", "-f", str(self.repo_path(relative))], timeout=timeout
        )

    def wait_crd(self, name: str, timeout: float = 180) -> None:
        self.kubectl.wait_for(
            lambda: self._crd_exists(name),
            timeout=timeout,
            interval=2,
            description=f"CRD {name}",
        )

    def _crd_exists(self, name: str) -> bool:
        completed = self.kubectl.run(
            ["get", "customresourcedefinition", name], check=False, timeout=20
        )
        return completed.returncode == 0

    def pdb_info(self) -> list[dict[str, Any]]:
        result = []
        for pdb in self.kubectl.list("poddisruptionbudgets"):
            status = pdb.raw.get("status") or {}
            result.append(
                {
                    "name": pdb.name,
                    "disruptions_allowed": status.get("disruptionsAllowed"),
                    "expected_pods": status.get("expectedPods"),
                    "current_healthy": status.get("currentHealthy"),
                }
            )
        return sorted(result, key=lambda item: item["name"])

    def psql_via_service(self, sql: str, *, timeout: float = 30) -> str:
        """Клиентский путь: psql из пода в сервис primary по DNS.

        Так проверяется то, что увидит приложение: Service и его endpoints,
        а не локальный сокет внутри пода с базой.
        """

        secret = self.password()
        command = [
            "env",
            "PGPASSWORD=" + secret,
            f"PGSSLMODE={self.sslmode}",
            f"PGCONNECT_TIMEOUT=5",
            "psql",
            "-X",
            "-q",
            "-A",
            "-t",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            self.service_host,
            "-p",
            "5432",
            "-U",
            self.user,
            "-d",
            self.database,
            "-c",
            sql,
        ]
        return self.kubectl.exec(
            self.primary_pod(), command, container=self.container, timeout=timeout
        )

    def service_reachable(self) -> bool:
        """Проверка клиентского пути через сервис, а не через под."""

        try:
            self.psql_via_service("SELECT 1")
        except (KubectlError, TimeoutError):
            return False
        return True

    def switchover(self) -> None:
        raise NotImplementedError(f"{self.name}: плановое переключение не реализовано")

    def wait_for_new_primary(self, old: str, *, timeout: float) -> str:
        def changed() -> str | None:
            try:
                current = self.primary_pod()
            except (KubectlError, TimeoutError):
                return None
            return current if current and current != old else None

        return self.kubectl.wait_for(
            changed,
            timeout=timeout,
            interval=0.5,
            description=f"{self.name}: новый primary вместо {old}",
        )

    def wait_healthy(self, *, timeout: float | None = None) -> None:
        timeout = timeout or self.config.recovery_timeout

        def healthy() -> bool:
            try:
                health = self.health()
            except (KubectlError, TimeoutError):
                return False
            return (
                health.primary
                and health.streaming >= self.expected_replicas
                and health.synchronous >= self.expected_synchronous
                and not self.split_brain()
            )

        self.kubectl.wait_for(
            healthy, timeout=timeout, interval=2, description=f"{self.name}: healthy"
        )

    def pod_selector(self, **labels: str) -> list[Resource]:
        return self.kubectl.pods(selector=selector(**labels))

    def eval_psql(self, sql: str, *, pod: str | None = None, timeout: float = 60) -> str:
        return self.psql(sql, pod=pod, timeout=timeout)


def pod_names_by_prefix(kubectl: Kubectl, prefix: str) -> list[str]:
    return sorted(
        pod.name for pod in kubectl.pods() if pod.name.startswith(prefix)
    )


def sleep_until(epoch: float) -> None:
    delay = epoch - time.time()
    if delay > 0:
        time.sleep(delay)
