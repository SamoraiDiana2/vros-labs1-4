# Крок 2 (варіант 21, кластер k3d): повне видалення кластера k3d разом із
# томами, моніторингом (у складі кластера/простору імен) та опційно локальними образами.
[CmdletBinding()]
param(
    [string]$Cluster = "hpc",
    [string]$Image = "donor-registry:lab3",
    [string]$WorkerImage = "donor-worker:lab4",
    [switch]$RemoveImages
)

$ErrorActionPreference = "Stop"

function Need-Tool($name) {
    if (-not (Get-Command $name -ErrorAction SilentlyContinue)) {
        throw "у PATH немає $name"
    }
}

Need-Tool "k3d"

# k3d пише поступ у stderr, а при $ErrorActionPreference = "Stop" кожен такий рядок у
# Windows PowerShell 5.1 стає помилкою і зупиняє скрипт. На час виклику зупинку знімаємо,
# а успіх перевіряємо за кодом виходу.
$ErrorActionPreference = "Continue"
try {
    & k3d cluster delete $Cluster 2>&1 | ForEach-Object { "$_" }
    $code = $LASTEXITCODE
} finally {
    $ErrorActionPreference = "Stop"
}

if ($code -ne 0) {
    throw "k3d cluster delete $Cluster завершилося з кодом $code"
}

# Додатково зачищаємо залишкові Docker-томи з префіксом кластера, якщо вони лишилися
if (Get-Command docker -ErrorAction SilentlyContinue) {
    $ErrorActionPreference = "Continue"
    try {
        $vols = @(& docker volume ls -q --filter "name=k3d-$Cluster" 2>&1 | ForEach-Object { "$_" })
        if ($vols.Count -gt 0 -and ($vols | Where-Object { $_.Trim() -ne "" })) {
            & docker volume rm @($vols | Where-Object { $_.Trim() -ne "" }) 2>&1 | ForEach-Object { "$_" }
        }

        if ($RemoveImages) {
            foreach ($img in @($Image, $WorkerImage)) {
                if ($img) {
                    & docker image rm -f $img 2>&1 | ForEach-Object { "$_" }
                }
            }
        }
    } finally {
        $ErrorActionPreference = "Stop"
    }
}

Write-Host "кластер k3d '$Cluster' видалено разом із томами та моніторингом"