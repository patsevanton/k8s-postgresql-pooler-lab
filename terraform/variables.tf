variable "folder_id" {
  description = "Каталог Yandex Cloud. Если не задан, берётся из профиля yc / YC_FOLDER_ID."
  type        = string
  default     = null
}

variable "cluster_name" {
  description = "Имя кластера Managed Service for Kubernetes и префикс для остальных ресурсов."
  type        = string
  default     = "postgres-pooler-lab"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,61}[a-z0-9]$", var.cluster_name))
    error_message = "Имя должно состоять из строчных латинских букв, цифр и дефисов, начинаться с буквы и быть длиной 3-63 символа."
  }
}

variable "backup_bucket" {
  description = "Имя бакета Object Storage для бэкапов PostgreSQL. Если не задано, берётся <cluster_name>-pg-backups-<folder_id>."
  type        = string
  default     = null

  validation {
    condition = var.backup_bucket == null || (
      can(regex("^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$", var.backup_bucket))
    )
    error_message = "Имя бакета — 3–63 символа: строчные латинские буквы, цифры и дефис, без дефиса в начале и конце."
  }
}

variable "zone" {
  description = "Зона доступности мастер-узла. Рабочие зоны стенда — ru-central1-a, -d и -e; rc1b не работает, rc1c выведена из эксплуатации, rc1f не входит в набор ADE."
  type        = string
  default     = "ru-central1-d"

  validation {
    condition     = contains(["ru-central1-a", "ru-central1-d", "ru-central1-e"], var.zone)
    error_message = "Допустимы только зоны ADE: ru-central1-a, ru-central1-d и ru-central1-e."
  }
}

# Порядок зон задаёт и CIDR подсетей (index + 1), поэтому ru-central1-d и
# ru-central1-a оставлены на своих местах: иначе подсети пересоздадутся.
variable "node_zones" {
  description = "Зоны доступности для групп узлов. Три зоны дают по узлу в каждой и проверку отказа любой зоны."
  type        = list(string)
  default     = ["ru-central1-d", "ru-central1-a", "ru-central1-e"]

  validation {
    condition     = length(var.node_zones) > 0 && alltrue([for z in var.node_zones : contains(["ru-central1-a", "ru-central1-d", "ru-central1-e"], z)])
    error_message = "Перечислите зоны из набора ADE: ru-central1-a, -d и -e."
  }
}

variable "kubernetes_version" {
  description = "Версия Kubernetes для мастера и узлов. Актуальные версии: yc managed-kubernetes list-versions."
  type        = string
  default     = "1.35"
}

variable "release_channel" {
  description = "Релизный канал Kubernetes: STABLE, REGULAR или RAPID."
  type        = string
  default     = "STABLE"

  validation {
    condition     = contains(["STABLE", "REGULAR", "RAPID"], var.release_channel)
    error_message = "Допустимые каналы: STABLE, REGULAR, RAPID."
  }
}

variable "network_cidr" {
  description = "CIDR облачной сети. Подсети узлов нарезаются из него по /24."
  type        = string
  default     = "10.10.0.0/16"
}

variable "cluster_ipv4_range" {
  description = "CIDR подов. Не должен пересекаться с сетью и сервисным диапазоном."
  type        = string
  default     = "10.112.0.0/16"
}

variable "service_ipv4_range" {
  description = "CIDR сервисов Kubernetes."
  type        = string
  default     = "10.96.0.0/16"
}

variable "admin_cidrs" {
  description = "Адреса, с которых доступен Kubernetes API. По умолчанию API открыт всему интернету — сузьте до своего IP."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "allow_ssh_from_admin" {
  description = "Открыть SSH (TCP 22) на узлы с адресов admin_cidrs."
  type        = bool
  default     = false
}

variable "node_count" {
  description = "Число узлов. По два узла в каждой из трёх зон ADE дают шесть узлов: отказ одного узла не равен отказу зоны, а нагрузочный профиль получает пять генераторов."
  type        = number
  default     = 6

  validation {
    condition     = var.node_count >= 1 && var.node_count <= 10
    error_message = "Допустимое число узлов — от 1 до 10."
  }
}

variable "node_platform_id" {
  description = "Платформа узлов."
  type        = string
  default     = "standard-v3"
}

variable "node_cores" {
  description = "vCPU на узел."
  type        = number
  default     = 4
}

variable "node_memory" {
  description = "Память узла в ГБ. При жёстком spread каждый узел несёт по поду каждого из четырёх вариантов и часть пулеров, а под данных ограничен 4 ГиБ при запросе 1 ГиБ. 32 ГБ дают запас на нагрузочный профиль и замену пода при drain; standard-v3 на 4 vCPU допускает до 32 ГБ."
  type        = number
  default     = 32
}

variable "node_disk_type" {
  description = "Тип загрузочного диска: network-ssd или network-hdd."
  type        = string
  default     = "network-ssd"
}

variable "node_disk_size" {
  description = "Размер загрузочного диска узла в ГБ."
  type        = number
  default     = 32
}

variable "node_preemptible" {
  description = "Прерываемые узлы дешевле, но внеплановое выключение мешает замерам отказоустойчивости."
  type        = bool
  default     = false
}

variable "master_public_ip" {
  description = "Публичный IP мастера для kubectl с рабочей станции."
  type        = bool
  default     = true
}

variable "master_auto_upgrade" {
  description = "Автообновление мастера. Для воспроизводимых замеров выключено."
  type        = bool
  default     = false
}

variable "node_auto_upgrade" {
  description = "Автообновление узлов."
  type        = bool
  default     = false
}

variable "node_auto_repair" {
  description = "Автовосстановление узлов. Для сценария длительного отказа зоны выключается: иначе остановленный узел пересоздаётся, и отказ длится секунды."
  type        = bool
  default     = true
}

variable "maintenance_start_time" {
  description = "Начало окна обслуживания в UTC, формат HH:MM."
  type        = string
  default     = "03:00"
}

variable "maintenance_duration" {
  description = "Длительность окна обслуживания, например 3h."
  type        = string
  default     = "3h"
}

variable "labels" {
  description = "Метки, которые добавляются к кластеру и группе узлов."
  type        = map(string)
  default = {
    project = "postgres-pooler-lab"
    owner   = "terraform"
  }
}
