# Крок 2 лабораторної роботи 3 (адаптація для k3d, варіант 21): одна команда розгортання стенду.
# Варіант 21: max реплік = 3, requests/limits CPU = 500m/1, кластер k3d, цільове CPU = 50%,
# рівень стрибка = 2.5 * X(1), додаткова вимога Д1, ресурс = /shifts, розмір пулу = 5.
#
# Усі звернення до кластера йдуть з явним --context k3d-<Cluster>: без цього kubectl пішов би
# у поточний контекст kubeconfig, тобто в будь-який сторонній кластер.
[CmdletBinding()]
param(
    [string]$Cluster = "hpc",
    [string]$K3dConfig = "k8s/k3d-cluster.yaml",
    [string]$Image = "shifts:lab3",
    # Параметри варіанта 21
    [int]$MaxReplicas = 3,
    [string]$CpuRequest = "500m",
    [string]$CpuLimit = "1",
    [int]$TargetCpuUtilization = 50,
    [double]$JumpFactor = 2.5,
    [string]$TargetPath = "/shifts",
    [int]$PoolSize = 5,
    [switch]$SkipMonitoring
)

$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

$ctx = "k3d-$Cluster"

# Експортуємо параметри варіанта 21 у середовище, щоб наступні кроки/скрипти могли їх зчитати
$env:VAR21_CLUSTER = $Cluster
$env:VAR21_MAX_REPLICAS = "$MaxReplicas"
$env:VAR21_CPU_REQUEST = $CpuRequest
$env:VAR21_CPU_LIMIT = $CpuLimit
$env:VAR21_TARGET_CPU_PCT = "$TargetCpuUtilization"
$env:VAR21_JUMP_FACTOR = "$JumpFactor"
$env:VAR21_TARGET_PATH = $TargetPath
$env:VAR21_POOL_SIZE = "$PoolSize"
$env:VAR21_REQ_D1 = "1"

function Need-Tool($name) {
    if (-not (Get-Command $name -ErrorAction SilentlyContinue)) {
        throw "у PATH немає $name"
    }
}

# Зовнішня програма і $ErrorActionPreference = "Stop": у Windows PowerShell 5.1 кожен
# рядок, який програма пише у stderr, стає помилкою і зупиняє скрипт.
function Invoke-Native($file, $arguments, $what) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $file @arguments 2>&1 | ForEach-Object { "$_" }
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
    if ($exitCode -ne 0) { throw "$what завершилося з кодом $exitCode" }
}

function Invoke-Checked($file, $arguments, $what) {
    Invoke-Native $file $arguments $what
}

function Invoke-Kubectl($arguments) {
    # kubectl.exe з розширенням: інакше ім'я функції перекриває саму програму
    Invoke-Native "kubectl.exe" (@("--context", $ctx) + $arguments) "kubectl $($arguments -join ' ')"
}

foreach ($t in @("docker", "k3d", "kubectl", "helm")) { Need-Tool $t }

if (-not (Test-Path $K3dConfig)) {
    throw "не знайдено конфігурацію кластера k3d: $K3dConfig"
}

# 0. пароль бази беремо з .env: в образі, ConfigMap і репозиторії його немає
if (-not (Test-Path .env)) {
    throw ".env немає: copy .env.example .env і задати POSTGRES_PASSWORD"
}
$m = Select-String -Path .env -Pattern '^\s*POSTGRES_PASSWORD\s*=\s*(.+?)\s*$' | Select-Object -First 1
if (-not $m) { throw "у .env немає рядка POSTGRES_PASSWORD" }
$pw = $m.Matches[0].Groups[1].Value
if ($pw -eq "change-me") { throw "у .env лишився POSTGRES_PASSWORD=change-me" }

# 1. кластер k3d
$prev = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
    $rawClusters = & k3d cluster list -o json 2>&1
    $k3dExit = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $prev
}
if ($k3dExit -ne 0) { throw "k3d cluster list завершилося з кодом $k3dExit" }

$existingNames = @()
if ($rawClusters) {
    $parsed = ($rawClusters | Out-String) | ConvertFrom-Json
    foreach ($item in @($parsed)) {
        if ($item.name) { $existingNames += "$($item.name)" }
    }
}

if ($existingNames -notcontains $Cluster) {
    Write-Host "== створюю кластер k3d '$Cluster' (варіант 21: 1 server + 2 agents)"
    Invoke-Checked "k3d" @("cluster", "create", "--config", $K3dConfig) "k3d cluster create"
} else {
    Write-Host "== кластер k3d '$Cluster' вже існує"
}

# запобіжник: далі працюємо лише з цим кластером
Invoke-Native "kubectl.exe" @("config", "use-context", $ctx) "kubectl config use-context" | Out-Null
$current = (& kubectl.exe config current-context).Trim()
if ($current -ne $ctx) {
    throw "поточний контекст '$current', а не '$ctx': розгортання зупинено"
}

# 2. мітка role=infra на серверному вузлі k3d: на цей вузол ідуть база і моніторинг
$infraNode = (& kubectl.exe --context $ctx get nodes -l "node-role.kubernetes.io/master" -o jsonpath="{.items[0].metadata.name}").Trim()
if (-not $infraNode) {
    $infraNode = (& kubectl.exe --context $ctx get nodes -l "node-role.kubernetes.io/control-plane" -o jsonpath="{.items[0].metadata.name}").Trim()
}
if (-not $infraNode) { throw "у кластері k3d '$Cluster' не знайдено вузол server/control-plane" }
Invoke-Kubectl @("label", "node", $infraNode, "role=infra", "--overwrite")

# 3. збірка та імпорт образів у кластер k3d
Write-Host "== збираю образ $Image"
Invoke-Checked "docker" @("build", "-t", $Image, ".") "docker build"
Invoke-Checked "k3d" @("image", "import", $Image, "-c", $Cluster) "k3d image import"

# ЛР4: образ воркера
Write-Host "== збираю образ $WorkerImage"
Invoke-Checked "docker" @("build", "-f", "Dockerfile.worker", "-t", $WorkerImage, ".") "docker build worker"
Invoke-Checked "k3d" @("image", "import", $WorkerImage, "-c", $Cluster) "k3d image import worker"

# 4. namespace, Secret, ConfigMap параметрів варіанта 21, схема і маніфести
Invoke-Kubectl @("apply", "-f", "k8s/base/00-namespace.yaml")

$prev = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
    & kubectl.exe --context $ctx create secret generic db-secret -n shifts `
        --from-literal=POSTGRES_PASSWORD=$pw --dry-run=client -o yaml |
        kubectl.exe --context $ctx apply -f -
    $secretExit = $LASTEXITCODE

    & kubectl.exe --context $ctx create configmap variant21-config -n shifts `
        --from-literal=MAX_REPLICAS="$MaxReplicas" `
        --from-literal=CPU_REQUEST="$CpuRequest" `
        --from-literal=CPU_LIMIT="$CpuLimit" `
        --from-literal=TARGET_CPU_UTILIZATION="$TargetCpuUtilization" `
        --from-literal=JUMP_FACTOR="$JumpFactor" `
        --from-literal=TARGET_PATH="$TargetPath" `
        --from-literal=POOL_SIZE="$PoolSize" `
        --from-literal=REQUIREMENT_D1="true" `
        --dry-run=client -o yaml |
        kubectl.exe --context $ctx apply -f -
    $varCfgExit = $LASTEXITCODE

    & kubectl.exe --context $ctx create configmap db-schema -n shifts `
        --from-file=schema.sql=db/schema.sql --dry-run=client -o yaml |
        kubectl.exe --context $ctx apply -f -
    $schemaExit = $LASTEXITCODE

} finally {
    $ErrorActionPreference = $prev
}
if ($secretExit -ne 0)  { throw "не вдалось створити Secret db-secret" }
if ($varCfgExit -ne 0)  { throw "не вдалось створити ConfigMap variant21-config" }
if ($schemaExit -ne 0)  { throw "не вдалось створити ConfigMap db-schema" }

# Job незмінний після створення, тому перед повторним застосуванням його видаляємо
Invoke-Kubectl @("delete", "job", "db-migrate", "-n", "shifts", "--ignore-not-found")
Invoke-Kubectl @("delete", "job", "db-migrate-lab4", "-n", "shifts", "--ignore-not-found")
Invoke-Kubectl @("apply", "-f", "k8s/base")

# Застосовуємо ресурси/ліміти/HPA варіанта 21, якщо відповідні маніфести існують у репозиторії
foreach ($optManifest in @(
    "k8s/variants/variant21.yaml",
    "k8s/variant21/hpa.yaml",
    "k8s/variant21/deployment-patch.yaml"
)) {
    if (Test-Path $optManifest) {
        Invoke-Kubectl @("apply", "-f", $optManifest)
    }
}

Write-Host "== чекаю базу і міграцію"
Invoke-Kubectl @("rollout", "status", "statefulset/db", "-n", "shifts", "--timeout=300s")
Invoke-Kubectl @("wait", "--for=condition=complete", "job/db-migrate", "-n", "shifts", "--timeout=300s")
Invoke-Kubectl @("rollout", "status", "deployment/web", "-n", "shifts", "--timeout=300s")

# 5. моніторинг
if (-not $SkipMonitoring) {
    Write-Host "== metrics-server"
    # У k3d metrics-server зазвичай уже встановлений у kube-system; якщо його немає, ставимо
    $hasMetricsServer = $false
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & kubectl.exe --context $ctx get deployment metrics-server -n kube-system >$null 2>&1
        if ($LASTEXITCODE -eq 0) { $hasMetricsServer = $true }
    } finally {
        $ErrorActionPreference = $prev
    }

    if (-not $hasMetricsServer) {
        Invoke-Kubectl @("apply", "-f", "https://github.com/kubernetes-sigs/metrics-server/releases/download/v0.7.2/components.yaml")
    }

    # У k3s/k3d kubelet може віддавати метрики з самопідписаним сертифікатом
    $argsNow = & kubectl.exe --context $ctx get deployment metrics-server -n kube-system -o jsonpath="{.spec.template.spec.containers[0].args}"
    if ($argsNow -notlike "*--kubelet-insecure-tls*") {
        if (Test-Path "k8s/monitoring/metrics-server-insecure-tls.patch.json") {
            Invoke-Kubectl @("patch", "deployment", "metrics-server", "-n", "kube-system", "--type=json",
                "--patch-file", "k8s/monitoring/metrics-server-insecure-tls.patch.json")
        } else {
            Invoke-Kubectl @("patch", "deployment", "metrics-server", "-n", "kube-system", "--type=strategic",
                "--patch", '{"spec":{"template":{"spec":{"containers":[{"name":"metrics-server","args":["--kubelet-insecure-tls"]}]}}}}')
        }
    }
    Invoke-Kubectl @("rollout", "status", "deployment/metrics-server", "-n", "kube-system", "--timeout=300s")

    Write-Host "== kube-prometheus-stack і postgres-exporter"
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & helm repo add prometheus-community https://prometheus-community.github.io/helm-charts 2>&1 | Out-Null
        & helm repo update prometheus-community 2>&1 | Out-Null
    } finally {
        $ErrorActionPreference = $prev
    }

    Invoke-Checked "helm" @("upgrade", "--install", "monitoring", "prometheus-community/kube-prometheus-stack",
        "--kube-context", $ctx, "-n", "monitoring", "--create-namespace",
        "-f", "k8s/monitoring/kube-prometheus-stack.values.yaml", "--wait", "--timeout", "15m") "helm kube-prometheus-stack"
    Invoke-Checked "helm" @("upgrade", "--install", "pg-exporter", "prometheus-community/prometheus-postgres-exporter",
        "--kube-context", $ctx, "-n", "shifts",
        "-f", "k8s/monitoring/postgres-exporter.values.yaml", "--wait", "--timeout", "5m") "helm postgres-exporter"
    Invoke-Kubectl @("apply", "-f", "k8s/monitoring/web-podmonitor.yaml")
    Invoke-Kubectl @("apply", "-f", "k8s/monitoring/worker-podmonitor.yaml")
}

Write-Host ""
Write-Host "стенд готовий (k3d, варіант 21: maxReplicas=$MaxReplicas, CPU=$CpuRequest/$CpuLimit, targetCPU=$TargetCpuUtilization%, jump=${JumpFactor}x, path=$TargetPath, pool=$PoolSize, D1):"
Write-Host "  сервіс     http://127.0.0.1:8080/shifts"
Write-Host "  Prometheus http://127.0.0.1:9090"
Invoke-Kubectl @("get", "pods", "-n", "shifts", "-o", "wide")