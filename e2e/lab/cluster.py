"""Обёртка над kubectl: без kubernetes-клиента, только subprocess.

Такой выбор сознательный: сценарии работают с теми же командами, что человек
в README, а зависимости остаются stdlib. Ошибки kubectl поднимаются как
KubectlError с полным stderr — по ним в отчёте видно, что именно не сошлось.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any


class KubectlError(RuntimeError):
    def __init__(self, args: Sequence[str], returncode: int, stderr: str, stdout: str = ""):
        self.args_list = list(args)
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout
        super().__init__(
            f"kubectl {' '.join(self.args_list)} завершился с кодом {returncode}: "
            f"{stderr.strip() or stdout.strip()}"
        )


@dataclass(frozen=True)
class Resource:
    kind: str
    name: str
    namespace: str | None
    raw: dict[str, Any]

    @property
    def labels(self) -> dict[str, str]:
        return (self.raw.get("metadata") or {}).get("labels") or {}


class Kubectl:
    def __init__(
        self,
        namespace: str = "postgresql-lab",
        kubeconfig: str | None = None,
        context: str | None = None,
        binary: str = "kubectl",
    ):
        self.namespace = namespace
        self.kubeconfig = kubeconfig
        self.context = context
        self.binary = binary

    # -- базовые вызовы -------------------------------------------------

    def _base(self) -> list[str]:
        args = [self.binary]
        if self.kubeconfig:
            args.extend(["--kubeconfig", self.kubeconfig])
        if self.context:
            args.extend(["--context", self.context])
        return args

    def run(
        self,
        args: Sequence[str],
        *,
        namespace: str | None = None,
        input_text: str | None = None,
        timeout: float = 120,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        # helm запускается сам по себе: kubectl не знает такой подкоманды.
        if args and args[0] in {"helm", "terraform", "yc"}:
            command = list(args)
        else:
            command = self._base()
            # -n ставим до аргументов и до "--", иначе у kubectl exec он
            # уходит в команду внутри контейнера.
            if namespace:
                command.extend(["-n", namespace])
            command.extend(list(args))
        try:
            completed = subprocess.run(
                command,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise KubectlError(args, 124, f"timeout {timeout}s") from exc
        if check and completed.returncode != 0:
            raise KubectlError(args, completed.returncode, completed.stderr, completed.stdout)
        return completed

    def json(
        self,
        args: Sequence[str],
        *,
        namespace: str | None = None,
        timeout: float = 120,
    ) -> Any:
        completed = self.run([*args, "-o", "json"], namespace=namespace, timeout=timeout)
        try:
            return json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise KubectlError(args, 1, "ответ не JSON", completed.stdout[:500]) from exc

    # -- ресурсы ---------------------------------------------------------

    def get(
        self,
        kind: str,
        name: str | None = None,
        *,
        namespace: str | None = None,
        selector: str | None = None,
    ) -> Resource:
        args = ["get", kind]
        if name:
            args.append(name)
        if selector:
            args.extend(["-l", selector])
        raw = self.json(args, namespace=namespace or self.namespace)
        if "items" in raw:
            items = raw["items"]
            if len(items) != 1:
                raise KubectlError(args, 1, f"ожидался один объект, найдено {len(items)}")
            raw = items[0]
        metadata = raw.get("metadata") or {}
        return Resource(
            kind=kind,
            name=metadata.get("name", name or ""),
            namespace=metadata.get("namespace"),
            raw=raw,
        )

    def list(
        self,
        kind: str,
        *,
        namespace: str | None = None,
        selector: str | None = None,
    ) -> list[Resource]:
        args = ["get", kind]
        if selector:
            args.extend(["-l", selector])
        raw = self.json(args, namespace=namespace or self.namespace)
        return [
            Resource(
                kind=kind,
                name=(item.get("metadata") or {}).get("name", ""),
                namespace=(item.get("metadata") or {}).get("namespace"),
                raw=item,
            )
            for item in raw.get("items", [])
        ]

    def pods(
        self,
        *,
        namespace: str | None = None,
        selector: str | None = None,
    ) -> list[Resource]:
        return self.list("pods", namespace=namespace or self.namespace, selector=selector)

    def pod(self, name: str, *, namespace: str | None = None) -> Resource:
        return self.get("pods", name, namespace=namespace or self.namespace)

    def nodes(self) -> list[Resource]:
        return self.list("nodes")

    def node(self, name: str) -> Resource:
        return self.get("nodes", name)

    def pods_on_node(self, node: str) -> list[str]:
        return sorted(
            pod.name
            for pod in self.pods()
            if (pod.raw.get("spec") or {}).get("nodeName") == node
        )

    # -- exec и логи -----------------------------------------------------

    def exec(
        self,
        pod: str,
        command: Sequence[str],
        *,
        container: str | None = None,
        namespace: str | None = None,
        timeout: float = 60,
        check: bool = True,
    ) -> str:
        args = ["exec", pod]
        if container:
            args.extend(["-c", container])
        args.append("--")
        args.extend(command)
        completed = self.run(
            args, namespace=namespace or self.namespace, timeout=timeout, check=check
        )
        return completed.stdout

    def logs(
        self,
        pod: str,
        *,
        container: str | None = None,
        namespace: str | None = None,
        previous: bool = False,
        timeout: float = 60,
    ) -> str:
        args = ["logs", pod]
        if container:
            args.extend(["-c", container])
        if previous:
            args.append("--previous")
        return self.run(args, namespace=namespace or self.namespace, timeout=timeout).stdout

    # -- apply / delete --------------------------------------------------

    @staticmethod
    def _manifest_payload(manifest: dict[str, Any] | list[dict[str, Any]]) -> str:
        # kubectl не принимает JSON-массив на stdin: несколько объектов
        # передаются как v1/List.
        if isinstance(manifest, list):
            manifest = {"apiVersion": "v1", "kind": "List", "items": manifest}
        return json.dumps(manifest, ensure_ascii=False)

    def apply(self, manifest: dict[str, Any] | list[dict[str, Any]], timeout: float = 120) -> None:
        self.run(
            ["apply", "-f", "-"],
            input_text=self._manifest_payload(manifest),
            timeout=timeout,
        )

    def delete_manifest(
        self, manifest: dict[str, Any] | list[dict[str, Any]], timeout: float = 120
    ) -> None:
        self.run(
            ["delete", "-f", "-", "--ignore-not-found"],
            input_text=self._manifest_payload(manifest),
            timeout=timeout,
        )

    def delete_pod(
        self,
        pod: str,
        *,
        namespace: str | None = None,
        wait: bool = False,
        grace: int = 0,
    ) -> None:
        args = ["delete", "pod", pod, f"--grace-period={grace}"]
        if not wait:
            args.append("--wait=false")
        self.run(args, namespace=namespace or self.namespace)

    # -- секреты ---------------------------------------------------------

    def secret_value(
        self, name: str, key: str, *, namespace: str | None = None
    ) -> str:
        import base64

        raw = self.json(
            ["get", "secret", name], namespace=namespace or self.namespace
        )
        data = raw.get("data") or {}
        if key not in data:
            raise KubectlError(
                ["get", "secret", name], 1, f"в секрете {name} нет ключа {key}"
            )
        return base64.b64decode(data[key]).decode("utf-8")

    def apply_secret(
        self,
        name: str,
        data: dict[str, str],
        *,
        namespace: str | None = None,
    ) -> None:
        import base64

        manifest = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": name, "namespace": namespace or self.namespace},
            "type": "Opaque",
            "data": {
                key: base64.b64encode(value.encode("utf-8")).decode("ascii")
                for key, value in data.items()
            },
        }
        self.apply(manifest)

    # -- поды, узлы, зоны -------------------------------------------------

    def pod_node(self, pod: Resource | str) -> str:
        if isinstance(pod, str):
            pod = self.pod(pod)
        name = (pod.raw.get("spec") or {}).get("nodeName") or ""
        if not name:
            raise KubectlError(["get", "pod", pod.name], 1, "под не назначен на узел")
        return name

    def node_zone(self, node: Resource | str) -> str:
        if isinstance(node, str):
            node = self.node(node)
        return (node.labels or {}).get("topology.kubernetes.io/zone", "")

    def pod_zone(self, pod: Resource | str) -> str:
        return self.node_zone(self.pod_node(pod))

    def node_instance_id(self, node: Resource | str) -> str:
        if isinstance(node, str):
            node = self.node(node)
        provider = (node.raw.get("spec") or {}).get("providerID") or ""
        if not provider.startswith("yc://"):
            raise KubectlError(["get", "node", node.name], 1, f"неожиданный providerID: {provider}")
        return provider.removeprefix("yc://")

    def node_is_ready(self, node: Resource | str) -> bool:
        if isinstance(node, str):
            node = self.node(node)
        for condition in (node.raw.get("status") or {}).get("conditions") or []:
            if condition.get("type") == "Ready":
                return condition.get("status") == "True"
        return False

    def pod_is_ready(self, pod: Resource | str) -> bool:
        if isinstance(pod, str):
            pod = self.pod(pod)
        if (pod.raw.get("status") or {}).get("phase") != "Running":
            return False
        for condition in (pod.raw.get("status") or {}).get("conditions") or []:
            if condition.get("type") == "Ready":
                return condition.get("status") == "True"
        return False

    # -- ожидания ---------------------------------------------------------

    def wait_for(
        self,
        predicate: Callable[[], Any],
        *,
        timeout: float,
        interval: float = 1.0,
        description: str = "условие",
    ) -> Any:
        deadline = time.monotonic() + timeout
        last: Any = None
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                last = predicate()
                if last:
                    return last
            except Exception as exc:  # noqa: BLE001 - ждём, а не падаем сразу
                last_error = exc
            time.sleep(interval)
        suffix = f"; последняя ошибка: {last_error}" if last_error else ""
        raise TimeoutError(f"не дождались: {description} за {timeout:.0f}с{suffix}")

    def wait_pod_ready(self, pod: str, *, timeout: float = 300) -> Resource:
        def ready() -> Resource | None:
            resource = self.pod(pod)
            return resource if self.pod_is_ready(resource) else None

        return self.wait_for(ready, timeout=timeout, description=f"под {pod} Ready")

    def wait_pod_deleted(self, pod: str, *, timeout: float = 120) -> None:
        def gone() -> bool:
            try:
                self.pod(pod)
            except KubectlError:
                return True
            return False

        self.wait_for(gone, timeout=timeout, description=f"удаление пода {pod}")

    def wait_node_ready(self, node: str, *, timeout: float = 600) -> Resource:
        def ready() -> Resource | None:
            resource = self.node(node)
            return resource if self.node_is_ready(resource) else None

        return self.wait_for(ready, timeout=timeout, interval=5, description=f"узел {node} Ready")

    # -- PDB и drain ------------------------------------------------------

    def drain(self, node: str, *, timeout: float = 120) -> tuple[bool, str]:
        completed = self.run(
            [
                "drain",
                node,
                "--ignore-daemonsets",
                "--delete-emptydir-data",
                f"--timeout={int(timeout)}s",
            ],
            check=False,
            timeout=timeout + 30,
        )
        output = (completed.stdout + completed.stderr).strip()
        return completed.returncode == 0, output

    def uncordon(self, node: str) -> None:
        self.run(["uncordon", node])


def selector(**labels: str) -> str:
    return ",".join(f"{key}={value}" for key, value in labels.items())


def pod_names(pods: Iterable[Resource]) -> list[str]:
    return sorted(pod.name for pod in pods)
