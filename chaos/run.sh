#!/usr/bin/env bash
# Воспроизводимые отказы через Chaos Mesh для стенда k8s-postgresql-pooler-lab.
#
# Скрипт только создаёт CR-эксперименты: установку Chaos Mesh он не делает,
# команда установки — в README.md и chaos/README.md. Селекторы primary и
# реплик для каждого варианта зашиты здесь, чтобы сценарий не зависел от
# ручного копирования имён подов.
#
# Разрушительные команды запускаются только на одноразовом стенде: context
# должен заканчиваться на -e2e (имя кластера postgres-pooler-e2e).

set -euo pipefail

NAMESPACE="${CHAOS_NAMESPACE:-postgresql-lab}"
CONTEXT_SUFFIX="${CHAOS_CONTEXT_SUFFIX:--e2e}"
DEFAULT_DURATION="${CHAOS_DEFAULT_DURATION:-120s}"
# S3-эндпоинт бэкапов. Без него изолированная реплика продолжает получать WAL
# из архива, replay lag не растёт, и проверка «реплика отстала» врёт (issue #67).
S3_ENDPOINT="${CHAOS_S3_ENDPOINT:-storage.yandexcloud.net}"
FORCE=0

VARIANTS="cnpg zalando percona stackgres"

die() {
    echo "ошибка: $*" >&2
    exit 1
}

info() {
    echo "==> $*"
}

usage() {
    cat <<'EOF'
Использование: chaos/run.sh <сценарий> [аргументы]

Сценарии:
  pod-kill <вариант> [--force]       убить под primary (PodChaos pod-kill)
  pod-failure <вариант> [длит.]      primary недоступен, под жив (pod-failure)
  primary-partition <вариант> [длит.] [--force]
                                     primary изолирован от реплик и S3
  zone-partition <зона> [длит.] [--force]
                                     сетевая изоляция подов зоны (не отказ зоны)
  delay <вариант> [задержка] [длит.] задержка сети на подах данных
  stress <вариант> [длит.]           давление CPU на primary
  pooler-kill <пулер>                убить под пулера: пулы, переподключение
  status                             показать активные эксперименты
  cleanup                            удалить все эксперименты
  help                               эта справка

Аргументы:
  вариант   cnpg | zalando | percona | stackgres
  пулер     pgdog | cnpg | zalando | percona (у stackgres pgBouncer — sidecar,
            отдельных подов нет)
  длит.     длительность с единицей: 60s, 2m; без единицы — секунды
  задержка  latency для delay, по умолчанию 50ms

Переменные окружения:
  CHAOS_NAMESPACE         namespace стенда, по умолчанию postgresql-lab
  CHAOS_CONTEXT_SUFFIX    суффикс context, по умолчанию -e2e
  CHAOS_DEFAULT_DURATION  длительность по умолчанию, 120s
  CHAOS_S3_ENDPOINT       эндпоинт S3 для изоляции WAL-архива,
                          по умолчанию storage.yandexcloud.net

  --force                 запустить эксперимент даже при плохом зональном
                          spread; по умолчанию preflight отказывает
EOF
}

require_e2e_context() {
    local context
    context="$(kubectl config current-context 2>/dev/null || true)"
    [[ -n "$context" ]] || die "kubectl не видит текущий context"
    if [[ "$context" != *"$CONTEXT_SUFFIX" ]]; then
        die "context '$context' не заканчивается на '$CONTEXT_SUFFIX': эксперименты разрушительные, нужен одноразовый стенд"
    fi
}

require_chaos_mesh() {
    kubectl get crd podchaos.chaos-mesh.org >/dev/null 2>&1 ||
        die "Chaos Mesh не установлен: команда установки — в chaos/README.md"
}

check_variant() {
    local variant="$1"
    [[ " $VARIANTS " == *" $variant "* ]] ||
        die "неизвестный вариант '$variant', допустимы: $VARIANTS"
}

normalize_duration() {
    local value="$1"
    [[ "$value" =~ ^[0-9]+$ ]] && value="${value}s"
    [[ "$value" =~ ^[0-9]+(s|m|h)$ ]] ||
        die "длительность '$1' должна быть вида 60s, 2m или 1h"
    printf '%s' "$value"
}

duration_seconds() {
    local value="$1"
    case "$value" in
        *h) echo $(( ${value%h} * 3600 )) ;;
        *m) echo $(( ${value%m} * 60 )) ;;
        *s) echo "${value%s}" ;;
        *) echo "$value" ;;
    esac
}

# externalTargets у NetworkChaos принимает IP и CIDR, а не hostname:
# резолвим имя S3 в адреса на момент эксперимента.
s3_targets() {
    local host="$1" ips
    ips="$(getent ahostsv4 "$host" 2>/dev/null | awk '{print $1}' | sort -u)"
    [[ -n "$ips" ]] || ips="$host"
    printf '%s\n' "$ips" | sed 's/^/    - "/; s/$/"/'
}

unique_name() {
    printf '%s-%s-%s%s' "$1" "$2" "$(date +%s)" "$RANDOM"
}

variant_label_selector() {
    case "$1" in
        cnpg)
            echo "cnpg.io/cluster=cnpg,cnpg.io/podRole=instance"
            ;;
        zalando)
            echo "application=spilo,cluster-name=zalando"
            ;;
        percona)
            echo "postgres-operator.crunchydata.com/cluster=percona,postgres-operator.crunchydata.com/data=postgres"
            ;;
        stackgres)
            echo "app=StackGresCluster,stackgres.io/cluster-name=stackgres,stackgres.io/cluster=true"
            ;;
    esac
}

variant_labels_yaml() {
    case "$1" in
        cnpg)
            echo "{cnpg.io/cluster: cnpg, cnpg.io/podRole: instance}"
            ;;
        zalando)
            echo "{application: spilo, cluster-name: zalando}"
            ;;
        percona)
            echo "{postgres-operator.crunchydata.com/cluster: percona, postgres-operator.crunchydata.com/data: postgres}"
            ;;
        stackgres)
            echo '{app: StackGresCluster, stackgres.io/cluster-name: stackgres, stackgres.io/cluster: "true"}'
            ;;
    esac
}

data_pods() {
    kubectl -n "$NAMESPACE" get pods \
        -l "$(variant_label_selector "$1")" \
        -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}'
}

json_list() {
    local first=1 name
    printf '['
    while IFS= read -r name; do
        [[ -z "$name" ]] && continue
        (( first )) || printf ', '
        printf '"%s"' "$name"
        first=0
    done
    printf ']'
}

primary_pod() {
    local variant="$1" pod=""
    case "$variant" in
        cnpg)
            pod="$(kubectl -n "$NAMESPACE" get cluster cnpg \
                -o jsonpath='{.status.currentPrimary}' 2>/dev/null || true)"
            ;;
        zalando)
            pod="$(kubectl -n "$NAMESPACE" get pods \
                -l application=spilo,cluster-name=zalando,spilo-role=master \
                -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
            ;;
        percona)
            pod="$(kubectl -n "$NAMESPACE" get pods \
                -l postgres-operator.crunchydata.com/cluster=percona,postgres-operator.crunchydata.com/role=primary \
                -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
            ;;
        stackgres)
            # Patroni 4 помечает лидера role=primary, старые версии — role=master.
            pod="$(kubectl -n "$NAMESPACE" get pods \
                -l app=StackGresCluster,stackgres.io/cluster-name=stackgres,role=primary \
                -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
            if [[ -z "$pod" ]]; then
                pod="$(kubectl -n "$NAMESPACE" get pods \
                    -l app=StackGresCluster,stackgres.io/cluster-name=stackgres,role=master \
                    -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
            fi
            ;;
    esac
    [[ -n "$pod" ]] || die "не удалось определить primary у $variant"
    if [[ "$pod" == *$'\n'* ]]; then
        die "$variant: найдено несколько primary: $(echo "$pod" | tr '\n' ' ')"
    fi
    data_pods "$variant" | grep -qx "$pod" ||
        die "$variant: primary '$pod' не найден среди подов данных"
    printf '%s' "$pod"
}

replica_pods() {
    local variant="$1" primary="$2" pod
    while IFS= read -r pod; do
        [[ -z "$pod" || "$pod" == "$primary" ]] && continue
        printf '%s\n' "$pod"
    done < <(data_pods "$variant")
}

node_zones() {
    kubectl get nodes \
        -o jsonpath='{range .items[*]}{.metadata.labels.topology\.kubernetes\.io/zone}{"\n"}{end}' |
        sort -u | sed '/^$/d'
}

pod_role_label() {
    case "$1" in
        cnpg) echo "cnpg.io/instanceRole" ;;
        zalando) echo "spilo-role" ;;
        percona) echo "postgres-operator.crunchydata.com/role" ;;
        stackgres) echo "role" ;;
    esac
}

# Таблица «под → узел → зона → роль»: без неё primary-partition и
# zone-partition могут изолировать весь кластер и ничего не проверить.
spread_rows() {
    local variant="$1" role_label
    role_label="$(pod_role_label "$variant")"
    kubectl -n "$NAMESPACE" get pods \
        -l "$(variant_label_selector "$variant")" -o json |
    jq -r --arg role "$role_label" \
        '.items[] | [.metadata.name, .spec.nodeName,
          (.metadata.labels[$role] // "unknown")] | @tsv' |
    while IFS=$'\t' read -r pod node role; do
        [[ -z "$pod" ]] && continue
        zone="$(kubectl get node "$node" \
            -o jsonpath='{.metadata.labels.topology\.kubernetes\.io/zone}' 2>/dev/null || true)"
        printf '%s\t%s\t%s\t%s\n' "$pod" "$node" "${zone:-unknown}" "${role:-unknown}"
    done
}

preflight_spread() {
    local variant="$1" mode="${2:-general}" rows primary_zone="" total=0 in_zone=0
    local zone primary="" pod node role replica_outside=0
    rows="$(spread_rows "$variant")"
    [[ -n "$rows" ]] || die "$variant: не удалось получить поды для preflight"

    info "$variant: раскладка под → узел → зона → роль"
    printf '%-42s %-28s %-18s %s\n' POD NODE ZONE ROLE
    while IFS=$'\t' read -r pod node zone role; do
        printf '%-42s %-28s %-18s %s\n' "$pod" "$node" "$zone" "$role"
        total=$(( total + 1 ))
        case "$role" in
            primary|master) primary="$pod"; primary_zone="$zone" ;;
        esac
    done <<< "$rows"

    [[ -n "$primary" ]] || die "$variant: в раскладке нет primary (роль не определилась)"
    while IFS=$'\t' read -r pod node zone role; do
        case "$role" in
            primary|master) ;;
            *)
                [[ "$zone" != "$primary_zone" ]] && replica_outside=$(( replica_outside + 1 ))
                ;;
        esac
        if [[ "$mode" == "zone" && "$zone" == "${3:-}" ]]; then
            in_zone=$(( in_zone + 1 ))
        fi
    done <<< "$rows"

    if (( replica_outside == 0 )); then
        if (( FORCE )); then
            echo "предупреждение: у $variant нет реплики вне зоны primary ($primary_zone); --force" >&2
        else
            die "$variant: все реплики в одной зоне с primary ($primary_zone) — эксперимент бессмысленен, повторите с --force"
        fi
    fi

    if [[ "$mode" == "zone" ]]; then
        local zone_arg="${3:-}"
        local zone_total
        zone_total="$(awk -F'\t' -v z="$zone_arg" '$3 == z {count++} END {print count+0}' <<< "$rows")"
        if (( zone_total == total )); then
            if (( FORCE )); then
                echo "предупреждение: зона $zone_arg содержит весь кластер $variant; --force" >&2
            else
                die "$variant: в зоне $zone_arg находятся все поды кластера — это не проверка отказа зоны, повторите с --force"
            fi
        fi
    fi
}

wait_finished() {
    local kind="$1" name="$2" timeout="$3"
    local deadline=$(( SECONDS + timeout )) phase=""
    while (( SECONDS < deadline )); do
        phase="$(kubectl -n "$NAMESPACE" get "$kind" "$name" \
            -o jsonpath='{.status.experiment.phase}' 2>/dev/null || true)"
        case "$phase" in
            Finished | Failed)
                info "$kind/$name: $phase"
                return 0
                ;;
        esac
        sleep 5
    done
    echo "эксперимент $kind/$name не завершился за ${timeout}s (phase='$phase')" >&2
    echo "посмотрите: kubectl -n $NAMESPACE describe $kind $name" >&2
    return 1
}

apply_and_wait() {
    local kind="$1" name="$2" wait_seconds="$3"
    kubectl apply -f -
    wait_finished "$kind" "$name" "$wait_seconds"
}

cmd_pod_kill() {
    local variant="${1:-}" pod name
    [[ -n "$variant" ]] || die "pod-kill: нужен вариант"
    check_variant "$variant"
    preflight_spread "$variant"
    pod="$(primary_pod "$variant")"
    name="$(unique_name pod-kill "$variant")"
    info "$variant: pod-kill $pod"
    apply_and_wait podchaos "$name" 120 <<EOF
apiVersion: chaos-mesh.org/v1alpha1
kind: PodChaos
metadata:
  name: $name
  namespace: $NAMESPACE
spec:
  action: pod-kill
  mode: one
  selector:
    namespaces: [$NAMESPACE]
    pods:
      $NAMESPACE: ["$pod"]
EOF
}

cmd_pod_failure() {
    local variant="${1:-}" duration pod name seconds
    [[ -n "$variant" ]] || die "pod-failure: нужен вариант"
    check_variant "$variant"
    duration="$(normalize_duration "${2:-$DEFAULT_DURATION}")"
    seconds="$(duration_seconds "$duration")"
    pod="$(primary_pod "$variant")"
    name="$(unique_name pod-failure "$variant")"
    info "$variant: pod-failure $pod на $duration"
    apply_and_wait podchaos "$name" $(( seconds + 120 )) <<EOF
apiVersion: chaos-mesh.org/v1alpha1
kind: PodChaos
metadata:
  name: $name
  namespace: $NAMESPACE
spec:
  action: pod-failure
  mode: one
  duration: $duration
  selector:
    namespaces: [$NAMESPACE]
    pods:
      $NAMESPACE: ["$pod"]
EOF
}

cmd_primary_partition() {
    local variant="${1:-}" duration primary replicas name seconds
    [[ -n "$variant" ]] || die "primary-partition: нужен вариант"
    check_variant "$variant"
    preflight_spread "$variant"
    duration="$(normalize_duration "${2:-$DEFAULT_DURATION}")"
    seconds="$(duration_seconds "$duration")"
    primary="$(primary_pod "$variant")"
    replicas="$(replica_pods "$variant" "$primary")"
    [[ -n "$replicas" ]] || die "$variant: не найдено реплик для изоляции primary"
    name="$(unique_name primary-partition "$variant")"
    info "$variant: primary $primary изолирован от реплик на $duration"
    kubectl apply -f - <<EOF
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata:
  name: $name
  namespace: $NAMESPACE
spec:
  action: partition
  mode: all
  duration: $duration
  direction: both
  selector:
    namespaces: [$NAMESPACE]
    pods:
      $NAMESPACE: ["$primary"]
  target:
    mode: all
    selector:
      namespaces: [$NAMESPACE]
      pods:
        $NAMESPACE: $(echo "$replicas" | json_list)
EOF
    # Изолированная реплика не должна добирать WAL из S3: иначе receive_lsn
    # замирает, а replay_lsn продолжает расти (issue #67). Режем трафик
    # реплик к объектному хранилищу отдельным экспериментом.
    info "$variant: реплики изолированы от S3 $S3_ENDPOINT на $duration"
    apply_and_wait networkchaos "$name-s3" $(( seconds + 120 )) <<EOF
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata:
  name: $name-s3
  namespace: $NAMESPACE
spec:
  action: partition
  mode: all
  duration: $duration
  direction: both
  externalTargets:
$(s3_targets "$S3_ENDPOINT")
  selector:
    namespaces: [$NAMESPACE]
    pods:
      $NAMESPACE: $(echo "$replicas" | json_list)
EOF
    wait_finished networkchaos "$name" $(( seconds + 120 ))
}

# zone-partition изолирует только сеть подов: API server и kubelet остаются
# доступны, диски и узлы живы. Это проверка потери связи primary с репликами,
# а не отказ зоны. Отказ железа зоны — yc compute instance stop с выключенным
# auto_repair, см. README.
cmd_zone_partition() {
    local zone="${1:-}" duration seconds name other docs="" doc
    [[ -n "$zone" ]] || die "zone-partition: нужна зона, например ru-central1-a"
    duration="$(normalize_duration "${2:-$DEFAULT_DURATION}")"
    seconds="$(duration_seconds "$duration")"
    name="$(unique_name zone-partition "$zone")"

    local zones
    zones="$(node_zones)"
    [[ -n "$zones" ]] || die "не удалось получить зоны узлов"
    echo "$zones" | grep -qx "$zone" ||
        die "зоны '$zone' нет среди узлов: $(echo "$zones" | tr '\n' ' ')"

    # Проверяем spread всех вариантов: если в изолируемой зоне лежит весь
    # кластер, эксперимент проверяет только его изоляцию, а не отказ зоны.
    local variant
    for variant in $VARIANTS; do
        preflight_spread "$variant" zone "$zone"
    done

    for other in $zones; do
        [[ "$other" == "$zone" ]] && continue
        doc="$(cat <<EOF
---
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata:
  name: $name-$other
  namespace: $NAMESPACE
spec:
  action: partition
  mode: all
  duration: $duration
  direction: both
  selector:
    namespaces: [$NAMESPACE]
    nodeSelectors:
      topology.kubernetes.io/zone: $zone
  target:
    mode: all
    selector:
      namespaces: [$NAMESPACE]
      nodeSelectors:
        topology.kubernetes.io/zone: $other
EOF
)"
        docs="${docs}${doc}"$'\n'
    done

    info "поды зоны $zone изолированы от подов других зон на $duration"
    info "это сетевая изоляция, а не отказ зоны: узлы, kubelet, API server и диски живы"
    echo "$docs" | kubectl apply -f -
    # WAL-архив выносим за пределы изоляции: иначе поды добирают WAL из S3,
    # и lag не показывает потерю связи (issue #67).
    info "поды зоны $zone изолированы от S3 $S3_ENDPOINT на $duration"
    apply_and_wait networkchaos "$name-s3" $(( seconds + 120 )) <<EOF
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata:
  name: $name-s3
  namespace: $NAMESPACE
spec:
  action: partition
  mode: all
  duration: $duration
  direction: both
  externalTargets:
$(s3_targets "$S3_ENDPOINT")
  selector:
    namespaces: [$NAMESPACE]
    nodeSelectors:
      topology.kubernetes.io/zone: $zone
EOF
    for other in $zones; do
        [[ "$other" == "$zone" ]] && continue
        wait_finished networkchaos "$name-$other" $(( seconds + 120 ))
    done
}

cmd_delay() {
    local variant="${1:-}" latency="${2:-50ms}" duration seconds name labels
    [[ -n "$variant" ]] || die "delay: нужен вариант"
    check_variant "$variant"
    duration="$(normalize_duration "${3:-$DEFAULT_DURATION}")"
    seconds="$(duration_seconds "$duration")"
    labels="$(variant_labels_yaml "$variant")"
    name="$(unique_name delay "$variant")"
    info "$variant: задержка $latency на всех подах данных, $duration"
    apply_and_wait networkchaos "$name" $(( seconds + 120 )) <<EOF
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata:
  name: $name
  namespace: $NAMESPACE
spec:
  action: delay
  mode: all
  duration: $duration
  direction: both
  selector:
    namespaces: [$NAMESPACE]
    labelSelectors: $labels
  delay:
    latency: "$latency"
    jitter: "10ms"
    correlation: "100"
EOF
}

cmd_stress() {
    local variant="${1:-}" duration seconds primary name
    [[ -n "$variant" ]] || die "stress: нужен вариант"
    check_variant "$variant"
    duration="$(normalize_duration "${2:-$DEFAULT_DURATION}")"
    seconds="$(duration_seconds "$duration")"
    primary="$(primary_pod "$variant")"
    name="$(unique_name stress "$variant")"
    info "$variant: давление CPU на primary $primary, $duration"
    apply_and_wait stresschaos "$name" $(( seconds + 120 )) <<EOF
apiVersion: chaos-mesh.org/v1alpha1
kind: StressChaos
metadata:
  name: $name
  namespace: $NAMESPACE
spec:
  mode: one
  duration: $duration
  selector:
    namespaces: [$NAMESPACE]
    pods:
      $NAMESPACE: ["$primary"]
  stressors:
    cpu:
      workers: 2
      load: 80
EOF
}

# Селекторы подов пулеров. Родные пулеры живут под метками операторов,
# внешний PgDog — под метками своего Helm-чарта. У StackGres пулер — sidecar
# в поде с базой, отдельного пода нет: его убийство проверяется pod-kill
# варианта.
pooler_label_selector() {
    case "$1" in
        pgdog)
            echo "app.kubernetes.io/name=pgdog,app.kubernetes.io/instance=pgdog"
            ;;
        cnpg)
            echo "cnpg.io/poolerName=cnpg-pooler"
            ;;
        zalando)
            echo "application=db-connection-pooler,cluster-name=zalando"
            ;;
        percona)
            echo "postgres-operator.crunchydata.com/cluster=percona,postgres-operator.crunchydata.com/role=pgbouncer"
            ;;
    esac
}

cmd_pooler_kill() {
    local target="${1:-}" selector pods pod name
    [[ -n "$target" ]] || die "pooler-kill: нужен пулер: pgdog | cnpg | zalando | percona"
    selector="$(pooler_label_selector "$target")"
    [[ -n "$selector" ]] ||
        die "pooler-kill: у '$target' нет отдельных подов пулера (у StackGres pgBouncer — sidecar, используйте pod-kill stackgres)"
    pods="$(kubectl -n "$NAMESPACE" get pods -l "$selector" \
        -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}')"
    [[ -n "$pods" ]] ||
        die "pooler-kill: поды пулера '$target' не найдены по селектору $selector"
    # mode: one в PodChaos выбирает один под из списка случайно, поэтому имя
    # пода здесь только для лога: клиент должен пережить потерю любой
    # реплики пулера, а не конкретной.
    pod="$(printf '%s\n' "$pods" | head -1)"
    name="$(unique_name pooler-kill "$target")"
    info "$target: убиваю под пулера (из $(printf '%s\n' "$pods" | wc -l | tr -d ' '), например $pod)"
    apply_and_wait podchaos "$name" 120 <<EOF
apiVersion: chaos-mesh.org/v1alpha1
kind: PodChaos
metadata:
  name: $name
  namespace: $NAMESPACE
spec:
  action: pod-kill
  mode: one
  selector:
    namespaces: [$NAMESPACE]
    pods:
      $NAMESPACE: $(printf '%s\n' "$pods" | json_list)
EOF
}

cmd_status() {
    require_chaos_mesh
    kubectl -n "$NAMESPACE" get podchaos,networkchaos,stresschaos \
        -o custom-columns='KIND:.kind,NAME:.metadata.name,PHASE:.status.experiment.phase' \
        --ignore-not-found
}

cmd_cleanup() {
    require_chaos_mesh
    info "удаляю эксперименты в $NAMESPACE"
    kubectl -n "$NAMESPACE" delete \
        podchaos,networkchaos,stresschaos,iochaos,timechaos,dnschaos,httpchaos,blockchaos,jvmchaos \
        --all --ignore-not-found
}

main() {
    local command="${1:-help}"
    case "$command" in
        help | -h | --help)
            usage
            ;;
        status)
            cmd_status
            ;;
        cleanup)
            require_e2e_context
            cmd_cleanup
            ;;
        pod-kill | pod-failure | primary-partition | zone-partition | delay | stress | pooler-kill)
            require_e2e_context
            require_chaos_mesh
            shift
            # --force можно ставить в любом месте после команды.
            local -a rest=()
            local arg
            for arg in "$@"; do
                if [[ "$arg" == "--force" ]]; then
                    FORCE=1
                else
                    rest+=("$arg")
                fi
            done
            "cmd_${command//-/_}" "${rest[@]}"
            ;;
        *)
            usage >&2
            die "неизвестный сценарий '$command'"
            ;;
    esac
}

main "$@"
