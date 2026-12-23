# 데이터 갱신을 Databricks Job 으로 (2026-12-24)

2026-12-21 18시부터 Databricks 는 허용 IP 에서만 접속된다. GitHub Actions 러너와 Cloud Run 은 허용 IP 가 아니라
`refresh*.yml` 4종과 화면의 수동 갱신이 모두 403 으로 막혔다.
막힌 것은 **밖 → Databricks** 방향뿐이라, 갱신을 **Databricks 안에서** 돌려 결과만 Google 저장소로 밀어 넣는다
(SCM-HUB 포털, 오프라인 재고 대시보드와 같은 방식).

```
Databricks Job (노트북)                     Google Cloud
  └ _job/app.tgz 받기 ─────────────────────  gs://<캐시 버킷>/_job/app.tgz   ← push 때 deploy.yml 이 올림
  └ dbx_job.main(kind)
       지난 파일 받기 → store 갱신 → 바뀐 파일 올리기 ──→ gs://<캐시 버킷>/*.parquet, _meta.json
                                                             ↑ Cloud Run(musinsa-dashboard)은 예전처럼 여기만 읽음
```

화면(Cloud Run) 코드는 그대로다. 갱신 코드(`db.py`·`store.py`·`dbx_job.py`)를 고치면 **push 만** 하면 된다.

## 한 번만 하는 설정

### 1) 버킷 쓰기 권한 (Cloud Shell, 한 줄)
노트북은 포털 비밀값(`scm-hub-portal` / `gsa`)의 구글 계정을 같이 쓴다. 그 계정이 대시보드 버킷에 쓸 수 있어야 한다.

```bash
gcloud storage buckets add-iam-policy-binding gs://mok-dashboard-500710-dash-cache --member=serviceAccount:consign-ips@scm-hub-operation.iam.gserviceaccount.com --role=roles/storage.objectAdmin --project=mok-dashboard-500710
```

버킷 이름은 GitHub 저장소 변수 `GCS_CACHE_BUCKET` 과 같아야 한다. push 뒤 Actions 의 "Databricks Job 용 갱신 코드 올리기"
단계 마지막 줄(`올림: gs://…/_job/app.tgz`)에 실제 이름이 찍힌다. 다르면 위 명령과 노트북의 `BUCKET` 을 그 값으로 바꾼다.

### 2) 노트북 만들기 (Databricks)
`ops/databricks_notebook.py` 내용을 새 노트북에 두 칸으로 붙여 넣는다(첫 칸 `%pip …`, 둘째 칸 나머지). 이름 `master-dashboard`.
- 위쪽 `kind` 칸에 `sales` 를 넣고 Run all → "올린 파일 N개" 가 나오면 성공. 화면에서 판매 기준 시각이 바뀌었는지 본다.
- 이어서 `kind` = `daily` 로 한 번 돌린다(전체, 오래 걸림). **메모리 16GB 이상**인 실행 환경을 고른다
  (상품 마스터가 600만 행이라 4GB 에서는 죽은 적이 있다).

### 3) 예약 (Databricks Workflows, Job 두 개 — 같은 노트북, kind 만 다름)
| Job | 매개변수 | 예약(Quartz cron, Asia/Seoul) |
|---|---|---|
| `master-dashboard-sales` | `kind` = `sales` | `0 40 8-23 * * ?` (08~23시 매시 40분) |
| `master-dashboard-daily` | `kind` = `daily` | `0 0 7 * * ?` (매일 07:00) |

각 Job 에서 "실패 시 알림"(메일)을 켠다. 한 단계라도 실패하면 Job 이 실패로 끝난다(끝난 단계의 자료는 이미 올라가 있다).

### 4) 옛 예약 끄기 (Cloud Shell)
```bash
gcloud scheduler jobs pause mok-refresh-sales-gh --location=asia-northeast3 --project=mok-dashboard-500710
```
GitHub 의 `refresh.yml`·`refresh-ips.yml`·`refresh-stock.yml` 예약은 코드에서 껐다(파일은 수동 실행용으로 남김).

## kind 값
| kind | 하는 일 | 옛 워크플로 |
|---|---|---|
| `sales` | 판매·영수증·옵션 증분(최근 7일) | refresh-sales.yml |
| `daily` | 판매 증분(45일) + 스냅샷 전체 + 매장 이동 + IPS | refresh.yml + refresh-stock.yml + refresh-ips.yml |
| `stock` | 재고 피벗 3종 + 매장 이동 | refresh-stock.yml |
| `ips` | 통합 IPS | refresh-ips.yml |
| `full` | 판매·영수증·옵션 전량 재적재(손상 복구) | refresh.yml full 체크 |
| `snap:이름,이름` | 지정 스냅샷만 (예: `snap:target_daily`) | /api/cron/refresh?mode=snap |

## 달라진 점
- 화면의 **판매 갱신·재고 REFRESH 버튼은 Cloud Run 에서 동작하지 않는다**(누르면 이유를 알려 준다).
  바로 갱신하려면 Databricks 에서 노트북/Job 을 실행한다.
- 갱신 실패 알림은 Slack 웹훅 대신 Databricks Job 알림으로 받는다.
- 문제가 생기면 Cloud Run 이 아니라 **Databricks Job 실행 결과**부터 본다.

## 로컬에서 미리 돌려 보기
가짜 버킷(폴더)과 실제 조회로 시험할 수 있다. 2026-12-24 `snap:target_daily,footfall` 27초 통과
(지난 파일 이어 쓰기, `_meta.json` 합치기, 화면이 쓰는 `floor_map.json` 미변경 확인).

## 실패 알림 (Slack)

`dbx_job.py` 가 실패하면 Slack 웹훅으로 알린다. 웹훅 주소는 Databricks 비밀값 scope `scm-hub-portal`, key `slack_dashboard`.
비밀값이 없으면 알림 없이 지나간다. 노트북이 시작도 못 한 실패(실행 환경·패키지 설치)는 못 잡으므로 Job 의 메일 알림도 같이 켜 둔다.
웹훅 주소를 바꾸려면 같은 key 로 다시 등록하면 된다(코드 수정 없음).
