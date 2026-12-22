#!/bin/bash
# 사용자 입력 상태(복구 불가)만 S3 백업. parquet 캐시는 Databricks로 재생성 가능하므로 제외.
# 대상: 캐시 폴더의 *.json (floor_map.json 층지정, prefs 뷰설정 등). 서버 /opt/musinsa-offline-dashboard/bin/.
set -euo pipefail
SVC=musinsa-offline-dashboard
CACHE=/opt/$SVC/cache
BUCKET=musinsa-inhouse-$SVC-backup
TS=$(date -u +%Y%m%dT%H%M%SZ)
cd "$CACHE" 2>/dev/null || { echo "no cache dir yet"; exit 0; }
FILES=$(find . -maxdepth 2 -type f -name '*.json' 2>/dev/null || true)
if [ -z "$FILES" ]; then echo "no state json yet"; exit 0; fi
TMP=$(mktemp -d)
tar -czf "$TMP/state-$TS.tgz" $FILES
aws s3 cp "$TMP/state-$TS.tgz" "s3://$BUCKET/state/state-$TS.tgz" --region ap-northeast-2 --only-show-errors
rm -rf "$TMP"
echo "ok state-$TS.tgz uploaded"
