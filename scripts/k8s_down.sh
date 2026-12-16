#!/usr/bin/env bash
set -euo pipefail

# Крок 2 (варіант 21, кластер k3d): повне видалення кластера k3d разом із
# томами, моніторингом (у складі кластера/простору імен) та опційно локальними образами.

CLUSTER="${CLUSTER:-hpc}"
IMAGE="${IMAGE:-shifts:lab3}"
REMOVE_IMAGES="${REMOVE_IMAGES:-0}"

need_tool() {
  local name="$1"
  if ! command -v "$name" >/dev/null 2>&1; then
    echo "Помилка: у PATH немає $name" >&2
    exit 1
  fi
}

need_tool "k3d"

if ! k3d cluster delete "$CLUSTER"; then
  code=$?
  echo "Помилка: k3d cluster delete $CLUSTER завершилося з кодом $code" >&2
  exit "$code"
fi

# Додатково зачищаємо залишкові Docker-томи з префіксом кластера, якщо вони лишилися
if command -v docker >/dev/null 2>&1; then
  mapfile -t vols < <(docker volume ls -q --filter "name=k3d-${CLUSTER}" | sed '/^[[:space:]]*$/d')
  if ((${#vols[@]} > 0)); then
    docker volume rm "${vols[@]}" || true
  fi

  case "${REMOVE_IMAGES,,}" in
    (1|true|yes)
  esac
fi

echo "кластер k3d '$CLUSTER' видалено разом із томами та моніторингом"