#!/usr/bin/env bash
set -uo pipefail

# Самоперевірка стенду ЛР3 (кроки 1-5 і додаткова вимога Д1, варіант 21).
# Нічого не змінює, окрім тимчасового запису в базу і тимчасових реплік web:
# перевірка персистентності видаляє под db-0, перевірка Д1 масштабує web до 3 реплік.
#
#   ./scripts/lab3_selfcheck.sh            повна перевірка
#   ./scripts/lab3_selfcheck.sh --quick    без видалення пода бази і без масштабування

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

CLUSTER="${CLUSTER:-hpc}"
WEB_PORT="${WEB_PORT:-8080}"
PROM_PORT="${PROM_PORT:-9090}"
REPLICAS="${REPLICAS:-3}"
QUICK="${QUICK:-0}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --quick|-Quick|-quick)
      QUICK=1
      shift
      ;;
    --cluster)
      CLUSTER="$2"
      shift 2
      ;;
    --web-port)
      WEB_PORT="$2"
      shift 2
      ;;
    --prom-port)
      PROM_PORT="$2"
      shift 2
      ;;
    --replicas)
      REPLICAS="$2"
      shift 2
      ;;
    *)
      shift
      ;;
  esac
done

CTX="k3d-${CLUSTER}"
PASSED=0
FAILED=0

C_GREEN='\033[0;32m'
C_RED='\033[0;31m'
C_YELLOW='\033[1;33m'
C_CYAN='\033[0;36m'
C_RESET='\033[0m'

say_result() {
  local n="$1"
  local title="$2"
  local ok="$3"
  local got="$4"
  local want="$5"

  if [[ "$ok" -eq 1 ]]; then
    PASSED=$((PASSED + 1))
    printf "${C_GREEN}[%2s] ПРОЙДЕНО  %s${C_RESET}\n" "$n" "$title"
  else
    FAILED=$((FAILED + 1))
    printf "${C_RED}[%2s] НЕ ПРОЙДЕНО  %s${C_RESET}\n" "$n" "$title"
    printf "      мало бути: %s\n" "$want"
  fi
  if [[ -n "$got" ]]; then
    printf "      вийшло:   %s\n" "$got"
  fi
}

kctl() {
  kubectl --context "$CTX" "$@" 2>&1 || true
}

# Після перестворення пода бази сервіс кілька секунд віддає 500: у пулі лишаються обірвані
# зʼєднання (psycopg.errors.AdminShutdown). Readiness виводить под із Service, пул оновлюється,
# і сервіс відповідає знову. Чекаємо на це перед перевіркою CRUD.
wait_service() {
  local url="$1"
  local timeout_sec="${2:-120}"
  local deadline=$((SECONDS + timeout_sec))

  while ((SECONDS < deadline)); do
    local code
    code="$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 "$url" || true)"
    if [[ "$code" == "200" ]]; then
      return 0
    fi
    sleep 3
  done
  return 1
}

printf "${C_CYAN}== самоперевірка стенду ЛР3, контекст %s${C_RESET}\n" "$CTX"

# 1. вузли і мітка role=infra
NODES="$(kctl get nodes -o "jsonpath={range .items[*]}{.metadata.name}={.metadata.labels.role}{' '}{end}")"
READY_COUNT="$(kctl get nodes --no-headers | awk '$2 ~ /^Ready/' | wc -l | tr -d '[:space:]')"
OK1=0
if [[ "$READY_COUNT" -eq 3 && "$NODES" == *"control-plane=infra"* ]]; then
  OK1=1
fi
say_result 1 "три вузли Ready, control-plane з міткою role=infra" "$OK1" "$NODES" "3 вузли Ready, ${CLUSTER}-control-plane=infra"

# 2. перенаправлення портів
PORTS="$(docker port "${CLUSTER}-control-plane" 2>&1 | tr '\n' ' ' || true)"
OK2=0
if [[ "$PORTS" == *"30080/tcp -> 127.0.0.1:${WEB_PORT}"* && "$PORTS" == *"30090/tcp -> 127.0.0.1:${PROM_PORT}"* ]]; then
  OK2=1
fi
say_result 2 "перенаправлення портів NodePort на хост" "$OK2" "$PORTS" "30080 -> ${WEB_PORT}, 30090 -> ${PROM_PORT}"

# 3. стан усіх подів
BAD_PODS="$(kctl get pods -A --no-headers | awk '$0 !~ /Running/ && $0 !~ /Completed/ {print}' | paste -sd ' | ' - || true)"
OK3=0
if [[ -z "$BAD_PODS" ]]; then
  OK3=1
fi
say_result 3 "немає подів поза станами Running і Completed" "$OK3" "$BAD_PODS" "порожній перелік"

# 4. база на вузлі role=infra
DB_NODE="$(kctl get pod db-0 -n shifts -o "jsonpath={.spec.nodeName}" | tr -d '[:space:]')"
INFRA_NODE="$(kctl get nodes -l role=infra -o "jsonpath={.items[0].metadata.name}" | tr -d '[:space:]')"
OK4=0
if [[ -n "$DB_NODE" && "$DB_NODE" == "$INFRA_NODE" ]]; then
  OK4=1
fi
say_result 4 "под бази на вузлі з міткою role=infra" "$OK4" "$DB_NODE" "$INFRA_NODE"

# 5. max_connections
MAX_CONN="$(kctl exec -n shifts db-0 -- psql -U shifts -d shifts -tAc "show max_connections" | tr -d '[:space:]')"
OK5=0
if [[ "$MAX_CONN" == "100" ]]; then
  OK5=1
fi
say_result 5 "max_connections бази" "$OK5" "$MAX_CONN" "100"

# 6. персистентність даних після видалення пода
if [[ "$QUICK" -eq 1 ]]; then
  printf "${C_YELLOW}[ 6] ПРОПУЩЕНО  персистентність бази (--quick)${C_RESET}\n"
else
  kctl exec -n shifts db-0 -- psql -U shifts -d shifts -tAc \
    "insert into shifts (doctor, department, shift_date, beginning_time, duration, shift_type) values ('Watson', 'surgery', current_date, '16:38', 7, 'all-day')" >/dev/null
  kctl delete pod db-0 -n shifts >/dev/null
  kctl rollout status statefulset/db -n shifts --timeout=300s >/dev/null
  CNT="$(kctl exec -n shifts db-0 -- psql -U shifts -d shifts -tAc \
    "select count(*) from shifts where doctor = 'Watson'" | tr -d '[:space:]')"
  kctl exec -n shifts db-0 -- psql -U shifts -d shifts -tAc \
    "delete from shifts where doctor = 'Watson'" >/dev/null
  OK6=0
  if [[ "$CNT" == "1" ]]; then
    OK6=1
  fi
  say_result 6 "дані збереглися після видалення пода бази" "$OK6" "$CNT" "1"
fi

# 7. поля replicas немає в маніфесті
WEB_MANIFEST="k8s/base/21-web-deployment.yaml"
if [[ ! -f "$WEB_MANIFEST" && -f "k8s/base/21-web-deployment.yaml" ]]; then
  WEB_MANIFEST="k8s/base/21-web-deployment.yaml"
fi
HAS_REPLICAS="$(grep -E '^[[:space:]]*replicas:' "$WEB_MANIFEST" 2>&1 || true)"
OK7=0
if [[ -z "$HAS_REPLICAS" ]]; then
  OK7=1
fi
say_result 7 "у маніфесті web немає поля replicas" "$OK7" "$HAS_REPLICAS" "нічого не знайдено"

# 8. ресурси контейнера web
RES="$(kctl get deployment web -n shifts -o "jsonpath={.spec.template.spec.containers[0].resources}")"
OK8=0
if [[ "$RES" == *'"cpu":"500m"'* && "$RES" == *'"cpu":"1"'* && "$RES" == *'"memory":"768Mi"'* ]]; then
  OK8=1
fi
say_result 8 "ресурси web: requests 500m, limits 1 CPU і 768Mi" "$OK8" "$RES" "requests.cpu 500m, limits.cpu 1, limits.memory 768Mi"

# 9. проби і коректна зупинка
RP="$(kctl get deployment web -n shifts -o "jsonpath={.spec.template.spec.containers[0].readinessProbe}")"
LP="$(kctl get deployment web -n shifts -o "jsonpath={.spec.template.spec.containers[0].livenessProbe}")"
LC="$(kctl get deployment web -n shifts -o "jsonpath={.spec.template.spec.containers[0].lifecycle}")"
GR="$(kctl get deployment web -n shifts -o "jsonpath={.spec.template.spec.terminationGracePeriodSeconds}" | tr -d '[:space:]')"
OK9=0
if [[ "$RP" == *'"path":"/healthz"'* && "$RP" == *'"timeoutSeconds":3'* && \
      "$RP" == *'"periodSeconds":5'* && "$RP" == *'"failureThreshold":3'* && \
      "$LP" == *'"path":"/livez"'* && "$LC" == *'"seconds":5'* && "$GR" == "15" ]]; then
  OK9=1
fi
say_result 9 "readiness /healthz 3-5-3, liveness /livez, preStop 5 с, grace 15 с" "$OK9" "$RP | $LC | grace=$GR" \
  "/healthz з timeout 3, period 5, failureThreshold 3; /livez; preStop sleep 5; grace 15"

# 10. пароль лише в Secret
CM_YAML="$(kctl get configmap web-config -n shifts -o yaml)"
CM_HAS_PW=0
if printf '%s' "$CM_YAML" | grep -qiE 'password'; then
  CM_HAS_PW=1
fi
ENV_REF="$(kctl get deployment web -n shifts -o "jsonpath={.spec.template.spec.containers[0].env[?(@.name=='POSTGRES_PASSWORD')]}")"
POD_NAME_ENV="$(kctl get deployment web -n shifts -o "jsonpath={.spec.template.spec.containers[0].env[?(@.name=='POD_NAME')]}")"
GIT_IGNORED="$(git check-ignore -v .env 2>&1 || true)"
OK10=0
if [[ "$CM_HAS_PW" -eq 0 && "$ENV_REF" == *"secretKeyRef"* && "$POD_NAME_ENV" == *"metadata.name"* && "$GIT_IGNORED" == *".env"* ]]; then
  OK10=1
fi
say_result 10 "пароль лише в Secret, POD_NAME через Downward API" "$OK10" "$ENV_REF | $POD_NAME_ENV" \
  "у ConfigMap пароля немає, secretKeyRef і fieldRef на місці, .env у .gitignore"

# 11. повний цикл CRUD через NodePort із заголовком X-Pod
BASE_URL="http://127.0.0.1:${WEB_PORT}/shifts"
if ! wait_service "http://127.0.0.1:${WEB_PORT}/healthz" 120; then
  printf "      ${C_YELLOW}сервіс не відповів 200 за 120 с — CRUD нижче, найімовірніше, не пройде${C_RESET}\n"
fi

BODY='{"doctor":"Smith","department":"cardiology","shift_date":"2026-10-11","beginning_time":"14:04","duration":6,"shift_type":"day"}'
BODY_PUT='{"doctor":"Smith","department":"neurology","shift_date":"2026-10-11","beginning_time":"14:04","duration":6,"shift_type":"day"}'

TMP_HDR="$(mktemp)"
TMP_BODY="$(mktemp)"
trap 'rm -f "$TMP_HDR" "$TMP_BODY"' EXIT

STEPS=""
CRUD_OK=1

# POST
POST_CODE="$(curl -s -D "$TMP_HDR" -o "$TMP_BODY" -w "%{http_code}" -X POST "$BASE_URL" \
  -H "Content-Type: application/json" -d "$BODY" || true)"
X_POD_POST="$(grep -i '^X-Pod:' "$TMP_HDR" | tail -n 1 | cut -d':' -f2- | tr -d '\r\n' | xargs || true)"
STEPS+="POST ${POST_CODE} ${X_POD_POST}"
[[ "$POST_CODE" == "201" && "$X_POD_POST" == web-* ]] || CRUD_OK=0

ITEM_ID="$(python3 -c '
import json, sys
try:
    data = json.load(open(sys.argv[1]))
    print(data.get("id", ""))
except Exception:
    print("")
' "$TMP_BODY" 2>/dev/null || true)"

if [[ -n "$ITEM_ID" ]]; then
  # GET
  GET_CODE="$(curl -s -D "$TMP_HDR" -o "$TMP_BODY" -w "%{http_code}" "${BASE_URL}/${ITEM_ID}" || true)"
  X_POD_GET="$(grep -i '^X-Pod:' "$TMP_HDR" | tail -n 1 | cut -d':' -f2- | tr -d '\r\n' | xargs || true)"
  STEPS+=" | GET ${GET_CODE} ${X_POD_GET}"
  [[ "$GET_CODE" == "200" && "$X_POD_GET" == web-* ]] || CRUD_OK=0

  # PUT
  PUT_CODE="$(curl -s -D "$TMP_HDR" -o "$TMP_BODY" -w "%{http_code}" -X PUT "${BASE_URL}/${ITEM_ID}" \
    -H "Content-Type: application/json" -d "$BODY_PUT" || true)"
  X_POD_PUT="$(grep -i '^X-Pod:' "$TMP_HDR" | tail -n 1 | cut -d':' -f2- | tr -d '\r\n' | xargs || true)"
  STEPS+=" | PUT ${PUT_CODE} ${X_POD_PUT}"
  [[ "$PUT_CODE" == "200" && "$X_POD_PUT" == web-* ]] || CRUD_OK=0

  # DELETE
  DEL_CODE="$(curl -s -D "$TMP_HDR" -o "$TMP_BODY" -w "%{http_code}" -X DELETE "${BASE_URL}/${ITEM_ID}" || true)"
  X_POD_DEL="$(grep -i '^X-Pod:' "$TMP_HDR" | tail -n 1 | cut -d':' -f2- | tr -d '\r\n' | xargs || true)"
  STEPS+=" | DELETE ${DEL_CODE} ${X_POD_DEL}"
  [[ "$DEL_CODE" == "204" && "$X_POD_DEL" == web-* ]] || CRUD_OK=0
else
  STEPS+=" | відсутній id у відповіді POST"
  CRUD_OK=0
fi

say_result 11 "CRUD через NodePort повертає 201, 200, 200, 204 із заголовком X-Pod" "$CRUD_OK" "$STEPS" "201, 200, 200, 204 і непорожній X-Pod"

# 12. Д1: рівномірний розподіл по робочих вузлах
if [[ "$QUICK" -eq 1 ]]; then
  printf "${C_YELLOW}[12] ПРОПУЩЕНО  розподіл подів по вузлах (--quick)${C_RESET}\n"
else
  kctl scale deployment/web -n shifts --replicas="$REPLICAS" >/dev/null
  kctl rollout status deployment/web -n shifts --timeout=300s >/dev/null
  NODE_LIST="$(kctl get pods -n shifts -l app=web -o "jsonpath={range .items[*]}{.spec.nodeName}{'\n'}{end}")"
  DIST_SUMMARY="$(printf '%s\n' "$NODE_LIST" | sed '/^[[:space:]]*$/d' | sort | uniq -c | awk '{print $2"="$1}' | paste -sd ', ' - || true)"
  COUNTS_SORTED="$(printf '%s\n' "$NODE_LIST" | sed '/^[[:space:]]*$/d' | sort | uniq -c | awk '{print $1}' | sort -n || true)"
  NUM_NODES="$(printf '%s\n' "$COUNTS_SORTED" | sed '/^[[:space:]]*$/d' | wc -l | tr -d '[:space:]')"
  MIN_C="$(printf '%s\n' "$COUNTS_SORTED" | head -n 1 | tr -d '[:space:]')"
  MAX_C="$(printf '%s\n' "$COUNTS_SORTED" | tail -n 1 | tr -d '[:space:]')"
  OK12=0
  if [[ "$NUM_NODES" -eq 2 && -n "$MIN_C" && -n "$MAX_C" && $((MAX_C - MIN_C)) -le 1 ]]; then
    OK12=1
  fi
  say_result 12 "репліки web рівномірно по робочих вузлах (Д1)" "$OK12" "$DIST_SUMMARY" "два вузли, різниця не більша за 1"
fi

# 13. metrics-server
TOP_OUT="$(kctl top pods -n shifts --no-headers)"
TOP_SAMPLE="$(printf '%s\n' "$TOP_OUT" | head -n 2 | paste -sd ' | ' - || true)"
OK13=0
if [[ "$TOP_OUT" != *"error"* && "$TOP_OUT" =~ [0-9]+m ]]; then
  OK13=1
fi
say_result 13 "kubectl top pods повертає дані" "$OK13" "$TOP_SAMPLE" "рядки з CPU і памʼяттю"

# 14. ряди в Prometheus і інтервал збору
PROM_CHECKS=(
  "запити за секунду на под web|count(sum by (pod) (rate(http_requests_total{namespace=\"donors\"}[1m])))"
  "лічильник періодів CFS|count(container_cpu_cfs_periods_total{namespace=\"donors\",container=\"web\"})"
  "лічильник дроселювання CFS|count(container_cpu_cfs_throttled_periods_total{namespace=\"donors\",container=\"web\"})"
  "готові репліки Deployment|kube_deployment_status_replicas_ready{namespace=\"donors\",deployment=\"web\"}"
  "postgres-exporter|pg_up"
)

MISSING=()
for entry in "${PROM_CHECKS[@]}"; do
  label="${entry%%|*}"
  query="${entry#*|}"
  has_res="$(curl -s -G --data-urlencode "query=${query}" "http://127.0.0.1:${PROM_PORT}/api/v1/query" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
    res = d.get("data", {}).get("result", [])
    print("1" if isinstance(res, list) and len(res) > 0 else "0")
except Exception:
    print("err")
' 2>/dev/null || echo "err")"

  if [[ "$has_res" == "err" ]]; then
    MISSING+=("${label} (Prometheus недоступний)")
  elif [[ "$has_res" != "1" ]]; then
    MISSING+=("$label")
  fi
done

INTERVAL="$(kctl get prometheus -n monitoring -o "jsonpath={.items[0].spec.scrapeInterval}" | tr -d '[:space:]')"
GOT14="інтервал ${INTERVAL}"
if ((${#MISSING[@]} > 0)); then
  GOT14+=" | $(IFS=' | '; echo "${MISSING[*]}")"
fi
OK14=0
if ((${#MISSING[@]} == 0)) && [[ "$INTERVAL" == "5s" ]]; then
  OK14=1
fi
say_result 14 "у Prometheus є всі потрібні ряди, інтервал збору 5 с" "$OK14" "$GOT14" "усі ряди присутні, інтервал 5s"

# 15. HPA бачить метрики (створюється і одразу видаляється)
kctl apply -f k8s/hpa/web-hpa.yaml >/dev/null
sleep 30
HPA_LINE="$(kctl get hpa web -n shifts --no-headers | tr -s ' ')"
kctl delete hpa web -n shifts --ignore-not-found >/dev/null
OK15=0
if [[ "$HPA_LINE" =~ cpu:[[:space:]]*[0-9]+%/50% && "$HPA_LINE" != *"unknown"* ]]; then
  OK15=1
fi
say_result 15 "HPA бачить використання CPU (не <unknown>)" "$OK15" "$HPA_LINE" "cpu: N%/50%, межі 1 і ${REPLICAS}"

printf "\n${C_CYAN}ПРОЙДЕНО %d, НЕ ПРОЙДЕНО %d${C_RESET}\n" "$PASSED" "$FAILED"
if [[ "$FAILED" -gt 0 ]]; then
  exit 1
fi