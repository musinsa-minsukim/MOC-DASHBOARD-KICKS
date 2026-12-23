# Databricks notebook source
# 무신사 오프라인 대시보드 데이터 갱신 — Databricks Job 용 노트북.
#   Job 두 개가 이 노트북 하나를 kind 값만 바꿔 쓴다.
#     dashboard-refresh-sales : kind=sales  매시 40분(08~23시)   cron  0 40 8-23 * * ?   Asia/Seoul
#     dashboard-refresh-daily : kind=daily  매일 07:00           cron  0 0 7 * * ?       Asia/Seoul
#   손으로 돌릴 때는 위쪽 kind 칸에 stock / ips / full / snap:이름,이름 도 넣을 수 있다.
# 구글 서비스 계정 키는 SCM-HUB 포털이 쓰는 비밀값(scm-hub-portal / gsa)을 같이 쓴다. 값은 노트북에 적지 않는다.

# COMMAND ----------

# MAGIC %pip install -q "databricks-sql-connector>=3.4" "google-cloud-storage>=2.16" "google-auth>=2.29" "pyarrow>=15" "pandas>=2.2" truststore

# COMMAND ----------

import json, os, sys, tarfile, tempfile
from google.cloud import storage
from google.oauth2 import service_account

BUCKET = "mok-dashboard-500710-dash-cache"      # 화면(Cloud Run)이 읽는 저장소 = GitHub 변수 GCS_CACHE_BUCKET 과 같은 값

dbutils.widgets.text("kind", "sales")
kind = dbutils.widgets.get("kind").strip() or "sales"

info = json.loads(dbutils.secrets.get("scm-hub-portal", "gsa"))
print("구글 서비스 계정:", info["client_email"])        # 이 계정에 BUCKET 쓰기 권한(objectAdmin)이 있어야 한다
client = storage.Client(project=info["project_id"], credentials=service_account.Credentials.from_service_account_info(
    info, scopes=["https://www.googleapis.com/auth/devstorage.read_write"]))
bucket = client.bucket(BUCKET)

app = tempfile.mkdtemp(prefix="mok-dashboard-app-")
tgz = os.path.join(app, "app.tgz")
bucket.blob("_job/app.tgz").download_to_filename(tgz)   # 배포(GitHub Actions)가 올려 둔 최신 코드
with tarfile.open(tgz) as t:
    t.extractall(app)
for m in ("db", "store", "dbx_job", "streamlit"):       # 같은 세션에서 다시 돌릴 때 예전 코드가 남지 않게
    sys.modules.pop(m, None)
sys.path.insert(0, app)

import dbx_job
print(dbx_job.main(spark, dbutils, bucket, kind))
