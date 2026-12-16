#!/usr/bin/env bash
set -euo pipefail

# Крок 2 лабораторної роботи 3 (адаптація для k3d, варіант 21): одна команда розгортання стенду.
# Варіант 21: max реплік = 3, requests/limits CPU = 500m/1, кластер k3d, цільове CPU = 50%,
# рівень стрибка = 2.5 * X(1), додаткова вимога Д1, ресурс = /shifts, розмір пулу = 5.
#
# Усі звернення до кластера йдуть з явним --context k3d-<Cluster>: без цього kubectl пішов би
# у поточний контекст kubeconfig, тобто в будь-який сторонній кластер.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

CLUSTER="${CLUSTER:-hpc}"
K3D_CONFIG="${K3D_CONFIG:-k8s/k3d-cluster.yaml}"
IMAGE="${IMAGE:-shifts:lab3}"

# Параметри варіанта 21
MAX_REPLICAS="${MAX_REPLICAS:-3}"
CPU_REQUEST="${CPU_REQUEST:-500m}"
CPU_LIMIT="${CPU_LIMIT:-1}"
TARGET_CPU_UTILIZATION="${TARGET_CPU_UTILIZATION:-50}"
JUMP_FACTOR="${JUMP_FACTOR:-2.5}"
TARGET_PATH="${TARGET_PATH:-/shifts}"
POOL_SIZE="${POOL_SIZE:-5}"
SKIP_MONITORING="${SKIP_MONITORING:-0}"

CTX="k3d-${CLUSTER}"

# Експортуємо параметри варіанта 21 у середовище, щоб наступні кроки/скрипти могли їх зчитати
export VAR21_CLUSTER="$CLUSTER"
export VAR21_MAX_REPLICAS="$MAX_REPLICAS"
export VAR21_CPU_REQUEST="$CPU_REQUEST"
export VAR21_CPU_LIMIT="$CPU_LIMIT"
export VAR21_TARGET_CPU_PCT="$TARGET_CPU_UTILIZATION"
export VAR21_JUMP_FACTOR="$JUMP_FACTOR"
export VAR21_TARGET_PATH="$TARGET_PATH"
export VAR21_POOL_SIZE="$POOL_SIZE"
export VAR21_REQ_D1="1"

need_tool() {
  local name="$1"
  if ! command -v "$name" >/dev/null 2>&1; then
    echo "Помилка: у PATH немає $name" >&2
    exit 1
  fi
}

kctl() {
  kubectl --context "$CTX" "$@"
}

for t in docker k3d kubectl helm; do
  need_tool "$t"
done

if [[ ! -f "$K3D_CONFIG" ]]; then
  echo "Помилка: не знайдено конфігурацію кластера k3d: $K3D_CONFIG" >&2
  exit 1
fi

# 0. пароль бази беремо з .env: в образі, ConfigMap і репозиторії його немає
if [[ ! -f ".env" ]]; then
  echo "Помилка: .env немає: скопіюйте .env.example у .env і задайте POSTGRES_PASSWORD" >&2
  exit 1
fi

PW="$(
  grep -E '^\s*POSTGRES_PASSWORD\s*=' .env \
    | head -n 1 \
    | sed -E 's/^\s*POSTGRES_PASSWORD\s*=\s*//; s/\r$//' \
    | sed -E 's/^"(.*)"$/\1/; s/^'\''(.*)'\''$/\1/; s/[[:space:]]+$//'
)"

if [[ -z "$PW" ]]; then
  echo "Помилка: у .env немає рядка POSTGRES_PASSWORD" >&2
  exit 1
fi
if [[ "$PW" == "change-me" ]]; then
  echo "Помилка: у .env лишився POSTGRES_PASSWORD=change-me" >&2
  exit 1
fi

# 1. кластер k3d
RAW_CLUSTERS="$(k3d cluster list -o json)"
CLUSTER_EXISTS=0

if [[ -n "$RAW_CLUSTERS" ]]; then
  if command -v python3 >/dev/null 2>&1; then
    if python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(1)
target = sys.argv[1]
if isinstance(data, list) and any(isinstance(item, dict) and item.get("name") == target for item in data):
    sys.exit(0)
sys.exit(1)
' "$CLUSTER"; then
      CLUSTER_EXISTS=1
    fi
  else
    if printf '%s' "$RAW_CLUSTERS" | grep -qE "\"name\"[[:space:]]*:[[:space:]]*\"${CLUSTER}\""; then
      CLUSTER_EXISTS=1
    fi
  fi
fi

if [[ "$CLUSTER_EXISTS" -eq 0 ]]; then
  echo "== створюю кластер k3d '$CLUSTER' (варіант 21: 1 server + 2 agents)"
  k3d cluster create --config "$K3D_CONFIG"
else
  echo "== кластер k3d '$CLUSTER' вже існує"
fi

# запобіжник: далі працюємо лише з цим кластером
kubectl config use-context "$CTX" >/dev/null
CURRENT_CTX="$(kubectl config current-context | tr -d '\r\n')"
if [[ "$CURRENT_CTX" != "$CTX" ]]; then
  echo "Помилка: поточний контекст '$CURRENT_CTX', а не '$CTX': розгортання зупинено" >&2
  exit 1
fi

# 2. мітка role=infra на серверному вузлі k3d: на цей вузол ідуть база і моніторинг
INFRA_NODE="$(kctl get nodes -l "node-role.kubernetes.io/master" -o jsonpath="{.items[0].metadata.name}" | tr -d '\r\n')"
if [[ -z "$INFRA_NODE" ]]; then
  INFRA_NODE="$(kctl get nodes -l "node-role.kubernetes.io/control-plane" -o jsonpath="{.items[0].metadata.name}" | tr -d '\r\n')"
fi
if [[ -z "$INFRA_NODE" ]]; then
  echo "Помилка: у кластері k3d '$CLUSTER' не знайдено вузол server/control-plane" >&2
  exit 1
fi
kctl label node "$INFRA_NODE" "role=infra" --overwrite

# 3. збірка та імпорт образів у кластер k3d
echo "== збираю образ $IMAGE"
docker build -t "$IMAGE" .
k3d image import "$IMAGE" -c "$CLUSTER"

# 4. namespace, Secret, ConfigMap параметрів варіанта 21, схема і маніфести
kctl apply -f k8s/base/00-namespace.yaml

kctl create secret generic db-secret -n shifts \
  --from-literal="POSTGRES_PASSWORD=$PW" \
  --dry-run=client -o yaml | kctl apply -f -

kctl create configmap variant21-config -n shifts \
  --from-literal="MAX_REPLICAS=$MAX_REPLICAS" \
  --from-literal="CPU_REQUEST=$CPU_REQUEST" \
  --from-literal="CPU_LIMIT=$CPU_LIMIT" \
  --from-literal="TARGET_CPU_UTILIZATION=$TARGET_CPU_UTILIZATION" \
  --from-literal="JUMP_FACTOR=$JUMP_FACTOR" \
  --from-literal="TARGET_PATH=$TARGET_PATH" \
  --from-literal="POOL_SIZE=$POOL_SIZE" \
  --from-literal="REQUIREMENT_D1=true" \
  --dry-run=client -o yaml | kctl apply -f -

kctl create configmap db-schema -n shifts \
  --from-file="schema.sql=db/schema.sql" \
  --dry-run=client -o yaml | kctl apply -f -

# Job незмінний після створення, тому перед повторним застосуванням його видаляємо
kctl delete job db-migrate -n shifts --ignore-not-found
kctl apply -f k8s/base

# Застосовуємо ресурси/ліміти/HPA варіанта 21, якщо відповідні маніфести існують у репозиторії
for opt_manifest in \
  "k8s/variants/variant21.yaml" \
  "k8s/variant21/hpa.yaml" \
  "k8s/variant21/deployment-patch.yaml"
do
  if [[ -f "$opt_manifest" ]]; then
    kctl apply -f "$opt_manifest"
  fi
done

echo "== чекаю базу і міграцію"
kctl rollout status statefulset/db -n shifts --timeout=300s
kctl wait --for=condition=complete job/db-migrate -n shifts --timeout=300s
kctl rollout status deployment/web -n shifts --timeout=300s

# 5. моніторинг
if [[ "$SKIP_MONITORING" == "0" || "$SKIP_MONITORING" == "false" || "$SKIP_MONITORING" == "False" ]]; then
  echo "== metrics-server"
  if ! kctl get deployment metrics-server -n kube-system >/dev/null 2>&1; then
    kctl apply -f "https://github.com/kubernetes-sigs/metrics-server/releases/download/v0.7.2/components.yaml"
  fi

  # У k3s/k3d kubelet може віддавати метрики з самопідписаним сертифікатом
  ARGS_NOW="$(kctl get deployment metrics-server -n kube-system -o jsonpath="{.spec.template.spec.containers[0].args}")"
  if [[ "$ARGS_NOW" != *"--kubelet-insecure-tls"* ]]; then
    if [[ -f "k8s/monitoring/metrics-server-insecure-tls.patch.json" ]]; then
      kctl patch deployment metrics-server -n kube-system --type=json \
        --patch-file "k8s/monitoring/metrics-server-insecure-tls.patch.json"
    else
      kctl patch deployment metrics-server -n kube-system --type=strategic \
        --patch '{"spec":{"template":{"spec":{"containers":[{"name":"metrics-server","args":["--kubelet-insecure-tls"]}]}}}}'
    fi
  fi
  kctl rollout status deployment/metrics-server -n kube-system --timeout=300s

  echo "== kube-prometheus-stack і postgres-exporter"
  helm repo add prometheus-community https://prometheus-community.github.io/helm-charts >/dev/null 2>&1 || true
  helm repo update prometheus-community >/dev/null 2>&1 || true

  helm upgrade --install monitoring prometheus-community/kube-prometheus-stack \
    --kube-context "$CTX" -n monitoring --create-namespace \
    -f k8s/monitoring/kube-prometheus-stack.values.yaml --wait --timeout 15m

  helm upgrade --install pg-exporter prometheus-community/prometheus-postgres-exporter \
    --kube-context "$CTX" -n shifts \
    -f k8s/monitoring/postgres-exporter.values.yaml --wait --timeout 5m

  kctl apply -f k8s/monitoring/web-podmonitor.yaml
  kctl apply -f k8s/monitoring/worker-podmonitor.yaml
fi

echo ""
echo "стенд готовий (k3d, варіант 21: maxReplicas=$MAX_REPLICAS, CPU=$CPU_REQUEST/$CPU_LIMIT, targetCPU=$TARGET_CPU_UTILIZATION%, jump=${JUMP_FACTOR}x, path=$TARGET_PATH, pool=$POOL_SIZE, D1):"
echo "  сервіс     http://127.0.0.1:8080/shifts"
echo "  Prometheus http://127.0.0.1:9090"
kctl get pods -n shifts -o wide