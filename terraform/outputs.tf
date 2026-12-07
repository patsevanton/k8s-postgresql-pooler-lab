output "cluster_id" {
  description = "Идентификатор кластера Managed Service for Kubernetes."
  value       = yandex_kubernetes_cluster.this.id
}

output "cluster_name" {
  description = "Имя кластера."
  value       = yandex_kubernetes_cluster.this.name
}

output "cluster_endpoint" {
  description = "Публичный endpoint API Kubernetes."
  value       = yandex_kubernetes_cluster.this.master[0].external_v4_endpoint
}

output "cluster_ca_certificate" {
  description = "CA-сертификат кластера."
  value       = yandex_kubernetes_cluster.this.master[0].cluster_ca_certificate
  sensitive   = true
}

output "node_group_id" {
  description = "Идентификатор группы узлов."
  value       = yandex_kubernetes_node_group.workers.id
}

output "vpc_network_id" {
  description = "Идентификатор облачной сети стенда."
  value       = yandex_vpc_network.this.id
}

output "subnet_ids" {
  description = "Подсети узлов по зонам доступности."
  value       = { for zone, subnet in yandex_vpc_subnet.nodes : zone => subnet.id }
}

output "get_credentials_command" {
  description = "Команда для получения kubeconfig."
  value       = "yc managed-kubernetes cluster get-credentials --id ${yandex_kubernetes_cluster.this.id} --external --force"
}

output "ingress_public_ip" {
  description = "Статичный публичный IP балансировщика Traefik."
  value       = local.ingress_public_ip
}

output "grafana_url" {
  description = "URL Grafana через sslip.io и балансировщик Traefik."
  value       = "http://grafana.${local.ingress_public_ip}.sslip.io"
}

output "vmselect_url" {
  description = "URL vmselect через sslip.io и балансировщик Traefik. Запросы — на /select/0/prometheus/..."
  value       = "http://vmselect.${local.ingress_public_ip}.sslip.io"
}

output "backup_bucket" {
  description = "Бакет Object Storage для бэкапов PostgreSQL."
  value       = yandex_storage_bucket.backup.bucket
}

output "backup_s3_endpoint" {
  description = "S3-endpoint Object Storage для бэкап-инструментов."
  value       = "https://storage.yandexcloud.net"
}

output "backup_access_key" {
  description = "Идентификатор статического ключа сервисного аккаунта бэкапов."
  value       = yandex_iam_service_account_static_access_key.backup.access_key
  sensitive   = true
}

output "backup_secret_key" {
  description = "Секрет статического ключа сервисного аккаунта бэкапов."
  value       = yandex_iam_service_account_static_access_key.backup.secret_key
  sensitive   = true
}
