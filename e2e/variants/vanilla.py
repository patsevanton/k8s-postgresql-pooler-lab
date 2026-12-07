"""Ванильный PostgreSQL: три одинаковых самостоятельных экземпляра.

Никакого оператора и никакой репликации: StatefulSet `pg` из
manifests/postgres/postgres.yaml поднимает pg-0, pg-1 и pg-2 с одним образом
и одними настройками. Пулер подключается к одному из них, поэтому замер
зависит только от пулера, а не от разницы между кластерами.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from typing import Any

from lab.cluster import Kubectl, KubectlError
from lab.config import REPO_ROOT, Config


class VanillaPostgres:
    name = "vanilla"
    family = "vanilla"
    chart = "manifests/postgres/postgres.yaml"
    image = "postgres:18.7-bookworm"
    mode = "standalone, без репликации"
    user = "lab"
    database = "lab"
    # Официальный образ делает POSTGRES_USER суперпользователем, поэтому
    # отдельного postgres-пользователя в стенде нет.
    superuser = "lab"
    container = "postgres"
    # Столько же реплик у StatefulSet в manifests/postgres/postgres.yaml.
    instances = 3
    # У ванильного PostgreSQL TLS не настроен: сертификат пришлось бы
    # генерировать и монтировать отдельно, а проверяется здесь не он.
    sslmode = "disable"
    secret_name = "pg-lab"
    secret_key = "password"

    def __init__(self, kubectl: Kubectl, config: Config):
        self.kubectl = kubectl
        self.config = config
        self.external_pooler = None

    # -- имена -----------------------------------------------------------

    def data_pods(self) -> list[str]:
        return [f"pg-{index}" for index in range(self.instances)]

    def target_pod(self) -> str:
        pod = self.config.target
        if pod not in self.data_pods():
            raise ValueError(
                f"target {pod!r} не входит в экземпляры {', '.join(self.data_pods())}"
            )
        return pod

    @property
    def service_name(self) -> str:
        return self.target_pod()

    @property
    def service_host(self) -> str:
        return f"{self.service_name}.{self.config.namespace}.svc.cluster.local"

    # -- установка -------------------------------------------------------

    def install(self) -> None:
        self.ensure_secret()
        self.kubectl.run(
            ["apply", "-f", str(REPO_ROOT / self.chart)], timeout=300
        )
        self.wait_ready()

    def uninstall(self) -> None:
        # PVC StatefulSet не удаляет: данные переживают переустановку. Для
        # полной очистки README показывает удаление PVC отдельно.
        self.kubectl.run(
            [
                "delete",
                "-f",
                str(REPO_ROOT / self.chart),
                "--ignore-not-found",
                "--timeout=300s",
            ],
            check=False,
            timeout=330,
        )

    def ensure_secret(self) -> str:
        """Создаёт пароль один раз: переустановка не должна менять данные."""

        try:
            self.kubectl.get("secret", self.secret_name)
        except KubectlError:
            generated = secrets.token_urlsafe(24)
            self.kubectl.apply_secret(
                self.secret_name,
                {"username": self.user, "password": generated},
            )
            return generated
        # Секрет уже есть: пароль не перегенерируется, иначе PostgreSQL с
        # прежним паролем перестанет пускать клиентов.
        return self.credential()

    def credential(self) -> str:
        return self.kubectl.secret_value(self.secret_name, self.secret_key)

    # -- SQL -------------------------------------------------------------

    def psql(
        self,
        sql: str,
        *,
        pod: str | None = None,
        database: str | None = None,
        user: str | None = None,
        timeout: float = 60,
    ) -> str:
        target = pod or self.target_pod()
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
            target, command, container=self.container, timeout=timeout
        )

    def server_version(self, *, pod: str | None = None) -> str:
        return self.psql("SHOW server_version", pod=pod).strip()

    # -- готовность ------------------------------------------------------

    def wait_ready(self, timeout: float | None = None) -> None:
        timeout = timeout or self.config.ready_timeout

        def ready() -> bool:
            for pod in self.data_pods():
                try:
                    if not self.kubectl.pod_is_ready(pod):
                        return False
                except KubectlError:
                    return False
            try:
                return self.psql("SELECT 1", timeout=10).strip() == "1"
            except (KubectlError, TimeoutError):
                return False

        self.kubectl.wait_for(
            ready,
            timeout=timeout,
            interval=3,
            description=f"{self.name}: {len(self.data_pods())} экземпляра готовы",
        )

    def wait_pod_ready(self, pod: str, timeout: float = 300) -> None:
        self.kubectl.wait_pod_ready(pod, timeout=timeout)

    # -- пулер -----------------------------------------------------------

    def pooler_host(self) -> str | None:
        if self.external_pooler is None:
            return None
        return self.external_pooler.host

    @property
    def pooler_port(self) -> int:
        if self.external_pooler is None:
            return 5432
        return self.external_pooler.port

    @property
    def pooler_kind(self) -> str:
        if self.external_pooler is None:
            return "none"
        return self.external_pooler.name

    def usage_prefixes(self) -> tuple[str, ...]:
        prefixes: tuple[str, ...] = ("pg-",)
        if self.external_pooler is not None:
            prefixes = prefixes + (self.external_pooler.release,)
        return prefixes

    # -- описание --------------------------------------------------------

    def nodes(self) -> list[dict[str, str]]:
        result: list[dict[str, str]] = []
        for pod in self.data_pods():
            try:
                resource = self.kubectl.pod(pod)
                node = self.kubectl.pod_node(resource)
                zone = self.kubectl.node_zone(node)
            except (KubectlError, TimeoutError):
                continue
            result.append(
                {
                    "pod": pod,
                    "node": node,
                    "zone": zone,
                    # Репликации нет: каждый под — самостоятельная база.
                    "role": "standalone",
                }
            )
        return result

    def describe(self) -> dict[str, Any]:
        nodes = self.nodes()
        return {
            "family": self.family,
            "chart": self.chart,
            "image": self.image,
            "mode": self.mode,
            "instances": len(self.data_pods()),
            "target": self.target_pod(),
            "server_version": self._safe(self.server_version),
            "service": self.service_host,
            "pooler": self.pooler_host(),
            "pooler_kind": self.pooler_kind,
            "pooler_port": self.pooler_port,
            "nodes": nodes,
            "zones": sorted({node["zone"] for node in nodes}),
        }

    @staticmethod
    def _safe(function: Callable[[], Any]) -> Any:
        try:
            return function()
        except Exception as exc:  # noqa: BLE001 - отчёт не должен падать
            return f"error: {exc}"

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
