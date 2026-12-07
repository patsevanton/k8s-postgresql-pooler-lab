"""Zalando Postgres Operator 2.0.3: Spilo + Patroni."""

from __future__ import annotations

from lab.cluster import KubectlError
from variants.base import Variant


class Zalando(Variant):
    name = "zalando"
    family = "operator"
    chart = "postgres-operator 2.0.3"
    image = "ghcr.io/zalando/spilo-18:4.1-p2"
    mode = "managed cluster, Patroni"
    user = "lab"
    database = "lab"
    superuser = "postgres"
    container = "postgres"
    sslmode = "require"
    expected_replicas = 2
    auto_failover = True
    durable = True
    service_name = "zalando"
    password_secret = "lab.zalando.credentials.postgresql.acid.zalan.do"
    password_key = "password"
    builtin_pooler_labels = (
        "application=db-connection-pooler,cluster-name=zalando"
    )

    def data_pods(self) -> list[str]:
        pods = self.kubectl.pods(selector="application=spilo,cluster-name=zalando")
        return sorted(pod.name for pod in pods)

    def primary_pod(self) -> str:
        pods = self.kubectl.pods(selector="application=spilo,cluster-name=zalando,spilo-role=master")
        if len(pods) != 1:
            raise KubectlError(
                ["get", "pods", "-l", "spilo-role=master"], 1,
                f"ожидался один master, найдено {len(pods)}",
            )
        return pods[0].name

    def install(self) -> None:
        self.helm_repo_add(
            "postgres-operator-charts",
            "https://opensource.zalando.com/postgres-operator/charts/postgres-operator",
        )
        self.helm_upgrade(
            "postgres-operator",
            "postgres-operator-charts/postgres-operator",
            version="2.0.3",
            namespace="postgres-operator",
            create_namespace=True,
            values=("helm/zalando/values.yaml",),
        )
        self.kubectl.run(
            ["rollout", "status", "deployment/postgres-operator",
             "-n", "postgres-operator", "--timeout=300s"],
            timeout=330,
        )
        self.wait_crd("postgresqls.acid.zalan.do")
        self.apply_file("operators/zalando/postgres-cluster.yaml")
        self.apply_file("operators/zalando/poddisruptionbudget-pooler.yaml")

    def uninstall(self) -> None:
        self.kubectl.run(
            [
                "delete",
                "-f",
                str(self.repo_path("operators/zalando/poddisruptionbudget-pooler.yaml")),
                "--ignore-not-found",
                "--timeout=300s",
            ],
            check=False,
            timeout=330,
        )
        self.kubectl.run(
            ["delete", "-f", str(self.repo_path("operators/zalando/postgres-cluster.yaml")),
             "--ignore-not-found", "--timeout=300s"],
            check=False,
            timeout=330,
        )
        self.helm_uninstall("postgres-operator", namespace="postgres-operator")

    def disable_builtin_pooler(self) -> None:
        # У Zalando пулер — секция CR кластера, а не отдельный объект:
        # отключение идёт патчем живого CR, иначе оператор вернёт Deployment
        # пулера при следующей сверке.
        super().disable_builtin_pooler()
        self.kubectl.run(
            [
                "patch",
                "postgresql", "zalando",
                "--type", "merge",
                "-p", '{"spec":{"enableConnectionPooler":false}}',
            ],
            timeout=60,
        )

    def builtin_pooler_host(self) -> str:
        return f"zalando-pooler.{self.config.namespace}.svc.cluster.local"
