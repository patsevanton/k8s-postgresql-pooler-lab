"""StackGres 1.19.7: Patroni, sidecar-контейнеры и встроенный PgBouncer."""

from __future__ import annotations

import time

from lab.cluster import KubectlError
from variants.base import Variant


class StackGres(Variant):
    name = "stackgres"
    family = "operator"
    chart = "stackgres-operator 1.19.7"
    image = "quay.io/ongres/patroni:v4.1.5-pg18.7-build-6.60"
    mode = "managed cluster, Patroni + PgBouncer sidecar"
    # Пользователя lab StackGres не создаёт: оператор заводит только
    # superuser, replication и authenticator. Стенд ходит суперпользователем.
    user = "postgres"
    database = "postgres"
    superuser = "postgres"
    # psql есть только в sidecar postgres-util: в patroni лежат бинарники
    # Patroni и сервера, но не клиент.
    container = "postgres-util"
    sslmode = "require"
    expected_replicas = 2
    auto_failover = True
    service_name = "stackgres"
    password_secret = "stackgres"
    password_key = "superuser-password"

    def data_pods(self) -> list[str]:
        pods = self.kubectl.pods(
            selector="app=StackGresCluster,"
            "stackgres.io/cluster-name=stackgres,"
            "stackgres.io/cluster=true"
        )
        return sorted(pod.name for pod in pods)

    def primary_pod(self) -> str:
        # Patroni 4 помечает лидера role=primary, старые версии — role=master.
        for role in ("primary", "master"):
            pods = self.kubectl.pods(
                selector="app=StackGresCluster,"
                "stackgres.io/cluster-name=stackgres,"
                f"role={role}"
            )
            if len(pods) == 1:
                return pods[0].name
            if len(pods) > 1:
                raise KubectlError(
                    ["get", "pods", "-l", f"role={role}"], 1,
                    f"ожидался один {role}, найдено {len(pods)}",
                )
        raise KubectlError(
            ["get", "pods", "-l", "role=primary"], 1,
            "нет пода с role=primary или role=master",
        )

    def _webhook_ca_ready(self) -> bool:
        try:
            payload = self.kubectl.json(
                ["get", "mutatingwebhookconfiguration", "stackgres-operator"]
            )
        except KubectlError:
            return False
        bundles = [
            (hook.get("clientConfig") or {}).get("caBundle")
            for hook in payload.get("webhooks", [])
        ]
        return bool(bundles) and all(bundles)

    def install(self) -> None:
        self.helm_repo_add(
            "stackgres-charts",
            "https://stackgres.io/downloads/stackgres-k8s/stackgres/helm/",
        )
        self.helm_upgrade(
            "stackgres-operator",
            "stackgres-charts/stackgres-operator",
            version="1.19.7",
            namespace="stackgres",
            create_namespace=True,
            values=("helm/stackgres/values.yaml",),
        )
        self.kubectl.run(
            ["rollout", "status", "deployment/stackgres-operator",
             "-n", "stackgres", "--timeout=300s"],
            timeout=330,
        )
        # SGCluster ссылается на профиль и конфигурации, поэтому сначала ждём
        # все CRD, затем создаём объекты по порядку.
        for crd in (
            "sgclusters.stackgres.io",
            "sginstanceprofiles.stackgres.io",
            "sgpgconfigs.stackgres.io",
            "sgpoolconfigs.stackgres.io",
        ):
            self.wait_crd(crd)
        # При первом старте оператор выпускает сертификат webhook и
        # перезапускает сам себя, чтобы подхватить его. rollout status
        # возвращается ещё до этого перезапуска, caBundle webhook пуст, и
        # apply CR падает с x509 unknown authority. Ждём заполнения caBundle.
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            if self._webhook_ca_ready():
                break
            time.sleep(5)
        else:
            raise TimeoutError("stackgres webhook caBundle не заполнен за 300с")
        self.kubectl.run(
            ["rollout", "status", "deployment/stackgres-operator",
             "-n", "stackgres", "--timeout=300s"],
            timeout=330,
        )
        self.apply_file("operators/stackgres/instance-profile.yaml")
        self.apply_file("operators/stackgres/postgres-config.yaml")
        self.apply_file("operators/stackgres/pooling-config.yaml")
        self.apply_file("operators/stackgres/postgres-cluster.yaml")
        self.apply_file("operators/stackgres/poddisruptionbudget.yaml")

    def uninstall(self) -> None:
        # Сначала PDB и CR: оператор снимает StatefulSet и сервисы, но PVC
        # не удаляет — диски остаются и чистятся вручную.
        for relative in (
            "operators/stackgres/poddisruptionbudget.yaml",
            "operators/stackgres/postgres-cluster.yaml",
            "operators/stackgres/pooling-config.yaml",
            "operators/stackgres/postgres-config.yaml",
            "operators/stackgres/instance-profile.yaml",
        ):
            self.kubectl.run(
                ["delete", "-f", str(self.repo_path(relative)),
                 "--ignore-not-found", "--timeout=300s"],
                check=False,
                timeout=330,
            )
        self.helm_uninstall("stackgres-operator", namespace="stackgres")

    def disable_builtin_pooler(self) -> None:
        # PgBouncer у StackGres — sidecar: отдельного объекта нет, пулер
        # выключается полем CR. После этого сервис primary ведёт напрямую в
        # PostgreSQL, и внешний пулер встаёт перед ним.
        super().disable_builtin_pooler()
        self.kubectl.run(
            [
                "patch", "sgclusters.stackgres.io", "stackgres",
                "--type", "merge",
                "-p", '{"spec":{"pods":{"disableConnectionPooling":true}}}',
            ],
            timeout=60,
        )

    def builtin_pooler_host(self) -> str:
        # PgBouncer — sidecar, и сервис primary на порту 5432 идёт через
        # Envoy в пулер этого же пода. Отдельного хоста пулера нет, поэтому
        # клиентский путь и путь через пулер здесь совпадают.
        return self.service_host

    def wait_ready(self, timeout: float | None = None) -> None:
        # Базовый wait_ready ждёт Deployment пулера по имени хоста. У StackGres
        # пулер — sidecar, отдельного Deployment нет, поэтому проверяем только
        # готовность подов данных и потоковую репликацию.
        # Три пода по шесть контейнеров с Patroni поднимаются дольше
        # десяти минут, поэтому базового лимита 600с не хватает.
        if self.external_pooler is not None:
            # Внешний пулер — отдельный Deployment, и его готовность базовый
            # wait_ready проверить умеет: хост пулера не совпадает с сервисом
            # primary.
            super().wait_ready(timeout or max(self.config.ready_timeout, 1200))
            return
        timeout = timeout or max(self.config.ready_timeout, 1200)

        def ready() -> bool:
            pods = {pod.name: pod for pod in self.kubectl.pods()}
            for name in self.data_pods():
                pod = pods.get(name)
                if pod is None or not self.kubectl.pod_is_ready(pod):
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
            ready,
            timeout=timeout,
            interval=3,
            description=f"{self.name}: кластер готов",
        )
