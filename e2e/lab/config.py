"""Настройки прогона: всё, что читается из окружения один раз."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS_DIR = REPO_ROOT / "e2e" / "artifacts"

VARIANTS = (
    "cnpg",
    "zalando",
    "percona",
    "stackgres",
)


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


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    """Параметры одного прогона.

    Значения по умолчанию рассчитаны на стенд из шести узлов 4 vCPU / 32 ГБ.
    RPO-писатель держит постоянное соединение на поток, поэтому 16 потоков
    дают на порядки больше коммитов, чем 4–7 в секунду при подключении на
    каждый INSERT, и окно асинхронной репликации становится измеримым.
    Нагрузочный профиль pgbench запускается отдельно (`run.py load`) и
    рассчитан на один вариант за прогон: четыре варианта одновременно делят
    CPU и искажают сравнение. Профиль идёт по двум путям — напрямую в сервис
    primary и через pgBouncer: второй показывает потолок пулера, который на
    session-режиме упирается в число серверных соединений.
    """

    namespace: str = "postgresql-lab"
    variants: tuple[str, ...] = VARIANTS
    # RPO-писатель: постоянные соединения, каждый поток держит один INSERT в
    # полёте. Это на порядки быстрее подключения на каждый INSERT, поэтому
    # окно асинхронной репликации становится измеримым.
    threads: int = 16
    payload_bytes: int = 1024
    warmup_seconds: float = 15.0
    write_seconds: float = 180.0
    # Нагрузочный профиль pgbench: TPS и перцентили задержки. clients/jobs
    # относятся к одному генератору; E2E_LOAD_GENERATORS=0 — по генератору
    # на каждый узел без primary. 48 клиентов на генератор при пяти узлах без
    # primary дают 240 соединений: это больше прежних 160 и всё ещё помещается
    # в max_connections = 400 прямого пути и в пул 270 серверных соединений.
    load_clients: int = 48
    load_jobs: int = 12
    load_seconds: float = 600.0
    load_payload_bytes: int = 4096
    load_generators: int = 0
    # Пути нагрузки: service — прямой сервис primary, pooler — через пулер.
    # Пулером может быть родной pgBouncer оператора или внешняя реализация,
    # поставленная флагом --pooler. У StackGres пулер это sidecar, и оба пути
    # совпадают: второй пропускается.
    load_paths: tuple[str, ...] = ("service", "pooler")
    # Внешний пулер вместо родного (poolers/README.md). Пустой — родной.
    pooler: str = ""
    # Три реплики — столько же, сколько подов с данными в варианте.
    pooler_replicas: int = 3
    # synchronous_commit клиентской сессии для сравнения режимов (issue #65).
    # Пустая строка — дефолт кластера (обычно on).
    load_sync_commit: str = ""
    # Сколько ждать COMMIT при проверке понижения synchronous_commit (#66).
    # Достаточно, чтобы отличить «commit не проходит» от «commit медленный».
    sync_commit_block_seconds: float = 6.0
    failover_timeout: float = 180.0
    recovery_timeout: float = 300.0
    drain_timeout: float = 120.0
    ready_timeout: float = 600.0
    # Бэкап и восстановление: базовый бэкап 20-гигабайтного PVC и PITR в
    # новый кластер укладываются в полчаса, но на холодном образе плагина
    # дольше. Таймауты раздельные, чтобы ожидание бэкапа не съедало лимит
    # восстановления.
    backup_timeout: float = 1800.0
    restore_timeout: float = 1800.0
    # Плагин CloudNativePG выбирается флагом: Barman Cloud и WAL-G — два
    # разных CNPG-I плагина, одновременно они на одном кластере не живут.
    cnpg_plugin: str = "barman"
    report_dir: Path = field(default_factory=lambda: ARTIFACTS_DIR)
    run_id: str = ""
    destructive: bool = False
    auto_install: bool = False
    cluster_name: str = "postgres-pooler-e2e"
    kubeconfig: str | None = None
    yc_profile: str | None = None

    @classmethod
    def from_env(cls) -> "Config":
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
        cnpg_plugin = os.environ.get("E2E_CNPG_PLUGIN", cls.cnpg_plugin)
        if cnpg_plugin not in {"barman", "walg"}:
            raise ValueError(
                f"неизвестный плагин CloudNativePG: {cnpg_plugin} "
                "(ожидался barman или walg)"
            )
        return cls(
            namespace=os.environ.get("E2E_NAMESPACE", cls.namespace),
            variants=variants,
            threads=_env_int("E2E_THREADS", cls.threads),
            payload_bytes=_env_int("E2E_PAYLOAD_BYTES", cls.payload_bytes),
            warmup_seconds=_env_float("E2E_WARMUP_SECONDS", cls.warmup_seconds),
            write_seconds=_env_float("E2E_WRITE_SECONDS", cls.write_seconds),
            load_clients=_env_int("E2E_LOAD_CLIENTS", cls.load_clients),
            load_jobs=_env_int("E2E_LOAD_JOBS", cls.load_jobs),
            load_seconds=_env_float("E2E_LOAD_SECONDS", cls.load_seconds),
            load_payload_bytes=_env_int(
                "E2E_LOAD_PAYLOAD_BYTES", cls.load_payload_bytes
            ),
            load_generators=_env_int("E2E_LOAD_GENERATORS", cls.load_generators),
            load_paths=load_paths,
            pooler=os.environ.get("E2E_POOLER", cls.pooler),
            pooler_replicas=_env_int("E2E_POOLER_REPLICAS", cls.pooler_replicas),
            load_sync_commit=os.environ.get("E2E_LOAD_SYNC_COMMIT", cls.load_sync_commit),
            sync_commit_block_seconds=_env_float(
                "E2E_SYNC_COMMIT_BLOCK_SECONDS", cls.sync_commit_block_seconds
            ),
            failover_timeout=_env_float("E2E_FAILOVER_TIMEOUT", cls.failover_timeout),
            recovery_timeout=_env_float("E2E_RECOVERY_TIMEOUT", cls.recovery_timeout),
            drain_timeout=_env_float("E2E_DRAIN_TIMEOUT", cls.drain_timeout),
            ready_timeout=_env_float("E2E_READY_TIMEOUT", cls.ready_timeout),
            backup_timeout=_env_float("E2E_BACKUP_TIMEOUT", cls.backup_timeout),
            restore_timeout=_env_float("E2E_RESTORE_TIMEOUT", cls.restore_timeout),
            cnpg_plugin=cnpg_plugin,
            report_dir=Path(os.environ.get("E2E_REPORT_DIR", ARTIFACTS_DIR)),
            run_id=os.environ.get("E2E_RUN_ID", ""),
            destructive=_env_bool("E2E_DESTRUCTIVE", False),
            auto_install=_env_bool("E2E_AUTO_INSTALL", False),
            cluster_name=os.environ.get("E2E_CLUSTER_NAME", cls.cluster_name),
            kubeconfig=os.environ.get("KUBECONFIG"),
            yc_profile=os.environ.get("YC_PROFILE"),
        )

    def with_variants(self, variants: tuple[str, ...]) -> "Config":
        return type(self)(**{**self.__dict__, "variants": variants})
