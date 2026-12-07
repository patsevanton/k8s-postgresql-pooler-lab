"""Внешние пулеры: альтернативы встроенному pgBouncer.

Стенд отвечает на вопрос issue #72: можно ли заменить родной пулер оператора
на сторонний. Внешний пулер ставится в тот же namespace, смотрит на сервис
primary выбранного варианта, а встроенный пулер варианта на время прогона
отключается. Оператор внешний пулер не сопровождает: за переподключение к
новому primary после failover отвечает сам пулер, и именно это проверяет
сценарий `failover`.

Почему Helm-чарт, а не свои манифесты: у PgDog чарт уже собирает pgdog.toml
и users.toml из values, отдаёт Deployment, Service, PDB и правила раскладки.
Свои манифесты пришлось бы догонять вслед за upstream, и они разошлись бы с
его схемой конфигурации. У Odyssey и PgDoorman чарта нет — для них в этом
файле появится отдельная реализация на манифестах, когда дойдёт очередь
(см. poolers/README.md).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from lab.cluster import KubectlError

if TYPE_CHECKING:  # pragma: no cover - только для подсказок типов
    from variants.base import Variant


@dataclass(frozen=True)
class PoolerSpec:
    """Всё, что известно про альтернативу до её установки."""

    name: str
    image: str
    chart: str
    release: str
    version: str
    repo_name: str
    repo_url: str
    values: str
    port: int
    mode: str
    # Селектор подов пулера: по нему считаются пики `kubectl top` и ищутся
    # поды для отчёта. Метки чарта, а не осмысленное имя: PgDog ставит
    # app.kubernetes.io/name=pgdog.
    pod_labels: str


POOLERS: dict[str, PoolerSpec] = {
    "pgdog": PoolerSpec(
        name="pgdog",
        image="ghcr.io/pgdogdev/pgdog:v0.1.63",
        chart="pgdogdev/pgdog",
        release="pgdog",
        version="v0.99",
        repo_name="pgdogdev",
        repo_url="https://helm.pgdog.dev",
        values="poolers/pgdog/values.yaml",
        port=6432,
        mode="session",
        pod_labels="app.kubernetes.io/name=pgdog,app.kubernetes.io/instance=pgdog",
    ),
}


class ExternalPooler:
    """Сторонний пулер, поставленный перед сервисом primary варианта."""

    def __init__(self, spec: PoolerSpec, variant: "Variant"):
        self.spec = spec
        self.variant = variant
        self.config = variant.config

    # -- реквизиты -------------------------------------------------------

    @property
    def kubectl(self):
        return self.variant.kubectl

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def release(self) -> str:
        return self.spec.release

    @property
    def host(self) -> str:
        return (
            f"{self.spec.release}.{self.config.namespace}.svc.cluster.local"
        )

    @property
    def port(self) -> int:
        return self.spec.port

    @property
    def mode(self) -> str:
        return self.spec.mode

    def pods(self) -> list[str]:
        return sorted(
            pod.name
            for pod in self.kubectl.pods(selector=self.spec.pod_labels)
        )

    # -- установка -------------------------------------------------------

    def install(self) -> None:
        """Ставит пулер и направляет его на сервис primary варианта.

        Пароль клиентского пользователя передаётся `--set-string`, а не
        файлом: values в репозитории тогда не содержат секретов, а пароль
        остаётся тем же, что у пользователя в кластере — иначе авторизация
        через пулер не пройдёт.
        """

        self.variant.helm_repo_add(self.spec.repo_name, self.spec.repo_url)
        secret = self.variant.password()
        sets = [
            f"databases[0].host={self.variant.service_host}",
            f"databases[0].name={self.variant.database}",
            f"databases[0].port=5432",
            f"users[0].name={self.variant.user}",
            f"users[0].database={self.variant.database}",
            f"replicas={self.config.pooler_replicas}",
        ]
        self.variant.helm_upgrade(
            self.spec.release,
            self.spec.chart,
            version=self.spec.version,
            values=(self.spec.values,),
            sets=sets,
            set_strings=["users[0].password=" + secret],
        )

    def uninstall(self) -> None:
        self.variant.helm_uninstall(self.spec.release)

    def wait_ready(self, timeout: float | None = None) -> None:
        timeout = timeout or self.config.ready_timeout
        desired = self.config.pooler_replicas

        def ready() -> bool:
            try:
                deployment = self.kubectl.get("deployment", self.spec.release)
            except KubectlError:
                return False
            status = deployment.raw.get("status") or {}
            return (status.get("readyReplicas") or 0) >= desired

        self.kubectl.wait_for(
            ready,
            timeout=timeout,
            interval=3,
            description=f"{self.name}: пулер готов",
        )

    # -- описание --------------------------------------------------------

    def describe(self) -> dict[str, Any]:
        zones: dict[str, str] = {}
        for pod in self.pods():
            try:
                zones[pod] = self.kubectl.pod_zone(self.kubectl.pod(pod))
            except (KubectlError, TimeoutError):
                zones[pod] = ""
        return {
            "name": self.name,
            "chart": f"{self.spec.chart} {self.spec.version}",
            "image": self.spec.image,
            "mode": self.mode,
            "port": self.port,
            "host": self.host,
            "upstream": self.variant.service_host,
            "replicas_expected": self.config.pooler_replicas,
            "pods": self.pods(),
            "zones": zones,
        }


def build_pooler(name: str, variant: "Variant") -> ExternalPooler:
    try:
        spec = POOLERS[name]
    except KeyError:
        known = ", ".join(sorted(POOLERS))
        raise ValueError(
            f"неизвестный внешний пулер: {name} (есть: {known})"
        ) from None
    return ExternalPooler(spec, variant)
