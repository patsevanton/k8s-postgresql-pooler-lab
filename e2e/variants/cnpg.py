"""CloudNativePG 1.30.2: оператор, CR и сервисы -rw/-ro/-r."""

from __future__ import annotations

from lab.cluster import KubectlError
from variants.base import Variant


class CloudNativePG(Variant):
    name = "cnpg"
    family = "operator"
    chart = "cloudnative-pg 0.29.2 (operator 1.30.2)"
    image = "ghcr.io/cloudnative-pg/postgresql:18.7-system-trixie"
    mode = "managed cluster, operator promotion"
    user = "lab"
    database = "lab"
    superuser = "postgres"
    container = "postgres"
    sslmode = "require"
    expected_replicas = 2
    auto_failover = True
    service_name = "cnpg-rw"
    password_secret = "cnpg-lab"
    password_key = "password"
    builtin_pooler_labels = "cnpg.io/poolerName=cnpg-pooler"

    def data_pods(self) -> list[str]:
        pods = self.kubectl.pods(selector="cnpg.io/cluster=cnpg")
        # initdb/join Job-поды несут те же cluster-метки; настоящие instance
        # отличаются podRole=instance.
        return sorted(
            pod.name
            for pod in pods
            if (pod.labels or {}).get("cnpg.io/podRole") == "instance"
        )

    def primary_pod(self) -> str:
        cluster = self.kubectl.get("cluster", "cnpg")
        primary = (cluster.raw.get("status") or {}).get("currentPrimary") or ""
        if not primary:
            raise KubectlError(["get", "cluster", "cnpg"], 1, "status.currentPrimary пуст")
        return primary

    def install(self) -> None:
        self.helm_repo_add("cnpg", "https://cloudnative-pg.github.io/charts")
        self.helm_upgrade(
            "cnpg",
            "cnpg/cloudnative-pg",
            version="0.29.2",
            namespace="cnpg-system",
            create_namespace=True,
            values=("helm/cnpg/values.yaml",),
        )
        self.kubectl.run(
            ["rollout", "status", "deployment/cnpg-cloudnative-pg",
             "-n", "cnpg-system", "--timeout=300s"],
            timeout=330,
        )
        self.wait_crd("clusters.postgresql.cnpg.io")
        # Pooler — отдельный CRD. Ждём его отдельно: CRD clusters появляется
        # раньше, и apply пулера может обогнать регистрацию poolers
        # в discovery и упасть с "no matches for kind Pooler".
        self.wait_crd("poolers.postgresql.cnpg.io")
        # Bootstrap-секрет CNPG требует оба ключа: username и password.
        import secrets

        try:
            self.kubectl.secret_value("cnpg-lab", "username")
        except KubectlError:
            self.kubectl.apply_secret(
                "cnpg-lab",
                {
                    "username": "lab",
                    "password": secrets.token_urlsafe(24),
                },
            )
        self.apply_file("operators/cnpg/postgres-cluster.yaml")
        # Родной пулер — отдельный CR: его ставим, только когда клиенты идут
        # через pgBouncer. При внешнем пулере CR не применяется, а оставшийся
        # от прошлого прогона удаляется, иначе два пулера смотрят на rw-сервис
        # одновременно и непонятно, чьи цифры в отчёте.
        if self.builtin_pooler_enabled:
            self.apply_file("operators/cnpg/pooler.yaml")
            self.apply_file("operators/cnpg/poddisruptionbudget-pooler.yaml")
        else:
            self._delete_builtin_pooler()

    def disable_builtin_pooler(self) -> None:
        # CR пулера отдельный: одного флага мало, если пулер уже стоит с
        # прошлого прогона. Удаляем сразу, иначе два пулера смотрят на
        # rw-сервис и непонятно, чьи цифры в отчёте.
        super().disable_builtin_pooler()
        self._delete_builtin_pooler()

    def _delete_builtin_pooler(self) -> None:
        # Пулер — отдельный CR: удаление кластера его не убирает. PDB пулера
        # удаляем первым, иначе его селектор остаётся без подов.
        self.kubectl.run(
            [
                "delete",
                "-f",
                str(self.repo_path("operators/cnpg/poddisruptionbudget-pooler.yaml")),
                "--ignore-not-found",
                "--timeout=300s",
            ],
            check=False,
            timeout=330,
        )
        self.kubectl.run(
            ["delete", "-f", str(self.repo_path("operators/cnpg/pooler.yaml")),
             "--ignore-not-found", "--timeout=300s"],
            check=False,
            timeout=330,
        )

    def uninstall(self) -> None:
        self._delete_builtin_pooler()
        self.kubectl.run(
            ["delete", "-f", str(self.repo_path("operators/cnpg/postgres-cluster.yaml")),
             "--ignore-not-found", "--timeout=300s"],
            check=False,
            timeout=330,
        )
        self.helm_uninstall("cnpg", namespace="cnpg-system")

    def builtin_pooler_host(self) -> str:
        return f"cnpg-pooler.{self.config.namespace}.svc.cluster.local"
