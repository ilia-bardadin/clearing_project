#!/usr/bin/env bash
# Любой рабочий каталог. Для удалённого прогона запускайте из tmux.
set -eu
cd "$(dirname "$0")/.."
exec python3 scenario/run_scenario.py
