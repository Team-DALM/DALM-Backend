# DALM Backend

서로 다른 사람의 사진에서 닮은 순간을 발견하고 엽서를 주고받는 **DALM**의 FastAPI 백엔드입니다. Flutter 앱에 REST API를 제공하고 인증, 사진 등록, AI 매칭, 엽서, 알림과 안전 기능을 처리합니다.

- [운영 API](https://dalm-api.duckdns.org) · [Swagger UI](https://dalm-api.duckdns.org/docs) · [OpenAPI JSON](https://dalm-api.duckdns.org/openapi.json)
- [로컬 Swagger UI](http://localhost:8000/docs) · [로컬 OpenAPI JSON](http://localhost:8000/openapi.json)

## 구현 범위

아래 경로의 기준은 `/v1`입니다. 상태 점검은 경로 접두사 없이 `GET /health`로 API 프로세스를, `GET /ready`로 PostgreSQL과 Redis 연결을 확인합니다.

| 영역 | 주요 경로 | 동작 |
| --- | --- | --- |
| 인증 | `/auth/kakao`, `/auth/apple`, `/auth/refresh`, `/auth/logout` | 카카오 Access Token 및 Apple identity token 검증, JWT 발급, Redis를 통한 Refresh Token 회전과 재사용 방지 |
| 사용자 | `/users/onboarding`, `/users/me`, `/users/me/login-provider` | 약관 동의, 프로필 및 활동 통계, 로그인 수단, 회원 탈퇴 |
| 홈·사진 | `/home`, `/photos`, `/photos/today`, `/photos/{photo_id}` | 한국 시간 기준 홈 상태와 업로드 가능 여부, 사진 등록·조회·삭제, 분석 진행 상태와 이미지 URL |
| 순간·매칭 | `/moments`, `/moments/monthly-summary`, `/matches` 하위 경로 | 순간 목록, 월간 대표 등록 시간대와 받은 엽서 수, 다음 미열람 매칭, 상세·열람·평가·숨김 |
| 엽서 | `/matches/{match_id}/postcards`, `/postcards` 하위 경로 | 매칭 상대에게 발송, 수신·발신함과 상세, 읽음·숨김·삭제. 수신·발신함은 `match_id`로 필터링 가능 |
| 알림·푸시 | `/notifications`, `/notification-settings`, `/device-tokens` | 알림 조회·읽음·전체 읽음·삭제, 푸시 설정, FCM 기기 토큰 등록·해제 |
| 안전 | `/reports`, `/blocks` | 신고 등록과 본인 신고 조회, 사용자 차단·해제. 별도 인증이 적용된 내부 신고 검토 API 제공 |

`GET /v1/home`은 오늘 사진, 탐색 중인 사진, 새 매칭을 실제 데이터로 반환합니다. `GET /v1/photos/today`의 `match_viewed_at`은 요청한 참여자가 매칭을 열람한 시각이며, 열람 전에는 `null`입니다. 매칭 상세에는 양쪽 사진, 매칭 설명, 특징별 유사도와 엽서 발송 가능 상태가 포함됩니다.

프로필 이미지 등록·삭제 요청은 `PROFILE_IMAGE_STORAGE_NOT_CONFIGURED`를 반환합니다. 게시 사진은 비공개 S3에 저장하며, 권한을 확인한 이미지 요청은 유효 시간이 제한된 presigned URL로 리디렉션합니다.

## 사진과 AI 처리

1. 사진 등록은 기본적으로 `VALIDATING`에서 시작합니다. 검증 통과 후 `SEARCHING`으로 전환하고 임베딩 작업을 등록합니다. 로컬에서는 `DALM_MOCK_VALIDATION_ON_UPLOAD=true`로 등록 요청 안에서 검증 통과를 모의할 수 있습니다.
2. 워커가 사진 요소별 임베딩을 생성하면 API가 pgvector에 저장하고 최근 7일의 활성 후보를 비교합니다. 본인 사진과 차단 관계는 후보에서 제외합니다. 후보 점수에는 `pyproject.toml`에 커밋을 고정한 DALM-AI의 `dalm-scoring` 패키지를 사용합니다.
3. 매칭 성사 후 별도 작업으로 매칭 설명을 생성합니다. 검증·임베딩·설명 작업은 각각 `/internal/v1/photo-validations`, `/internal/v1/photo-embeddings`, `/internal/v1/match-explanations` 아래의 선점·결과·실패 API로 처리합니다. 워커는 `X-DALM-Internal-Key`로 인증합니다.
4. 운영의 `photo-maintenance`는 7일 탐색이 끝난 사진을 `EXPIRED`로 전환하고 삭제된 사진의 S3 원본과 검증·임베딩 데이터를 정리합니다. 삭제 요청 및 회원 탈퇴 시 대상 사진은 서비스에서 먼저 숨깁니다.

## 운영 구성

- **개인 AWS EC2 · 시드니 `ap-southeast-2`**에서 HTTPS API, PostgreSQL과 Redis를 운영합니다. 사진 저장소는 비공개 S3이며 EC2 인스턴스 역할로 접근합니다. 학교 AWS 실행서는 이전 이관 기록입니다. [학교 AWS 이관 기록](deploy/aws/README.md)
- **OCI AI 워커 · 시드니**에서 사진 검증, 임베딩, 매칭 설명을 처리합니다. 워커는 `~/dalm-sydney/worker`에서 Compose 프로젝트 `dalm-sydney`의 `ai-worker`로 실행하며 `../worker-network.yaml`과 `dalm-sydney-tunnel`을 사용합니다. 2026년 12월 10일 배포한 DALM-AI 커밋은 `e387672dea630334abcfa1084d1a470334cc65cf`이며 Gemini 사진 제목 기능이 활성화돼 있습니다.
- **자동 배포**는 GitHub Actions CI를 통과한 `main`을 시드니 EC2의 `dalm-deploy.timer`와 `/usr/local/sbin/dalm-sydney-deploy`로 배포합니다. 배포 로그는 `sudo journalctl -u dalm-deploy.service`로 확인합니다. 운영 DB에 `0022_match_explanation_jobs`가 적용돼 있습니다.
- **운영 Compose**는 프로젝트 `dalm-aws`에서 `/opt/dalm/deploy/aws/compose.yaml`과 `/opt/dalm-db/api-network.yaml`을 함께 사용합니다. 운영 환경 파일은 `/opt/dalm/deploy/aws/.env`입니다.
- **FCM**은 Firebase 프로젝트 `dalm-8c65b`의 Workload Identity Federation 공급자 `ec2-sydney-production`을 사용합니다. `DALM_FCM_PROJECT_ID`와 IMDSv2 기반 외부 계정 설정인 `DALM_FCM_CREDENTIALS_JSON`으로 인증하며 공급자는 시드니 운영 EC2 세션만 허용합니다.

운영 접속 전 AWS에서 현재 대상 인스턴스와 퍼블릭 IP를 확인합니다. 시드니 AWS CloudShell에서 SSM으로 접속할 수 있습니다.

```bash
aws ssm start-session --region ap-southeast-2 --target i-07da4e0dc50adf680
```

## 로컬 개발

Python 3.11 이상과 Docker Compose가 필요합니다. CI는 Python 3.12에서 실행합니다. 로컬 PostgreSQL 16에는 pgvector를 사용하며 Redis 버전은 7입니다. Python 의존성은 [pyproject.toml](pyproject.toml)에 있습니다.

```bash
git clone https://github.com/Team-DALM/DALM-Backend.git
cd DALM-Backend
cp .env.example .env
```

`.env`의 `DALM_JWT_SECRET`을 32자 이상의 임의 값으로 바꾼 뒤 실행합니다.

```bash
docker compose up --build -d
docker compose exec api alembic upgrade head
curl --fail http://localhost:8000/ready
```

API는 `localhost:8000`, PostgreSQL은 `localhost:5433`, Redis는 `localhost:6380`을 사용합니다. PostgreSQL과 Redis의 호스트 포트는 `POSTGRES_PORT`와 `REDIS_PORT`로 바꿀 수 있습니다. API 로그는 `docker compose logs -f api`, 개발 환경 종료는 `docker compose down`입니다.

### 호스트에서 API 실행

개발 중 자동 재시작이 필요하거나 S3·Apple 로그인·워커용 환경변수를 적용하려면 DB와 Redis만 컨테이너에서 띄우고 API를 호스트에서 실행할 수 있습니다. 기본 로컬 Compose의 API 서비스는 자체 `environment` 항목에서 지정한 변수만 컨테이너로 전달합니다.

```bash
docker compose up -d --wait postgres redis
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
set -a
source .env
set +a
alembic upgrade head
uvicorn app.main:app --reload
```

Windows PowerShell의 가상환경 활성화 명령은 `.venv\Scripts\Activate.ps1`입니다. 환경변수와 예시 값은 [.env.example](.env.example)을 참고합니다.

| 환경변수 | 용도 |
| --- | --- |
| `DALM_DATABASE_URL`, `DALM_REDIS_URL` | 호스트 실행 시 DB·Redis 연결 주소 |
| `DALM_APPLE_CLIENT_IDS` | Apple 로그인의 허용 Bundle ID·Service ID. 여러 값은 쉼표로 구분 |
| `DALM_S3_BUCKET`, `AWS_DEFAULT_REGION` | 사진 저장소 버킷과 해당 리전 |
| `DALM_INTERNAL_API_KEY` | API와 AI 워커가 공유하는 내부 인증 키 |
| `DALM_MODERATION_API_KEY` | 내부 신고 검토 API 인증 키 |
| `DALM_FCM_PROJECT_ID`, `DALM_FCM_CREDENTIALS_JSON` | FCM 발송 프로젝트와 인증 설정 |

업로드 기본 제한은 30 MiB 및 최소 800 × 1000 px이며 사진 조회용 presigned URL의 기본 유효 시간은 900초입니다. 실제 인증 정보가 담긴 `.env`는 Git에 커밋하지 않습니다.

### 로컬 모의 워커

API와 사진 저장소 연결을 준비하고 API와 같은 `DALM_INTERNAL_API_KEY`를 워커 환경에 설정합니다. 검증 워커 결과는 `DALM_MOCK_VALIDATION_RESULT`의 `PASSED`, `REJECTED`, `ERROR`로 선택합니다.

```bash
python -m scripts.run_photo_validation_worker --once
python -m scripts.run_photo_embedding_worker --once
```

`--once`를 빼면 워커가 대기열을 계속 조회합니다.

## Flutter 연동

Flutter의 `.env`에 `/v1`을 포함한 Base URL을 설정합니다.

```dotenv
API_BASE_URL=https://dalm-api.duckdns.org/v1
```

로컬에서는 `http://localhost:8000/v1`, Android Emulator에서는 `http://10.0.2.2:8000/v1`을 사용합니다. 실제 기기에서 개발 서버에 연결할 때는 개발 PC의 LAN 주소와 API 바인딩·방화벽 설정을 확인합니다.

- Apple 로그인은 `POST /v1/auth/apple`에 `{"identity_token":"<Apple identityToken>"}`을 보냅니다. 카카오·Apple 로그인 성공 시 신규 회원은 `201`, 기존 회원은 `200`과 DALM 토큰 쌍을 받습니다.
- 보호 API에는 `Authorization: Bearer <access_token>`을 보냅니다. Access Token 만료 시 `POST /v1/auth/refresh`에 `{"refresh_token":"<refresh_token>"}`을 보내고 토큰 두 개를 모두 교체합니다. 여러 요청이 동시에 401을 받아도 재발급은 한 번만 진행합니다. 재발급이 401이면 저장한 토큰을 삭제합니다.
- JSON 성공 응답은 `data`와 `error: null`을 반환합니다. 일반 API 오류는 `data: null`과 `error.code`, `error.message`, `error.request_id`를 반환합니다. `204 No Content` 응답에는 본문이 없습니다.

## 개발 및 검증

| 경로 | 내용 |
| --- | --- |
| `app/` | FastAPI 라우트, 요청·응답 모델, 저장소, 인증, 매칭, 푸시 |
| `alembic/versions/` | PostgreSQL 스키마 변경 |
| `scripts/` | 로컬 워커와 사진 만료·정리 작업 |
| `tests/` | API·인증·워커·유지보수 테스트 |
| `deploy/aws/` | AWS 배포 구성과 이관 기록 |
| `.github/workflows/ci.yml` | Ruff, 테스트, Alembic SQL·Compose 검증, 컨테이너 빌드 |

```bash
ruff check app tests alembic scripts deploy/aws
DALM_JWT_SECRET=local-test-secret-at-least-32-characters pytest -q
alembic upgrade head --sql > /tmp/dalm-migration.sql
```

스키마 변경은 모델 수정과 Alembic 마이그레이션을 함께 커밋합니다. 브랜치, PR 및 커밋 규칙은 [CONTRIBUTING.md](CONTRIBUTING.md)를 참고합니다.

## 문서

- [OpenAPI 계약](docs/openapi/dalm-openapi.yaml) · [Swagger 실행 안내](docs/openapi/README.md)
- [서비스 구조 및 전체 워크플로우](docs/notion-dalm-spec-v2/01-서비스-구조-및-전체-워크플로우.md)
- [DB 스키마 및 ERD](docs/notion-dalm-spec-v2/02-DB-스키마-및-ERD.md)
- [API 및 파트 간 인터페이스](docs/notion-dalm-spec-v2/05-API-및-파트간-인터페이스.md)
- [정책·예외·테스트 체크리스트](docs/notion-dalm-spec-v2/06-정책-예외-테스트-체크리스트.md)
