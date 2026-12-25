#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -f .env ]; then
  umask 077
  cp .env.example .env
  chmod 600 .env
  echo '初期設定: .env を編集して管理者パスワード（12文字以上）と必要なAPIキーを設定してください。'
  echo '設定後、再度 bash deploy.sh を実行してください。'
  exit 1
fi
chmod 600 .env
docker compose config --quiet
docker compose up --build -d
docker compose ps
echo 'ローカル起動確認: docker compose logs --tail=50 web worker'
