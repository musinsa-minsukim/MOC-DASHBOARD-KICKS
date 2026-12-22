"""기동 전 점검(서버) — 시크릿이 채워졌는지 + Databricks 1행 응답. 인라인 -c 금지(SSM 따옴표 깨짐)라 파일로 둔다."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import secrets_boot  # noqa: F401  (env 주입)

REQ = ("DATABRICKS_HOST", "DATABRICKS_HTTP_PATH", "DATABRICKS_TOKEN", "COOKIE_KEY", "SERVICE_TOKEN_KEY")
missing = [k for k in REQ if not (os.environ.get(k) or "").strip()]
if missing:
    print("PRECHECK FAIL: missing env:", missing)
    sys.exit(1)

import db  # noqa: E402

try:
    df = db.run_df("SELECT 1 AS x")
    assert len(df) == 1, f"unexpected rows: {len(df)}"
    print("PRECHECK OK: secrets present, databricks 1-row ok")
except Exception as e:
    print("PRECHECK FAIL: databricks query error:", repr(e)[:300])
    sys.exit(2)
