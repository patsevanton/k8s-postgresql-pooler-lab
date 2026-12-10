"""Внешние пулеры: YAML-манифесты вместо Helm и родного pgBouncer.

У ванильного PostgreSQL нет встроенного пулера, поэтому пулер здесь не
«заменяет родной», а просто ставится отдельным Deployment между клиентом и
экземпляром pg-N. Один прогон — один пулер: он смотрит на конкретный сервис,
и смешивать в замере несколько реализаций нельзя.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from lab.cluster import KubectlError
from lab.config import REPO_ROOT

if TYPE_CHECKING:  # pragma: no cover - только для подсказок типов
    from variants.vanilla import VanillaPostgres


@dataclass(frozen=True)
class PoolerSpec:
    """Всё, что известно про реализацию до установки."""

    name: str
    image: str
    manifest: str
    release: str
    port: int
    mode: str
    # Селектор подов пулера: по нему считаются пики `kubectl top` и поды для
    # отчёта. Метки манифеста, а не осмысленное имя.
    pod_labels: str
    version: str


POOLERS: dict[str, PoolerSpec] = {
    "pgdog": PoolerSpec(
        name="pgdog",
        image="ghcr.io/pgdogdev/pgdog:v0.1.67",
        manifest="poolers/pgdog/pgdog.yaml",
        release="pgdog",
        port=6432,
        mode="session",
        pod_labels="app.kubernetes.io/name=pgdog,app.kubernetes.io/instance=pgdog",
        version="v0.1.67",
    ),
}


class ExternalPooler:
    """Сторонний пулер, поставленный перед одним экземпляром pg-N."""

    def __init__(self, spec: PoolerSpec, variant: VanillaPostgres):
        self.spec = spec
        self.variant = variant
        self.config = variant.config
        self._rendered: str = ""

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
        return f"{self.spec.release}.{self.config.namespace}.svc.cluster.local"

    @property
    def port(self) -> int:
        return self.spec.port

    @property
    def mode(self) -> str:
        return self.spec.mode

    def pods(self) -> list[str]:
        return sorted(
            pod.name for pod in self.kubectl.pods(selector=self.spec.pod_labels)
        )

    # -- установка -------------------------------------------------------

    def render(self) -> str:
        """Подставляет upstream, число реплик и пароль пользователя.

        Пароль кодируется как TOML-строка через JSON: экранирование кавычек
        и обратных косых черт у TOML и JSON совпадает, а руками собирать
        строку из пароля с спецсимволами нельзя.
        """

        text = (REPO_ROOT / self.spec.manifest).read_text(encoding="utf-8")
        # Простой replace, а не string.Template: в комментариях манифеста есть
        # "$(kubectl ...)", и Template счёл бы это битой подстановкой.
        replacements = {
            "${PG_NAMESPACE}": self.config.namespace,
            "${PGDOG_IMAGE}": self.spec.image,
            "${PGDOG_REPLICAS}": str(self.config.pooler_replicas),
            "${PG_UPSTREAM_HOST}": self.variant.service_host,
            "${PGDOG_USER_CREDENTIAL}": json.dumps(self.variant.credential()),
        }
        for placeholder, value in replacements.items():
            text = text.replace(placeholder, value)
        return text

    def install(self) -> None:
        self._rendered = self.render()
        self.kubectl.run(
            ["apply", "-f", "-"], input_text=self._rendered, timeout=300
        )

    def uninstall(self) -> None:
        text = self._rendered or self.render()
        self.kubectl.run(
            ["delete", "-f", "-", "--ignore-not-found", "--timeout=300s"],
            input_text=text,
            check=False,
            timeout=330,
        )

    def wait_ready(self, timeout: float | None = None) -> None:
        timeout = timeout or self.config.ready_timeout
        desired = self.config.pooler_replicas

        def ready() -> bool:
            try:
                deployment = self.kubectl.get("deployment", self.spec.release)
            except KubectlError:
                return False
            status = deployment.raw.get("status") or {}
            # status.replicas считает все неудалённые поды: во время раскатки
            # их больше desired, и без этой проверки сценарий видел 4 пода и
            # раскладку 2 + 1 + 0 вместо трёх зон.
            return (status.get("readyReplicas") or 0) >= desired and (
                status.get("replicas") or 0
            ) == desired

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
                zones[pod] = self.kubectl.pod_zone(pod)
            except (KubectlError, TimeoutError):
                zones[pod] = ""
        return {
            "name": self.name,
            "manifest": self.spec.manifest,
            "image": f"{self.spec.image} ({self.spec.version})",
            "mode": self.mode,
            "port": self.port,
            "host": self.host,
            "upstream": self.variant.service_host,
            "replicas_expected": self.config.pooler_replicas,
            "pods": self.pods(),
            "zones": zones,
        }


def build_pooler(name: str, variant: VanillaPostgres) -> ExternalPooler:
    try:
        spec = POOLERS[name]
    except KeyError:
        known = ", ".join(sorted(POOLERS))
        raise ValueError(
            f"неизвестный внешний пулер: {name} (есть: {known})"
        ) from None
    return ExternalPooler(spec, variant)
