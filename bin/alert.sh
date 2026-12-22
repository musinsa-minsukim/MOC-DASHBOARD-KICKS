#!/bin/bash
# systemd OnFailure 핸들러 — 실패한 유닛명($1)을 Slack 웹훅으로 알린다.
# 웹훅은 Secrets Manager(app/musinsa-offline-dashboard/env)의 SLACK_WEBHOOK_URL.
set -uo pipefail
UNIT="${1:-unknown}"
REGION=ap-northeast-2
SECRET=app/musinsa-offline-dashboard/env
WEBHOOK=$(aws secretsmanager get-secret-value --secret-id "$SECRET" --region "$REGION" \
  --query SecretString --output text 2>/dev/null \
  | python3 -c 'import json,sys;print(json.load(sys.stdin).get("SLACK_WEBHOOK_URL",""))' 2>/dev/null || true)
[ -z "$WEBHOOK" ] && { echo "no webhook configured"; exit 0; }
HOST=$(hostname -s 2>/dev/null || echo ec2)
MSG="[musinsa-offline-dashboard] 새로고침/백업 실패: ${UNIT} (@${HOST}) — journalctl -u ${UNIT} 확인"
curl -sS -m 10 -X POST -H 'Content-type: application/json' --data "{\"text\": \"${MSG}\"}" "$WEBHOOK" >/dev/null && echo "alerted" || echo "alert failed"
exit 0
