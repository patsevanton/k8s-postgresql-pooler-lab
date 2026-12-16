"""Внешние пулеры: YAML-манифесты вместо Helm и родного pgBouncer.

У ванильного PostgreSQL нет встроенного пулера, поэтому пулер здесь не
«заменяет родной», а просто ставится отдельным Deployment между клиентом и
экземпляром pg-N. Один прогон — один пулер: он смотрит на конкретный сервис,
и смешивать в замере несколько реализаций нельзя.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from lab.cluster import KubectlError
from lab.config import REPO_ROOT

# Плейсхолдеры в манифестах: ${PG_NAMESPACE}, ${PG_UPSTREAM_HOST},
# ${PG_POOL_MODE} и ${PG_POOL_SIZE} общие, остальные у каждой реализации свои.
# Проверяются на этапе рендера, чтобы опечатка в имени переменной не
# превращалась в тихо применённый манифест.
_PLACEHOLDER = re.compile(r"\$\{[A-Z0-9_]+\}")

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
    # Селектор подов пулера: по нему считаются пики `kubectl top` и поды для
    # отчёта. Метки манифеста, а не осмысленное имя.
    pod_labels: str
    version: str
    # Имена подстановок в манифесте: семантическое значение -> плейсхолдер.
    # Свои имена у каждой реализации, чтобы манифест читался без словаря
    # соответствий: ${PGDOG_REPLICAS} сразу говорит, чей это манифест.
    placeholders: dict[str, str]


POOLERS: dict[str, PoolerSpec] = {
    "pgdog": PoolerSpec(
        name="pgdog",
        image="ghcr.io/pgdogdev/pgdog:v0.1.68",
        manifest="poolers/pgdog/pgdog.yaml",
        release="pgdog",
        port=6432,
        pod_labels="app.kubernetes.io/name=pgdog,app.kubernetes.io/instance=pgdog",
        version="v0.1.68",
        placeholders={
            "namespace": "${PG_NAMESPACE}",
            "image": "${PGDOG_IMAGE}",
            "replicas": "${PGDOG_REPLICAS}",
            "upstream": "${PG_UPSTREAM_HOST}",
            "mode": "${PG_POOL_MODE}",
            "pool_size": "${PG_POOL_SIZE}",
            "password_json": "${PGDOG_USER_CREDENTIAL}",
        },
    ),
    "odyssey": PoolerSpec(
        name="odyssey",
        image="ghcr.io/yandex/odyssey:1.5.5",
        manifest="poolers/odyssey/odyssey.yaml",
        release="odyssey",
        port=6432,
        pod_labels=(
            "app.kubernetes.io/name=odyssey,"
            "app.kubernetes.io/instance=odyssey"
        ),
        version="1.5.5",
        placeholders={
            "namespace": "${PG_NAMESPACE}",
            "image": "${ODYSSEY_IMAGE}",
            "replicas": "${ODYSSEY_REPLICAS}",
            "upstream": "${PG_UPSTREAM_HOST}",
            "mode": "${PG_POOL_MODE}",
            "pool_size": "${PG_POOL_SIZE}",
            "password_quoted": "${ODYSSEY_USER_PASSWORD}",
        },
    ),
    "pgdoorman": PoolerSpec(
        name="pgdoorman",
        image="ghcr.io/ozontech/pg_doorman:v3.12.0",
        manifest="poolers/pgdoorman/pgdoorman.yaml",
        release="pgdoorman",
        port=6432,
        pod_labels=(
            "app.kubernetes.io/name=pgdoorman,"
            "app.kubernetes.io/instance=pgdoorman"
        ),
        version="v3.12.0",
        placeholders={
            "namespace": "${PG_NAMESPACE}",
            "image": "${PGDOORMAN_IMAGE}",
            "replicas": "${PGDOORMAN_REPLICAS}",
            "upstream": "${PG_UPSTREAM_HOST}",
            "mode": "${PG_POOL_MODE}",
            "pool_size": "${PG_POOL_SIZE}",
            "password_json": "${PGDOORMAN_USER_PASSWORD}",
            "password_scram": "${PGDOORMAN_PASSWORD_SCRAM}",
        },
    ),
    "pgcat": PoolerSpec(
        name="pgcat",
        image="ghcr.io/postgresml/pgcat:v1.2.0",
        manifest="poolers/pgcat/pgcat.yaml",
        release="pgcat",
        port=6432,
        pod_labels="app.kubernetes.io/name=pgcat,app.kubernetes.io/instance=pgcat",
        version="v1.2.0",
        placeholders={
            "namespace": "${PG_NAMESPACE}",
            "image": "${PGCAT_IMAGE}",
            "replicas": "${PGCAT_REPLICAS}",
            "upstream": "${PG_UPSTREAM_HOST}",
            "mode": "${PG_POOL_MODE}",
            "pool_size": "${PG_POOL_SIZE}",
            "password_json": "${PGCAT_USER_PASSWORD}",
            "admin_password_json": "${PGCAT_ADMIN_PASSWORD}",
        },
    ),
}


def _scram_sha_256(password: str, *, salt: bytes, iterations: int = 4096) -> str:
    """Собирает SCRAM-SHA-256-верификатор в формате PostgreSQL.

    PgDoorman принимает клиентский пароль только как MD5- или
    SCRAM-верификатор. SCRAM выбран потому, что MD5 в PostgreSQL 18 объявлен
    устаревшим и будет удалён; формат совпадает с pg_authid.rolpassword.
    """

    salted = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()

    def b64(value: bytes) -> str:
        return base64.b64encode(value).decode("ascii")

    return (
        f"SCRAM-SHA-256${iterations}:{b64(salt)}"
        f"${b64(stored_key)}:{b64(server_key)}"
    )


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
        return self.config.pooler_mode

    def pods(self) -> list[str]:
        return sorted(
            pod.name for pod in self.kubectl.pods(selector=self.spec.pod_labels)
        )

    # -- установка -------------------------------------------------------

    def render(self) -> str:
        """Подставляет upstream, число реплик и пароль пользователя.

        Формат пароля зависит от реализации: PgDog и PgCat получают
        JSON-строку (экранирование совпадает с TOML), Odyssey — строку в
        двойных кавычках, PgDoorman — SCRAM-SHA-256-верификатор.

        PgDoorman не принимает пароль открытым текстом: для клиентской
        аутентификации ему нужен SCRAM-SHA-256-верификатор. Соль выводится
        из namespace и пользователя, а не из random: иначе каждый `apply`
        менял бы ConfigMap и запускал лишнюю раскатку при том же пароле.
        """

        text = (REPO_ROOT / self.spec.manifest).read_text(encoding="utf-8")
        password = self.variant.credential()
        if self.spec.placeholders.get("password_quoted") and (
            '"' in password or "\n" in password or "\r" in password
        ):
            # Лексер Odyssey раскрывает только \" и не умеет вернуть кавычку
            # в значение, поэтому такой пароль молча сломал бы аутентификацию.
            raise ValueError(
                f"{self.name}: пароль с двойной кавычкой или переводом строки "
                "не поддерживается этим пулером; стенд генерирует URL-safe "
                "пароль, для своего секрета возьмите token_urlsafe"
            )
        password_json = json.dumps(password)
        scram_salt = hashlib.sha256(
            f"pgdoorman:{self.config.namespace}:{self.variant.user}".encode()
        ).digest()[:16]
        values = {
            "namespace": self.config.namespace,
            "image": self.spec.image,
            "replicas": str(self.config.pooler_replicas),
            "upstream": self.variant.service_host,
            "mode": self.mode,
            "pool_size": str(self.config.pooler_pool_size),
            "password_json": password_json,
            "admin_password_json": password_json,
            # Odyssey unescapes только \" и не трогает \\, поэтому JSON-строка
            # с обратными косыми чертами дошла бы до пулера искажённой.
            "password_quoted": '"' + password.replace('"', '\\"') + '"',
            "password_scram": _scram_sha_256(password, salt=scram_salt),
        }
        # Простой replace, а не string.Template: в комментариях манифеста есть
        # "$(kubectl ...)", и Template счёл бы это битой подстановкой.
        for key, placeholder in self.spec.placeholders.items():
            try:
                value = values[key]
            except KeyError:
                raise ValueError(
                    f"{self.name}: неизвестная подстановка {placeholder} ({key})"
                ) from None
            text = text.replace(placeholder, value)
        leftover = sorted(set(_PLACEHOLDER.findall(text)))
        if leftover:
            raise ValueError(
                f"{self.name}: не подставлены переменные {', '.join(leftover)}"
            )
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
            "pool_size": self.config.pooler_pool_size,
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
