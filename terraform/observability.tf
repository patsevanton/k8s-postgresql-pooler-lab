# Мониторинг стенда: Traefik, VictoriaMetrics K8s Stack и CRD Prometheus Operator.
#
# Почему это в Terraform, а не командами из README: статичный публичный IP
# создаётся в облаке и его адрес нужен в ingress-хостах Grafana и vmselect.
# Terraform передаёт адрес в values чартов, поэтому установка воспроизводима
# одним `terraform apply`.
#
# Хранилище метрик — кластер VictoriaMetrics (VMCluster), а не VMSingle:
# одна реплика с зональным диском умирает вместе со своей зоной.
#
# Порядок: CRD Prometheus Operator → VictoriaMetrics K8s Stack → Traefik.
# Оператор VictoriaMetrics по умолчанию конвертирует объекты
# monitoring.coreos.com и падает при старте, если CRD нет.

provider "helm" {
  kubernetes = {
    host                   = yandex_kubernetes_cluster.this.master[0].external_v4_endpoint
    cluster_ca_certificate = yandex_kubernetes_cluster.this.master[0].cluster_ca_certificate
    exec = {
      api_version = "client.authentication.k8s.io/v1beta1"
      args        = ["k8s", "create-token"]
      command     = "yc"
    }
  }
}

# PriorityClass создаётся до Helm-релиза: поды мониторинга должны получить её
# при первом старте, иначе при MemoryPressure их вытеснит apps-нагрузка.
provider "kubernetes" {
  host                   = yandex_kubernetes_cluster.this.master[0].external_v4_endpoint
  cluster_ca_certificate = yandex_kubernetes_cluster.this.master[0].cluster_ca_certificate
  exec {
    api_version = "client.authentication.k8s.io/v1beta1"
    args        = ["k8s", "create-token"]
    command     = "yc"
  }
}

resource "kubernetes_priority_class_v1" "vmks_critical" {
  metadata {
    name = "vmks-critical"
  }
  value       = 1000000
  description = "Monitoring stack survives eviction before PostgreSQL lab workloads"

  depends_on = [
    yandex_kubernetes_cluster.this,
    yandex_kubernetes_node_group.workers,
  ]
}

# Статичный публичный адрес балансировщика Traefik. Адрес зональный, поэтому
# берём зону мастера: она уже ограничена живыми зонами ADE.
resource "yandex_vpc_address" "ingress" {
  name      = "${var.cluster_name}-ingress"
  folder_id = local.folder_id

  external_ipv4_address {
    zone_id = var.zone
  }
}

locals {
  ingress_public_ip = yandex_vpc_address.ingress.external_ipv4_address[0].address
}

resource "helm_release" "prometheus_operator_crds" {
  # CRD кластерные, поэтому отдельный namespace им не нужен: ставим в vmks,
  # чтобы не заводить лишний monitoring ради одного релиза.
  name             = "prometheus-operator-crds"
  chart            = "prometheus-operator-crds"
  repository       = "https://prometheus-community.github.io/helm-charts"
  version          = "33.0.2"
  namespace        = "vmks"
  create_namespace = true

  depends_on = [
    yandex_kubernetes_cluster.this,
    yandex_kubernetes_node_group.workers,
  ]
}

resource "helm_release" "victoriametrics" {
  name             = "vmks"
  chart            = "oci://ghcr.io/victoriametrics/helm-charts/victoria-metrics-k8s-stack"
  version          = "0.100.1"
  namespace        = "vmks"
  create_namespace = true
  timeout          = 900

  depends_on = [
    helm_release.prometheus_operator_crds,
  ]

  values = [
    yamlencode({
      grafana = {
        priorityClassName = "vmks-critical"
        # PVC не нужен: дашборды приходят из values чарта и скачиваются
        # init-контейнером при старте, пароль администратора — из Secret.
        # Без зонального диска под после отказа зоны переезжает на живой узел;
        # вручную импортированные в UI дашборды при этом теряются.
        resources = {
          requests = { cpu = "50m", memory = "256Mi" }
          limits   = { cpu = "200m", memory = "512Mi" }
        }
        ingress = {
          enabled          = true
          ingressClassName = "traefik"
          hosts            = ["grafana.${local.ingress_public_ip}.sslip.io"]
        }
        # Отдельный провайдер для дашбордов с grafana.com: свой каталог, чтобы
        # не пересекаться с провайдером sidecar из чарта.
        dashboardProviders = {
          "dashboardproviders.yaml" = {
            apiVersion = 1
            providers = [
              {
                name            = "postgresql"
                orgId           = 1
                folder          = "PostgreSQL"
                type            = "file"
                disableDeletion = false
                editable        = true
                options = {
                  path = "/var/lib/grafana/dashboards-postgresql"
                }
              }
            ]
          }
        }
        # Первый уровень — имя провайдера из dashboardProviders, второй —
        # имя файла дашборда. Одного уровня мало: скрипт обходит дашборды
        # третьим циклом и без него падает на строке со строковым значением.
        dashboards = {
          postgresql = {
            # Штатный postgres_exporter-дашборд: pg_up, pg_stat_*, размеры баз.
            # Подходит Zalando, Percona и StackGres — у них метрики с pg_*.
            postgres-database = {
              gnetId     = 9628
              revision   = 8
              datasource = "VictoriaMetrics"
            }
            # У CloudNativePG собственный экспортёр и имена метрик cnpg_*,
            # поэтому дашборд postgres_exporter его панели не заполнит.
            # Официальный дашборд CNPG подставляет datasource из __inputs,
            # поэтому здесь список, а не строка.
            cloudnativepg = {
              gnetId   = 20417
              revision = 4
              datasource = [
                { name = "DS_PROMETHEUS", value = "VictoriaMetrics" },
                { name = "DS_EXPRESSION", value = "__expr__" },
              ]
            }
          }
        }
      }

      # Кластер управляемый: etcd, scheduler и controller-manager снаружи
      # недоступны. Без этого их target'ы вечно в down.
      kubeEtcd              = { enabled = false }
      kubeScheduler         = { enabled = false }
      kubeControllerManager = { enabled = false }

      kube-state-metrics = {
        priorityClassName = "vmks-critical"
        resources = {
          requests = { cpu = "10m", memory = "32Mi" }
          limits   = { cpu = "100m", memory = "128Mi" }
        }
      }

      prometheus-node-exporter = {
        priorityClassName = "vmks-critical"
        # node-exporter работает через hostNetwork: при eviction он не
        # переезжает, но приоритет всё равно защищает от вытеснения.
        resources = {
          requests = { cpu = "10m", memory = "32Mi" }
          limits   = { cpu = "100m", memory = "128Mi" }
        }
      }

      # Две реплики с leader election: при отказе зоны оператор остаётся
      # доступен из живой зоны и продолжает reconcile.
      victoria-metrics-operator = {
        priorityClassName = "vmks-critical"
        # CRD оператора лежат в каталоге crds/ чарта, а Helm применяет этот
        # каталог только при install: при helm upgrade CRD остаются прежними.
        # Оператор 0.76.0 (стек 0.100.x) падает на старте, если нужного вида
        # CRD нет — так появился VMEstimator. Штатный хук чарта
        # pre-install,pre-upgrade запускает Job, который распаковывает
        # вшитый crd.yaml.bz2 и делает kubectl apply --server-side, поэтому
        # ручной шаг при обновлении не нужен.
        #
        # Ключ указан с префиксом сабчарта: в чарте victoria-metrics-operator
        # тот же флаг называется crds.upgrade.enabled, но на стеке вариант
        # без префикса Helm молча проигнорирует.
        #
        # forceConflicts добавляет к kubectl apply флаг --force-conflicts.
        # Без него хук падает с BackoffLimitExceeded, если CRD уже кому-то
        # принадлежат по server-side apply: так вышло на стенде, где CRD
        # какое-то время ставились шаблонами релиза (crds.plain = false),
        # и владельцем полей стал terraform-provider-helm.
        crds = {
          upgrade = {
            enabled        = true
            forceConflicts = true
          }
        }
        replicaCount = 2
        podDisruptionBudget = {
          enabled      = true
          minAvailable = 1
        }
        resources = {
          requests = { cpu = "50m", memory = "64Mi" }
          limits   = { cpu = "200m", memory = "256Mi" }
        }
      }

      # VMSingle заменён кластером: одна реплика с зональным диском
      # переживает отказ зоны только вместе с зоной.
      vmsingle = {
        enabled = false
      }

      vmcluster = {
        enabled = true
        spec = {
          retentionPeriod = "1"
          # RF=2 — две копии каждой точки на трёх vmstorage. Отказ одной зоны
          # переживают и чтение, и запись; документация требует для RF=2
          # минимум 2N−1 = 3 vmstorage, столько здесь и есть.
          # https://docs.victoriametrics.com/victoriametrics/cluster-victoriametrics/#replication-and-data-safety
          replicationFactor = 2

          vmstorage = {
            priorityClassName = "vmks-critical"
            # Иначе оператор подмешает свои requests/limits поверх наших.
            useDefaultResources = false
            replicaCount        = 3
            # При drain вытесняется не больше одной реплики: две оставшиеся
            # держат обе копии каждой точки.
            podDisruptionBudget = {
              minAvailable = 2
            }
            # Мягкий spread по зонам: диск зональный, поэтому под из упавшей
            # зоны не переедет, но две живые реплики останутся в разных зонах.
            topologySpreadConstraints = [
              {
                maxSkew           = 1
                topologyKey       = "topology.kubernetes.io/zone"
                whenUnsatisfiable = "ScheduleAnyway"
                labelSelector = {
                  matchLabels = {
                    "app.kubernetes.io/name" = "vmstorage"
                  }
                }
              }
            ]
            # 10 Gi на реплику; при RF=2 это около 15 Gi логического объёма.
            storage = {
              volumeClaimTemplate = {
                spec = {
                  storageClassName = "yc-network-ssd"
                  accessModes      = ["ReadWriteOnce"]
                  resources = {
                    requests = { storage = "10Gi" }
                  }
                }
              }
            }
            extraArgs = {
              # Дедупликация двух копий точки (RF=2) и скрейпов двух реплик
              # vmagent. 20s совпадает с vmagent.spec.scrapeInterval ниже.
              "dedup.minScrapeInterval" = "20s"
            }
            resources = {
              requests = { cpu = "100m", memory = "512Mi" }
              limits   = { cpu = "1", memory = "2Gi" }
            }
          }

          vmselect = {
            priorityClassName   = "vmks-critical"
            useDefaultResources = false
            replicaCount        = 2
            podDisruptionBudget = {
              minAvailable = 1
            }
            topologySpreadConstraints = [
              {
                maxSkew           = 1
                topologyKey       = "topology.kubernetes.io/zone"
                whenUnsatisfiable = "ScheduleAnyway"
                labelSelector = {
                  matchLabels = {
                    "app.kubernetes.io/name" = "vmselect"
                  }
                }
              }
            ]
            # Кэш запросов в emptyDir, а не на PVC: с зональным диском под
            # не переедет в живую зону. Кэш не хранит данные, потеря допустима.
            storage = {
              emptyDir = {
                sizeLimit = "2Gi"
              }
              volumeClaimTemplate = null
            }
            extraArgs = {
              "dedup.minScrapeInterval" = "20s"
              # Дефолт maxConcurrentRequests=2 и maxQueueDuration=10s: vmalert
              # с правилами чарта и Postgres-алертами получал 429 и терял
              # вычисления. 8 параллельных запросов на реплику и очередь 30s
              # снимают пик, не отдавая vmselect весь процессор узла.
              "search.maxConcurrentRequests" = "8"
              "search.maxQueueDuration"      = "30s"
            }
            resources = {
              requests = { cpu = "100m", memory = "128Mi" }
              limits   = { cpu = "1", memory = "1Gi" }
            }
          }

          vminsert = {
            priorityClassName   = "vmks-critical"
            useDefaultResources = false
            replicaCount        = 2
            podDisruptionBudget = {
              minAvailable = 1
            }
            topologySpreadConstraints = [
              {
                maxSkew           = 1
                topologyKey       = "topology.kubernetes.io/zone"
                whenUnsatisfiable = "ScheduleAnyway"
                labelSelector = {
                  matchLabels = {
                    "app.kubernetes.io/name" = "vminsert"
                  }
                }
              }
            ]
            resources = {
              requests = { cpu = "50m", memory = "128Mi" }
              limits   = { cpu = "500m", memory = "512Mi" }
            }
          }
        }
        ingress = {
          select = {
            enabled          = true
            ingressClassName = "traefik"
            path             = "/"
            hosts            = ["vmselect.${local.ingress_public_ip}.sslip.io"]
          }
        }
      }

      # Две реплики vmalert страхуют оценку правил: дубли алертов
      # схлопывает Alertmanager.
      vmalert = {
        spec = {
          priorityClassName = "vmks-critical"
          replicaCount      = 2
          podDisruptionBudget = {
            minAvailable = 1
          }
        }
      }

      vmagent = {
        spec = {
          priorityClassName = "vmks-critical"
          replicaCount      = 2
          # Явно, чтобы dedup.minScrapeInterval совпадал с фактическим
          # интервалом скрейпинга, а не зависел от дефолта чарта.
          scrapeInterval = "20s"
          podDisruptionBudget = {
            minAvailable = 1
          }
        }
      }

      # Две реплики в кластерном режиме: silences и notification log
      # переживают отказ зоны вместе со вторым подом.
      alertmanager = {
        spec = {
          priorityClassName = "vmks-critical"
          replicaCount      = 2
          podDisruptionBudget = {
            minAvailable = 1
          }
          storage = {
            volumeClaimTemplate = {
              spec = {
                storageClassName = "yc-network-ssd"
                accessModes      = ["ReadWriteOnce"]
                resources = {
                  requests = { storage = "1Gi" }
                }
              }
            }
          }
        }
      }
    })
  ]
}

# Traefik ставится как OCI-чарт из ghcr.io — оттуда же приходит image.
resource "helm_release" "traefik" {
  name             = "traefik"
  chart            = "oci://ghcr.io/traefik/helm/traefik"
  version          = "43.1.0"
  namespace        = "traefik"
  create_namespace = true

  depends_on = [
    yandex_kubernetes_cluster.this,
    yandex_kubernetes_node_group.workers,
  ]

  values = [
    yamlencode({
      image = {
        registry   = "ghcr.io"
        repository = "traefik/traefik"
      }
      deployment = {
        # Две реплики в разных зонах: с одной репликой отказ её зоны роняет
        # весь внешний доступ, пока под переезжает на живой узел.
        replicas = 2
      }
      topologySpreadConstraints = [
        {
          maxSkew           = 1
          topologyKey       = "topology.kubernetes.io/zone"
          whenUnsatisfiable = "DoNotSchedule"
          labelSelector = {
            matchLabels = {
              "app.kubernetes.io/name" = "traefik"
            }
          }
        }
      ]
      # При drain не вытеснять обе реплики сразу.
      podDisruptionBudget = {
        enabled      = true
        minAvailable = 1
      }
      resources = {
        requests = { cpu = "50m", memory = "64Mi" }
        limits   = { cpu = "200m", memory = "256Mi" }
      }
      service = {
        spec = {
          type           = "LoadBalancer"
          loadBalancerIP = local.ingress_public_ip
        }
      }
    })
  ]
}
