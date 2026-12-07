"""Percona Operator for PostgreSQL 3.1.1: PGO-форк, Patroni, pgBouncer."""

from __future__ import annotations

from lab.cluster import KubectlError
from lab.config import Config
from variants.base import Variant


class Percona(Variant):
    name = "percona"
    family = "operator"
    chart = "pg-operator 3.1.1"
    image = "docker.io/percona/percona-distribution-postgresql:18.7.1-2"
    mode = "managed cluster, Patroni + pgBouncer"
    user = "lab"
    database = "lab"
    superuser = "postgres"
    container = "database"
    sslmode = "require"
    expected_replicas = 2
    auto_failover = True
    service_name = "percona-primary"
    password_secret = "percona-pguser-lab"
    password_key = "password"
    builtin_pooler_labels = (
        "postgres-operator.crunchydata.com/cluster=percona,"
        "postgres-operator.crunchydata.com/role=pgbouncer"
    )

    def __init__(self, kubectl, config: Config):
        super().__init__(kubectl, config)

    def data_pods(self) -> list[str]:
        pods = self.kubectl.pods(
            selector="postgres-operator.crunchydata.com/cluster=percona,"
            "postgres-operator.crunchydata.com/data=postgres"
        )
        return sorted(pod.name for pod in pods)

    def primary_pod(self) -> str:
        pods = self.kubectl.pods(
            selector="postgres-operator.crunchydata.com/cluster=percona,"
            "postgres-operator.crunchydata.com/role=primary"
        )
        if len(pods) != 1:
            raise KubectlError(
                ["get", "pods", "-l", "role=primary"], 1,
                f"ожидался один primary, найдено {len(pods)}",
            )
        return pods[0].name

    def install(self) -> None:
        self.helm_repo_add("percona", "https://percona.github.io/percona-helm-charts/")
        self.helm_upgrade(
            "pg-operator",
            "percona/pg-operator",
            version="3.1.1",
            namespace="percona",
            create_namespace=True,
            values=("helm/percona/values.yaml",),
        )
        self.kubectl.run(
            ["rollout", "status", "deployment/pg-operator",
             "-n", "percona", "--timeout=300s"],
            timeout=330,
        )
        self.wait_crd("perconapgclusters.pgv2.percona.com")
        self.apply_file("operators/percona/postgres-cluster.yaml")

    def uninstall(self) -> None:
        # Оператор снимаем первым. Пока он жив, он возвращает финализатор
        # upstream PostgresCluster обратно, и patch финализатора не держится.
        self.helm_uninstall("pg-operator", namespace="percona")
        # PGO заводит поверх PerconaPGCluster ещё и upstream PostgresCluster с
        # финализатором. Без оператора удаление такого CR зависает, а
        # namespace навсегда остаётся в Terminating. Ставим удаление без
        # ожидания и сразу снимаем финализатор.
        for resource in (
            "perconapgcluster.pgv2.percona.com/percona",
            "postgrescluster.upstream.pgv2.percona.com/percona",
        ):
            self.kubectl.run(
                ["delete", resource, "--ignore-not-found", "--wait=false"],
                check=False,
                timeout=30,
            )
            if self.kubectl.run(["get", resource], check=False, timeout=30).returncode == 0:
                self.kubectl.run(
                    ["patch", resource, "--type=merge",
                     "-p", '{"metadata":{"finalizers":null}}'],
                    check=False,
                    timeout=60,
                )

    def disable_builtin_pooler(self) -> None:
        # pgBouncer у PGO задан в CR: replicas: 0 убирает поды пулера, и
        # клиент, который ходит на его сервис, получает отказ — это и есть
        # «встроенного пулера нет».
        super().disable_builtin_pooler()
        self.kubectl.run(
            [
                "patch", "perconapgclusters.pgv2.percona.com", "percona",
                "--type", "merge",
                "-p", '{"spec":{"proxy":{"pgBouncer":{"replicas":0}}}}',
            ],
            timeout=60,
        )

    def builtin_pooler_host(self) -> str:
        return f"percona-pgbouncer.{self.config.namespace}.svc.cluster.local"
