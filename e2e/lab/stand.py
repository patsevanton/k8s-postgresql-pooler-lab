"""Жизненный цикл эфемерного стенда: terraform, yc, уборка дисков."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from lab.config import REPO_ROOT

TERRAFORM_DIR = REPO_ROOT / "terraform"


class StandError(RuntimeError):
    pass


def assert_owned(cluster_name: str, suffix: str = "-e2e") -> None:
    """Разрушительные сценарии запускаются только на стенде, который наш.

    Имя кластера задаёт человек в terraform.tfvars; суффикс -e2e — обещание,
    что стенд одноразовый. Без него прогон отказывается стартовать, чтобы
    случайно не уронить чужой кластер.
    """

    if not cluster_name.endswith(suffix):
        raise StandError(
            f"кластер {cluster_name!r} не заканчивается на {suffix!r}: "
            "разрушительные сценарии разрешены только на одноразовом стенде"
        )


def is_orphan_disk(disk: dict[str, Any]) -> bool:
    """Диск, оставшийся после destroy: нет ВМ и имя из CSI-провижинера."""

    name = disk.get("name") or ""
    instance_ids = disk.get("instance_ids") or disk.get("instanceIds") or []
    return not instance_ids and name.startswith("k8s-csi-")


def _run(
    command: Sequence[str],
    *,
    cwd: Path | None = None,
    input_text: str | None = None,
    timeout: float = 3600,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    try:
        completed = subprocess.run(
            list(command),
            cwd=str(cwd) if cwd else None,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise StandError(f"{' '.join(command)}: timeout {timeout}s") from exc
    if check and completed.returncode != 0:
        raise StandError(
            f"{' '.join(command)} завершился с кодом {completed.returncode}: "
            f"{completed.stderr.strip() or completed.stdout.strip()}"
        )
    return completed


@dataclass
class Stand:
    cluster_name: str = "postgres-pooler-e2e"
    terraform_dir: Path = TERRAFORM_DIR
    yc_profile: str | None = None

    def __post_init__(self) -> None:
        self._yc = ["yc"]
        if self.yc_profile:
            self._yc.extend(["--profile", self.yc_profile])

    # -- terraform -------------------------------------------------------

    def create(
        self,
        *,
        node_count: int | None = None,
        node_zones: Sequence[str] | None = None,
    ) -> None:
        assert_owned(self.cluster_name)
        command = [
            "terraform",
            f"-chdir={self.terraform_dir}",
            "apply",
            "-auto-approve",
            f"-var=cluster_name={self.cluster_name}",
        ]
        if node_count is not None:
            command.append(f"-var=node_count={node_count}")
        if node_zones:
            command.append(f"-var=node_zones=[{','.join(node_zones)}]")
        _run(command, timeout=3600)

    def destroy(self) -> None:
        _run(
            [
                "terraform",
                f"-chdir={self.terraform_dir}",
                "destroy",
                "-auto-approve",
                f"-var=cluster_name={self.cluster_name}",
            ],
            timeout=3600,
        )

    def get_credentials(self) -> None:
        cluster_id = _run(
            [
                "terraform",
                f"-chdir={self.terraform_dir}",
                "output",
                "-raw",
                "cluster_id",
            ]
        ).stdout.strip()
        if not cluster_id:
            raise StandError("terraform output cluster_id пуст")
        _run(
            [
                "yc",
                "managed-kubernetes",
                "cluster",
                "get-credentials",
                "--id",
                cluster_id,
                "--external",
                "--force",
            ]
        )

    # -- yc --------------------------------------------------------------

    def node_stop(self, instance_id: str) -> None:
        _run([*self._yc, "compute", "instance", "stop", "--id", instance_id], timeout=600)

    def node_start(self, instance_id: str) -> None:
        _run([*self._yc, "compute", "instance", "start", "--id", instance_id], timeout=600)

    def node_status(self, instance_id: str) -> str:
        raw = _run(
            [*self._yc, "compute", "instance", "get", "--id", instance_id, "--format", "json"]
        ).stdout
        return (json.loads(raw).get("status") or "").upper()

    def wait_node_status(self, instance_id: str, status: str, timeout: float = 600) -> None:
        import time

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.node_status(instance_id) == status.upper():
                return
            time.sleep(5)
        raise StandError(f"инстанс {instance_id} не перешёл в {status} за {timeout:.0f}с")

    def disks(self) -> list[dict[str, Any]]:
        raw = _run([*self._yc, "compute", "disk", "list", "--format", "json"]).stdout
        return json.loads(raw)

    def cleanup_disks(self, *, dry_run: bool = False) -> list[str]:
        removed: list[str] = []
        for disk in self.disks():
            if not is_orphan_disk(disk):
                continue
            disk_id = disk.get("id") or ""
            if not disk_id:
                continue
            removed.append(disk_id)
            if not dry_run:
                _run([*self._yc, "compute", "disk", "delete", "--id", disk_id], timeout=600)
        return removed

    def cleanup_security_groups(self, *, dry_run: bool = False) -> list[str]:
        """Убирает default-sg-*: Terraform их не создаёт и не удаляет.

        Без этого сеть не удаляется, а следующая попытка destroy висит на
        зависимостях. Фильтр по имени, как в README.
        """

        raw = _run([*self._yc, "vpc", "security-group", "list", "--format", "json"]).stdout
        removed: list[str] = []
        for group in json.loads(raw):
            name = group.get("name") or ""
            if not name.startswith("default-sg-"):
                continue
            group_id = group.get("id") or ""
            if not group_id:
                continue
            removed.append(group_id)
            if not dry_run:
                _run([*self._yc, "vpc", "security-group", "delete", "--id", group_id], timeout=300)
        return removed
