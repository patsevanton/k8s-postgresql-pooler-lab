"""Бэкап в Object Storage и восстановление в новый кластер.

Сценарий проверяет полный цикл: снять бэкап, изменить данные, восстановить
на момент сразу после бэкапа и убедиться, что маркер вернулся, а изменение
после точки восстановления — нет.

Бэкапы кладутся в S3-совместимый Object Storage. Параметры бакета и ключ
берутся из ConfigMap и Secret `pg-backup-s3`
(operators/backup/s3-configmap.example.yaml и s3-secret.example.yaml), поэтому
базовая установка (`run.py install`) от S3 не зависит: без этих объектов
падает только `run.py backup` с понятным сообщением.

Манифесты и патчи операторов лежат в `operators/*/backup*`. Базовые CR
(`postgres-cluster.yaml`) сценарий не меняет: он накладывает merge-патч на
живой объект и в finally возвращает исходное поддерево `spec`. Файлы патчей
хранятся в JSON, потому что e2e — stdlib-only и не умеет разбирать YAML;
полные манифесты применяются как текст после подстановки `${S3_*}`.

Живой прогон этого сценария в репозитории не выполнялся: для него нужен
бакет и статический ключ. Замеров RTO/RPO сценарий не делает.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any

from lab.cluster import Kubectl, KubectlError
from lab.config import Config, REPO_ROOT

CONFIGMAP_NAME = "pg-backup-s3"
SECRET_NAME = "pg-backup-s3"

# Монитор восстановления: строка id=1 пишется до бэкапа, id=2 — после
# точки восстановления. После PITR первая должна вернуться, второй быть не
# должно.
PROBE_SCHEMA = "e2e"
PROBE_TABLE = "e2e.backup_probe"

CERT_MANAGER_MANIFEST = (
    "https://github.com/cert-manager/cert-manager/releases/download/"
    "v1.18.2/cert-manager.yaml"
)

# Плагины CloudNativePG. Оба требуют cert-manager и живут в namespace
# оператора; `crd` — признак того, что плагин уже стоит.
CNPG_PLUGINS: dict[str, dict[str, str]] = {
    "barman": {
        "crd": "objectstores.barmancloud.cnpg.io",
        "deployment": "barman-cloud",
        "manifest": (
            "https://github.com/cloudnative-pg/plugin-barman-cloud/releases/"
            "download/v0.16.0/manifest.yaml"
        ),
        "store": "operators/cnpg/backup-barman.yaml",
        "patch": "operators/cnpg/backup-enable-barman.patch.json",
        "restore": "operators/cnpg/backup-restore-barman.yaml",
        "name": "barman-cloud.cloudnative-pg.io",
    },
    "walg": {
        "crd": "backupconfigs.cnpg-extensions.yandex.cloud",
        "deployment": "cnpg-plugin-wal-g-controller-manager",
        "manifest": (
            "https://raw.githubusercontent.com/wal-g/cnpg-plugin-wal-g/"
            "v0.3.2/dist/install.yaml"
        ),
        "store": "operators/cnpg/backup-walg.yaml",
        "patch": "operators/cnpg/backup-enable-walg.patch.json",
        "restore": "operators/cnpg/backup-restore-walg.yaml",
        "name": "cnpg-extensions.yandex.cloud",
    },
}

RESTORE_NAMES = {
    "cnpg": ("cluster", "cnpg-restore"),
    "zalando": ("postgresql", "zalando-restore"),
    "percona": ("perconapgcluster", "percona-restore"),
    "stackgres": ("sgcluster", "stackgres-restore"),
}

RESTORE_CONTAINERS = {
    "cnpg": "postgres",
    "zalando": "postgres",
    "percona": "database",
    "stackgres": "postgres-util",
}


class BackupError(RuntimeError):
    """Бэкап или восстановление не сошлись; текст уходит в отчёт."""


@dataclass(frozen=True)
class S3Settings:
    endpoint: str
    bucket: str
    region: str
    prefix: str
    access_key: str
    secret_key: str

    @classmethod
    def from_kubectl(cls, kubectl: Kubectl) -> S3Settings:
        try:
            configmap = kubectl.get("configmap", CONFIGMAP_NAME)
        except KubectlError as exc:
            raise BackupError(
                f"нет ConfigMap {CONFIGMAP_NAME}: создайте "
                "operators/backup/s3-configmap.yaml из примера и примените его"
            ) from exc
        data = configmap.raw.get("data") or {}
        missing = [
            key
            for key in ("S3_ENDPOINT", "S3_BUCKET", "S3_REGION", "S3_PREFIX")
            if not data.get(key)
        ]
        if missing:
            raise BackupError(
                f"в ConfigMap {CONFIGMAP_NAME} нет ключей: {', '.join(missing)}"
            )
        try:
            access_key = kubectl.secret_value(SECRET_NAME, "AWS_ACCESS_KEY_ID")
            secret_key = kubectl.secret_value(SECRET_NAME, "AWS_SECRET_ACCESS_KEY")
        except KubectlError as exc:
            raise BackupError(
                f"нет Secret {SECRET_NAME} с ключами AWS_ACCESS_KEY_ID и "
                "AWS_SECRET_ACCESS_KEY: создайте operators/backup/s3-secret.yaml"
            ) from exc
        return cls(
            endpoint=data["S3_ENDPOINT"],
            bucket=data["S3_BUCKET"],
            region=data["S3_REGION"],
            prefix=data["S3_PREFIX"],
            access_key=access_key,
            secret_key=secret_key,
        )

    def template_values(self) -> dict[str, str]:
        return {
            "S3_ENDPOINT": self.endpoint,
            "S3_BUCKET": self.bucket,
            "S3_REGION": self.region,
            "S3_PREFIX": self.prefix,
            "S3_ACCESS_KEY": self.access_key,
            "S3_SECRET_KEY": self.secret_key,
        }

    def public(self) -> dict[str, str]:
        """Что можно писать в отчёт: без ключей доступа."""

        return {
            "endpoint": self.endpoint,
            "bucket": self.bucket,
            "region": self.region,
            "prefix": self.prefix,
        }


def render_text(text: str, values: dict[str, str]) -> str:
    """Подставляет только `${ИМЯ}`.

    В комментариях манифестов встречаются `${S3_*}` и `$(terraform ...)`:
    `string.Template` на них падает, а комментарии всё равно не нужны
    kubectl, поэтому подставляем по регулярке и оставляем остальное как есть.
    """

    def substitute(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in values:
            raise BackupError(f"в шаблоне нет значения для {key}")
        return values[key]

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", substitute, text)


def render_file(relative: str, values: dict[str, str]) -> str:
    path = REPO_ROOT / relative
    return render_text(path.read_text(encoding="utf-8"), values)


def _crd_exists(kubectl: Kubectl, name: str) -> bool:
    completed = kubectl.run(
        ["get", "customresourcedefinition", name], check=False, timeout=20
    )
    return completed.returncode == 0


def psql_pod(
    kubectl: Kubectl,
    pod: str,
    container: str,
    sql: str,
    *,
    database: str = "postgres",
    timeout: float = 60,
) -> str:
    """SQL через локальный сокет: psql в поде идёт суперпользователем."""

    return kubectl.exec(
        pod,
        [
            "psql",
            "-X",
            "-q",
            "-A",
            "-t",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "postgres",
            "-d",
            database,
            "-c",
            sql,
        ],
        container=container,
        timeout=timeout,
    )


def _revert_value(original: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Merge-патч, возвращающий ровно те ключи, которые менял patch.

    Просто отправить исходный spec нельзя: merge-патч не удаляет ключи,
    которых нет в теле. Поэтому для каждого изменённого ключа берём исходное
    значение, а если ключа не было — null, который merge-патч трактует как
    удаление.
    """

    result: dict[str, Any] = {}
    for key, value in patch.items():
        current = original.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            nested = _revert_value(current, value)
            if nested:
                result[key] = nested
        elif key in original:
            result[key] = current
        else:
            result[key] = None
    return result


@dataclass
class ClusterPatch:
    kubectl: Kubectl
    kind: str
    name: str
    original_spec: dict[str, Any]
    applied_spec: dict[str, Any]

    def revert(self) -> None:
        body = _revert_value(self.original_spec, self.applied_spec)
        if not body:
            return
        self.kubectl.run(
            [
                "patch",
                self.kind,
                self.name,
                "--type=merge",
                "-p",
                json.dumps({"spec": body}, ensure_ascii=False),
            ],
            timeout=180,
        )


class BackupScenario:
    """Один прогон бэкапа и восстановления для одного варианта."""

    def __init__(self, variant, config: Config):
        self.variant = variant
        self.config = config
        self.kubectl: Kubectl = variant.kubectl
        self.settings = S3Settings.from_kubectl(self.kubectl)
        self.values = self.settings.template_values()
        self.database = variant.database
        self.container = RESTORE_CONTAINERS[variant.name]
        self.marker = ""
        self.metrics: dict[str, Any] = {
            "operator": variant.name,
            "s3": self.settings.public(),
        }
        self.invariants: dict[str, bool] = {
            "backup_created": False,
            "data_changed": False,
            "wal_archived": False,
            "restored": False,
            "marker_present": False,
            "change_absent": False,
        }
        self._manifests: list[str] = []
        self._patches: list[ClusterPatch] = []
        self._backup_kind = ""
        self._backup_name = ""
        self._restore_kind = ""
        self._restore_name = ""

    # -- сценарий --------------------------------------------------------

    def run(self) -> tuple[dict[str, Any], dict[str, bool], str]:
        started = time.monotonic()
        error = ""
        try:
            self._prepare_marker()
            self._enable_backup()
            self._take_backup()
            target = self._read_clock()
            self.metrics["restore_target_time"] = target
            self._change_data()
            self._wait_wal_archived()
            self.invariants["wal_archived"] = True
            restore_started = time.monotonic()
            self._restore(target)
            self._verify_restore()
            self.metrics["restore_s"] = round(
                time.monotonic() - restore_started, 1
            )
        except (BackupError, KubectlError, TimeoutError) as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            self.metrics["elapsed_s"] = round(time.monotonic() - started, 1)
            try:
                self._cleanup()
            except Exception as exc:  # noqa: BLE001 - чистка не должна съедать итог
                self.metrics.setdefault("cleanup_errors", []).append(str(exc)[:300])
        return self.metrics, self.invariants, error

    # -- данные ----------------------------------------------------------

    def _suffix(self) -> str:
        return time.strftime("%Y%m%d%H%M%S", time.gmtime())

    def _prepare_marker(self) -> None:
        self.marker = f"backup-{self._suffix()}-{int(time.time() * 1000) % 1000:03d}"
        self.variant.psql(
            f"CREATE SCHEMA IF NOT EXISTS {PROBE_SCHEMA}", database=self.database
        )
        self.variant.psql(
            f"CREATE TABLE IF NOT EXISTS {PROBE_TABLE} "
            "(id integer primary key, value text not null, "
            "ts timestamptz not null default clock_timestamp())",
            database=self.database,
        )
        self.variant.psql(f"TRUNCATE {PROBE_TABLE}", database=self.database)
        self.variant.psql(
            f"INSERT INTO {PROBE_TABLE}(id, value) VALUES (1, '{self.marker}')",
            database=self.database,
        )
        self.metrics["marker"] = self.marker

    def _change_data(self) -> None:
        self.variant.psql(
            f"INSERT INTO {PROBE_TABLE}(id, value) VALUES (2, 'after-backup')",
            database=self.database,
        )
        self.invariants["data_changed"] = True

    def _read_clock(self) -> str:
        """Время сервера сразу после бэкапа — точка восстановления.

        Микросекунды обязательны: при точности до секунды `to_char` округляет
        вниз, и точка восстановления может оказаться раньше момента, когда
        закончился базовый бэкап. С микросекундами цель гарантированно позже
        бэкапа, а INSERT контрольной строки после неё — позже цели.
        """

        return self.variant.psql(
            "SELECT to_char(now() at time zone 'utc', 'YYYY-MM-DD HH24:MI:SS.US')",
            database=self.database,
        ).strip()

    def _archiver_state(self) -> dict[str, Any]:
        raw = self.variant.psql(
            "SELECT CAST(json_build_object("
            "'archived', extract(epoch from last_archived_time), "
            "'failed', extract(epoch from last_failed_time), "
            "'wal', last_archived_wal, "
            "'error', last_archiver_error) AS text) "
            "FROM pg_stat_archiver",
            database=self.database,
        ).strip()
        return json.loads(raw) if raw else {}

    def _wait_wal_archived(self) -> None:
        # Ждём именно тот сегмент, в который попало изменение, а не «любую
        # новую архивацию»: случайно заархивированный соседний сегмент иначе
        # закроет ожидание раньше, чем контрольная запись попадёт в хранилище.
        segment = self.variant.psql(
            "SELECT pg_walfile_name(pg_current_wal_lsn())",
            database=self.database,
        ).strip()
        before = self._archiver_state()
        failed_before = float(before.get("failed") or 0)
        self.variant.psql("SELECT pg_switch_wal()", database=self.database)

        def archived() -> dict[str, Any] | None:
            state = self._archiver_state()
            wal = str(state.get("wal") or "")
            if wal and wal >= segment:
                return state
            failed_now = float(state.get("failed") or 0)
            if failed_now > failed_before:
                raise BackupError(
                    "WAL не архивируется: "
                    + str(state.get("error") or "pg_stat_archiver не дал ошибки")
                )
            return None

        state = self.kubectl.wait_for(
            archived,
            timeout=self.config.backup_timeout,
            interval=3,
            description=f"{self.variant.name}: WAL после изменения заархивирован",
        )
        self.metrics["last_archived_wal"] = state.get("wal")

    # -- подготовка оператора --------------------------------------------

    def _enable_backup(self) -> None:
        if self.variant.name == "cnpg":
            self._enable_cnpg()
        elif self.variant.name == "zalando":
            self._enable_zalando()
        elif self.variant.name == "percona":
            self._enable_percona()
        elif self.variant.name == "stackgres":
            self._enable_stackgres()
        else:
            raise BackupError(f"нет драйвера бэкапа для {self.variant.name}")

    def _enable_cnpg(self) -> None:
        info = CNPG_PLUGINS[self.config.cnpg_plugin]
        self.metrics["cnpg_plugin"] = self.config.cnpg_plugin
        self._ensure_cnpg_plugin(info)
        self._apply(render_file(info["store"], self.values))
        self._patch("cluster", self.variant.name, info["patch"])
        self.variant.wait_ready()

    def _ensure_cnpg_plugin(self, info: dict[str, str]) -> None:
        if _crd_exists(self.kubectl, info["crd"]):
            return
        self._ensure_cert_manager()
        self.kubectl.run(["apply", "-f", info["manifest"]], timeout=900)
        self._wait_crd(info["crd"])
        self.kubectl.run(
            [
                "rollout",
                "status",
                f"deployment/{info['deployment']}",
                "-n",
                "cnpg-system",
                "--timeout=300s",
            ],
            timeout=330,
        )

    def _ensure_cert_manager(self) -> None:
        if _crd_exists(self.kubectl, "certificates.cert-manager.io"):
            return
        self.kubectl.run(["apply", "-f", CERT_MANAGER_MANIFEST], timeout=900)
        for crd in (
            "certificates.cert-manager.io",
            "issuers.cert-manager.io",
            "clusterissuers.cert-manager.io",
        ):
            self._wait_crd(crd)
        for deployment in (
            "cert-manager",
            "cert-manager-cainjector",
            "cert-manager-webhook",
        ):
            self.kubectl.run(
                [
                    "rollout",
                    "status",
                    f"deployment/{deployment}",
                    "-n",
                    "cert-manager",
                    "--timeout=300s",
                ],
                timeout=330,
            )

    def _enable_zalando(self) -> None:
        self._patch(
            "postgresql",
            self.variant.name,
            "operators/zalando/backup-walg.patch.json",
        )
        self.variant.wait_ready()

    def _enable_percona(self) -> None:
        self._apply(
            render_file(
                "operators/percona/backup-pgbackrest-secret.example.yaml", self.values
            )
        )
        self._patch(
            "perconapgcluster",
            self.variant.name,
            "operators/percona/backup-pgbackrest.patch.json",
        )
        self.variant.wait_ready()

    def _enable_stackgres(self) -> None:
        self._apply(render_file("operators/stackgres/object-storage.yaml", self.values))
        # SGObjectStorage регистрируется раньше, чем его увидит SGCluster:
        # без паузы патч может уйти до готовности вебхука.
        self.kubectl.wait_for(
            lambda: _resource_exists(self.kubectl, "sgobjectstorage", "stackgres-s3"),
            timeout=120,
            interval=2,
            description="SGObjectStorage stackgres-s3",
        )
        self._patch(
            "sgcluster",
            self.variant.name,
            "operators/stackgres/backup-cluster.patch.json",
        )
        self.variant.wait_ready()

    # -- бэкап -----------------------------------------------------------

    def _take_backup(self) -> None:
        started = time.monotonic()
        if self.variant.name == "cnpg":
            self._backup_cnpg()
        elif self.variant.name == "zalando":
            self._backup_zalando()
        elif self.variant.name == "percona":
            self._backup_percona()
        elif self.variant.name == "stackgres":
            self._backup_stackgres()
        self.metrics["backup_s"] = round(time.monotonic() - started, 1)
        self.invariants["backup_created"] = True

    def _backup_cnpg(self) -> None:
        info = CNPG_PLUGINS[self.config.cnpg_plugin]
        name = f"cnpg-backup-{self._suffix()}"
        manifest = {
            "apiVersion": "postgresql.cnpg.io/v1",
            "kind": "Backup",
            "metadata": {
                "name": name,
                "namespace": self.kubectl.namespace,
                "labels": {"app.kubernetes.io/component": "backup-restore"},
            },
            "spec": {
                "cluster": {"name": self.variant.name},
                "method": "plugin",
                "pluginConfiguration": {"name": info["name"]},
            },
        }
        self.kubectl.apply(manifest)
        self._backup_kind = "backup"
        self._backup_name = name
        phase = self.kubectl.wait_for(
            lambda: self._cnpg_backup_phase(name),
            timeout=self.config.backup_timeout,
            interval=5,
            description=f"{self.variant.name}: Backup {name}",
        )
        self.metrics["backup"] = {"kind": "Backup", "name": name, "phase": phase}

    def _cnpg_backup_phase(self, name: str) -> str | None:
        try:
            backup = self.kubectl.get("backup", name)
        except KubectlError:
            return None
        phase = str((backup.raw.get("status") or {}).get("phase") or "")
        if phase in {"failed", "walArchivingFailing", "invalid backup definition"}:
            raise BackupError(f"Backup {name} в состоянии {phase}")
        return phase if phase == "completed" else None

    def _backup_zalando(self) -> None:
        pod = self.variant.primary_pod()
        output = self.kubectl.exec(
            pod,
            [
                "bash",
                "-lc",
                'envdir /run/etc/wal-e.d/env /scripts/postgres_backup.sh "$PGDATA"',
            ],
            container=self.variant.container,
            timeout=self.config.backup_timeout,
        )
        listing = self.kubectl.exec(
            pod,
            ["bash", "-lc", "envdir /run/etc/wal-e.d/env wal-g backup-list"],
            container=self.variant.container,
            timeout=120,
        )
        backups = [line for line in listing.splitlines() if line.strip()]
        if not backups:
            raise BackupError("wal-g backup-list не показал ни одного бэкапа")
        self._backup_kind = "wal-g"
        self._backup_name = ""
        self.metrics["backup"] = {
            "kind": "wal-g backup-push",
            "backups": len(backups),
            "output": output[-400:],
        }

    def _backup_percona(self) -> None:
        name = f"percona-backup-{self._suffix()}"
        manifest = {
            "apiVersion": "pgv2.percona.com/v2",
            "kind": "PerconaPGBackup",
            "metadata": {
                "name": name,
                "namespace": self.kubectl.namespace,
                "labels": {"app.kubernetes.io/component": "backup-restore"},
            },
            "spec": {"pgCluster": self.variant.name, "repoName": "repo1"},
        }
        self.kubectl.apply(manifest)
        self._backup_kind = "perconapgbackup"
        self._backup_name = name
        state = self.kubectl.wait_for(
            lambda: self._percona_backup_state(name),
            timeout=self.config.backup_timeout,
            interval=5,
            description=f"{self.variant.name}: PerconaPGBackup {name}",
        )
        self.metrics["backup"] = {"kind": "PerconaPGBackup", "name": name, "state": state}

    def _percona_backup_state(self, name: str) -> str | None:
        try:
            backup = self.kubectl.get("perconapgbackup", name)
        except KubectlError:
            return None
        state = str((backup.raw.get("status") or {}).get("state") or "")
        if state in {"Failed", "Dismissed"}:
            raise BackupError(f"PerconaPGBackup {name} в состоянии {state}")
        return state if state == "Succeeded" else None

    def _backup_stackgres(self) -> None:
        name = f"stackgres-backup-{self._suffix()}"
        manifest = {
            "apiVersion": "stackgres.io/v1",
            "kind": "SGBackup",
            "metadata": {
                "name": name,
                "namespace": self.kubectl.namespace,
                "labels": {"app.kubernetes.io/component": "backup-restore"},
            },
            "spec": {"sgCluster": self.variant.name, "managedLifecycle": True},
        }
        self.kubectl.apply(manifest)
        self._backup_kind = "sgbackup"
        self._backup_name = name
        status = self.kubectl.wait_for(
            lambda: self._stackgres_backup_status(name),
            timeout=self.config.backup_timeout,
            interval=5,
            description=f"{self.variant.name}: SGBackup {name}",
        )
        self.metrics["backup"] = {"kind": "SGBackup", "name": name, "status": status}

    def _stackgres_backup_status(self, name: str) -> str | None:
        try:
            backup = self.kubectl.get("sgbackup", name)
        except KubectlError:
            return None
        status = str(
            ((backup.raw.get("status") or {}).get("process") or {}).get("status") or ""
        )
        if status.lower().startswith("failed"):
            raise BackupError(f"SGBackup {name} в состоянии {status}")
        return status if status.lower() == "completed" else None

    # -- восстановление --------------------------------------------------

    def _restore(self, target: str) -> None:
        kind, name = RESTORE_NAMES[self.variant.name]
        self._delete_resource(kind, name)
        relative = {
            "cnpg": CNPG_PLUGINS[self.config.cnpg_plugin]["restore"],
            "zalando": "operators/zalando/backup-restore.yaml",
            "percona": "operators/percona/backup-restore.yaml",
            "stackgres": "operators/stackgres/backup-restore.yaml",
        }[self.variant.name]
        values = {
            **self.values,
            "RESTORE_TARGET_TIME": self._format_target(target),
            "BACKUP_NAME": self._backup_name,
        }
        self._restore_kind = kind
        self._restore_name = name
        self._apply(render_file(relative, values), timeout=600)
        self.metrics["restore"] = {
            "kind": kind,
            "name": name,
            "target_time": values["RESTORE_TARGET_TIME"],
        }

    def _format_target(self, target: str) -> str:
        if self.variant.name in {"cnpg", "percona"}:
            # pgBackRest и CNPG понимают формат PostgreSQL:
            # `YYYY-MM-DD HH:MM:SS+00`.
            return f"{target}+00"
        if self.variant.name == "zalando":
            # Zalando проверяет RFC3339 со смещением, `Z` не подходит.
            return target.replace(" ", "T") + "+00:00"
        # StackGres: ISO 8601 UTC.
        return target.replace(" ", "T") + "Z"

    def _restore_primary(self) -> str | None:
        if self.variant.name == "cnpg":
            return self._cnpg_restore_primary()
        if self.variant.name == "zalando":
            return self._restore_pod_by_selector(
                "application=spilo,cluster-name=zalando-restore,"
                "spilo-role=master"
            )
        if self.variant.name == "percona":
            return self._restore_pod_by_selector(
                "postgres-operator.crunchydata.com/cluster=percona-restore,"
                "postgres-operator.crunchydata.com/role=primary"
            )
        return self._stackgres_restore_primary()

    def _cnpg_restore_primary(self) -> str | None:
        try:
            cluster = self.kubectl.get("cluster", self._restore_name)
        except KubectlError:
            return None
        status = cluster.raw.get("status") or {}
        if int(status.get("readyInstances") or 0) < 1:
            return None
        return status.get("currentPrimary") or None

    def _restore_pod_by_selector(self, selector: str) -> str | None:
        try:
            pods = self.kubectl.pods(selector=selector)
        except KubectlError:
            return None
        if len(pods) != 1:
            return None
        return pods[0].name

    def _stackgres_restore_primary(self) -> str | None:
        for role in ("primary", "master"):
            pod = self._restore_pod_by_selector(
                "app=StackGresCluster,"
                "stackgres.io/cluster-name=stackgres-restore,"
                f"role={role}"
            )
            if pod:
                return pod
        return None

    def _verify_restore(self) -> None:
        marker = self._wait_restore_query(
            f"SELECT coalesce((SELECT value FROM {PROBE_TABLE} WHERE id = 1), '')"
        )
        after = self._wait_restore_query(
            f"SELECT count(*) FROM {PROBE_TABLE} WHERE id = 2"
        )
        self.invariants["restored"] = True
        self.invariants["marker_present"] = marker.strip() == self.marker
        self.invariants["change_absent"] = after.strip() == "0"
        self.metrics["restored"] = {
            "marker": marker.strip(),
            "after_backup_rows": after.strip(),
        }

    def _wait_restore_query(self, sql: str) -> str:
        def query() -> str | None:
            pod = self._restore_primary()
            if pod is None or not self.kubectl.pod_is_ready(pod):
                return None
            try:
                return psql_pod(
                    self.kubectl,
                    pod,
                    self.container,
                    sql,
                    database=self.database,
                    timeout=30,
                )
            except (KubectlError, TimeoutError):
                return None

        return self.kubectl.wait_for(
            query,
            timeout=self.config.restore_timeout,
            interval=5,
            description=f"{self.variant.name}: восстановленный кластер отвечает",
        )

    # -- kubectl ---------------------------------------------------------

    def _apply(self, text: str, timeout: float = 300) -> None:
        self.kubectl.run(["apply", "-f", "-"], input_text=text, timeout=timeout)
        self._manifests.append(text)

    def _patch(self, kind: str, name: str, relative: str) -> ClusterPatch:
        resource = self.kubectl.get(kind, name)
        original = json.loads(json.dumps(resource.raw.get("spec") or {}))
        body = json.loads(render_file(relative, self.values))
        self.kubectl.run(
            [
                "patch",
                kind,
                name,
                "--type=merge",
                "-p",
                json.dumps(body, ensure_ascii=False),
            ],
            timeout=180,
        )
        patch = ClusterPatch(
            kubectl=self.kubectl,
            kind=kind,
            name=name,
            original_spec=original,
            applied_spec=body.get("spec") or {},
        )
        self._patches.append(patch)
        return patch

    def _wait_crd(self, name: str) -> None:
        self.kubectl.wait_for(
            lambda: _crd_exists(self.kubectl, name),
            timeout=300,
            interval=3,
            description=f"CRD {name}",
        )

    def _delete_resource(self, kind: str, name: str) -> None:
        if not _resource_exists(self.kubectl, kind, name):
            return
        self.kubectl.run(
            ["delete", kind, name, "--ignore-not-found", "--wait=false"],
            timeout=120,
        )
        self.kubectl.wait_for(
            lambda: not _resource_exists(self.kubectl, kind, name),
            timeout=300,
            interval=3,
            description=f"удаление {kind}/{name}",
        )

    def _cleanup(self) -> None:
        # Сначала снимаем патчи: иначе оператор продолжит создавать бэкапы по
        # расписанию уже после удаления хранилища.
        for patch in reversed(self._patches):
            try:
                patch.revert()
            except (KubectlError, TimeoutError) as exc:
                self.metrics.setdefault("cleanup_errors", []).append(str(exc)[:300])
        # Восстановленный кластер удаляем до хранилища и Secret: пока он жив,
        # оператор продолжает обращаться к объектам, которые мы убираем.
        if self._restore_kind:
            try:
                self._delete_resource(self._restore_kind, self._restore_name)
            except (KubectlError, TimeoutError) as exc:
                self.metrics.setdefault("cleanup_errors", []).append(str(exc)[:300])
        # CR бэкапа — до SGObjectStorage: у StackGres managedLifecycle удаляет
        # данные из хранилища и без него не отработает.
        if self._backup_kind:
            try:
                self.kubectl.run(
                    [
                        "delete",
                        self._backup_kind,
                        self._backup_name,
                        "--ignore-not-found",
                        "--wait=false",
                    ],
                    timeout=120,
                )
            except (KubectlError, TimeoutError) as exc:
                self.metrics.setdefault("cleanup_errors", []).append(str(exc)[:300])
        for text in reversed(self._manifests):
            try:
                self.kubectl.run(
                    ["delete", "-f", "-", "--ignore-not-found", "--wait=false"],
                    input_text=text,
                    timeout=180,
                )
            except (KubectlError, TimeoutError) as exc:
                self.metrics.setdefault("cleanup_errors", []).append(str(exc)[:300])


def _resource_exists(kubectl: Kubectl, kind: str, name: str) -> bool:
    return kubectl.run(["get", kind, name], check=False, timeout=20).returncode == 0
