"""Настройки прогона: всё, что читается из окружения один раз."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS_DIR = REPO_ROOT / "e2e" / "artifacts"

VARIANTS = ("vanilla",)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return float(raw)


@dataclass(frozen=True)
class Config:
    """Параметры одного прогона.

    Стенд — три одинаковых самостоятельных PostgreSQL (pg-0, pg-1, pg-2) и
    пулер перед одним из них. Пулер подключается к конкретному экземпляру
    (`target`), а не к балансировщику поверх трёх разных баз: сравнивать
    пулеры на разных данных было бы нечестно.
    """

    namespace: str = "postgresql-lab"
    variants: tuple[str, ...] = VARIANTS
    # К какому экземпляру подключён пулер и путь service.
    target: str = "pg-0"
    # Внешний пулер (poolers/README.md).
    pooler: str = ""
    pooler_replicas: int = 3
    # Режим пулинга и размер серверного пула на реплику.
    pooler_mode: str = "session"
    pooler_pool_size: int = 90
    # Нагрузочный профиль pgbench: TPS и перцентили задержки.
    load_clients: int = 48
    load_jobs: int = 12
    load_seconds: float = 600.0
    load_payload_bytes: int = 4096
    load_generators: int = 0
    # Протокол pgbench: simple, extended или prepared.
    load_protocol: str = "prepared"
    # service — прямой сервис экземпляра, pooler — через пулер.
    load_paths: tuple[str, ...] = ("service", "pooler")
    ready_timeout: float = 600.0
    report_dir: Path = field(default_factory=lambda: ARTIFACTS_DIR)
    run_id: str = ""
    cluster_name: str = "postgres-pooler-e2e"
    kubeconfig: str | None = None

    @classmethod
    def from_env(cls) -> Config:
        raw_variants = os.environ.get("E2E_VARIANTS", "")
        variants = tuple(v.strip() for v in raw_variants.split(",") if v.strip())
        if not variants:
            variants = VARIANTS
        unknown = sorted(set(variants) - set(VARIANTS))
        if unknown:
            raise ValueError(f"неизвестные варианты: {', '.join(unknown)}")
        raw_paths = os.environ.get("E2E_LOAD_PATHS", "")
        load_paths = tuple(p.strip() for p in raw_paths.split(",") if p.strip())
        if not load_paths:
            load_paths = cls.load_paths
        unknown_paths = sorted(set(load_paths) - {"service", "pooler"})
        if unknown_paths:
            raise ValueError(f"неизвестные пути нагрузки: {', '.join(unknown_paths)}")
        pooler_mode = os.environ.get("E2E_POOLER_MODE", cls.pooler_mode)
        if pooler_mode not in {"session", "transaction"}:
            raise ValueError(
                f"неизвестный режим пулера: {pooler_mode} "
                "(есть: session, transaction)"
            )
        load_protocol = os.environ.get("E2E_LOAD_PROTOCOL", cls.load_protocol)
        if load_protocol not in {"simple", "extended", "prepared"}:
            raise ValueError(
                f"неизвестный протокол нагрузки: {load_protocol} "
                "(есть: simple, extended, prepared)"
            )
        return cls(
            namespace=cls.namespace,
            variants=variants,
            target=os.environ.get("E2E_TARGET", cls.target),
            pooler=os.environ.get("E2E_POOLER", cls.pooler),
            pooler_replicas=_env_int("E2E_POOLER_REPLICAS", cls.pooler_replicas),
            pooler_mode=pooler_mode,
            pooler_pool_size=_env_int(
                "E2E_POOLER_POOL_SIZE", cls.pooler_pool_size
            ),
            load_clients=_env_int("E2E_LOAD_CLIENTS", cls.load_clients),
            load_jobs=_env_int("E2E_LOAD_JOBS", cls.load_jobs),
            load_seconds=_env_float("E2E_LOAD_SECONDS", cls.load_seconds),
            load_payload_bytes=_env_int(
                "E2E_LOAD_PAYLOAD_BYTES", cls.load_payload_bytes
            ),
            load_generators=_env_int("E2E_LOAD_GENERATORS", cls.load_generators),
            load_protocol=load_protocol,
            load_paths=load_paths,
            ready_timeout=_env_float("E2E_READY_TIMEOUT", cls.ready_timeout),
            report_dir=Path(os.environ.get("E2E_REPORT_DIR", ARTIFACTS_DIR)),
            run_id=os.environ.get("E2E_RUN_ID", ""),
            cluster_name=os.environ.get("E2E_CLUSTER_NAME", cls.cluster_name),
            kubeconfig=os.environ.get("KUBECONFIG"),
        )
