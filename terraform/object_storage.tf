# Бакет Object Storage для бэкапов PostgreSQL и статический ключ доступа.
#
# Бакет живёт отдельно от кластера Kubernetes: `terraform destroy` удаляет
# узлы и диски стенда, а бэкапы должны это пережить. Отдельный сервисный
# аккаунт получает доступ только к этому бакету, а не ко всему каталогу.
#
# Бэкап-инструменты операторов ходят в Object Storage по S3 API с
# статическим ключом. Ключ попадает в Secret Kubernetes, а не в манифесты:
# значения выводятся командами `terraform output`.

locals {
  # 40 символов на имя кластера оставляют место для folder_id в лимите
  # Object Storage — 63 символа на имя бакета.
  backup_bucket = coalesce(
    var.backup_bucket,
    "${substr("${var.cluster_name}-pg-backups", 0, 40)}-${local.folder_id}",
  )
}

resource "yandex_iam_service_account" "backup" {
  name        = "${var.cluster_name}-backup"
  description = "Service account for PostgreSQL backups in Object Storage"
  folder_id   = local.folder_id
}

resource "yandex_storage_bucket" "backup" {
  bucket    = local.backup_bucket
  folder_id = local.folder_id

  # Бэкапы не публикуются: доступ только по IAM.
  anonymous_access_flags {
    read = false
    list = false
  }

  # force_destroy намеренно не включён: terraform destroy не должен молча
  # удалять бэкапы вместе с объектами. Если бакет нужно удалить, сначала
  # очистите его вручную.
}

resource "yandex_storage_bucket_iam_binding" "backup" {
  bucket = yandex_storage_bucket.backup.bucket
  role   = "storage.editor"

  members = [
    "serviceAccount:${yandex_iam_service_account.backup.id}",
  ]
}

resource "yandex_iam_service_account_static_access_key" "backup" {
  service_account_id = yandex_iam_service_account.backup.id
  description        = "Static key for PostgreSQL backup tools"
}
