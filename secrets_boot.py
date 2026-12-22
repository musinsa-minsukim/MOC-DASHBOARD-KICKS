"""환경변수를 채운다. 환경변수를 읽는 모듈(api/store/db)보다 **먼저** 임포트해야 한다.

우선순위: 실제 환경변수 > .env > AWS Secrets Manager(app/musinsa-offline-dashboard/env).
- inhouse 서버(EC2)는 Instance Profile 자격증명으로 Secrets Manager 를 읽는다(키 미심).
- Cloud Run·로컬은 AWS 자격증명이 없어 Secrets Manager 조회가 조용히 실패하고
  기존 환경변수(.env·플랫폼 주입)로 그대로 진행한다(하위호환).
"""
import json
import os
import subprocess

SECRET_ID = os.environ.get("APP_SECRET_ID", "app/musinsa-offline-dashboard/env")
STATUS = "미시도"


def _load_dotenv():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(p):
        return
    for line in open(p, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _read_secret():
    region = os.environ.get("AWS_REGION", "ap-northeast-2")
    try:
        import boto3
    except ImportError:
        return subprocess.run(
            ["aws", "secretsmanager", "get-secret-value", "--secret-id", SECRET_ID, "--region", region,
             "--query", "SecretString", "--output", "text"],
            capture_output=True, text=True, timeout=20, check=True).stdout
    return boto3.client("secretsmanager", region_name=region).get_secret_value(SecretId=SECRET_ID)["SecretString"]


def _fill_from_secrets_manager():
    global STATUS
    try:
        loaded = json.loads(_read_secret())
    except Exception as exc:  # 자격증명이 없는 환경(Cloud Run·로컬)에서는 없는 게 정상
        STATUS = f"Secrets Manager 미사용({type(exc).__name__}), 기존 환경/.env 로 진행"
        return
    filled = [k for k in loaded if k not in os.environ]
    for k, v in loaded.items():
        os.environ.setdefault(k, str(v))
    STATUS = f"Secrets Manager {SECRET_ID} 에서 {len(filled)}개 항목을 채웠다"


_load_dotenv()
_fill_from_secrets_manager()
