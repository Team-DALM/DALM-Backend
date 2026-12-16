# DALM Backend

서로 다른 사람의 사진에서 닮은 순간을 발견하고 엽서를 주고받는 AI 사진 매칭 앱 DALM의 FastAPI 백엔드입니다. Flutter 클라이언트에 `/v1` REST API를 제공합니다.

## API와 주요 기능

| 영역 | 제공 기능 |
| --- | --- |
| 인증·프로필 | 카카오·Apple 로그인, JWT 인증, Redis 기반 Refresh Token 회전, 온보딩, 프로필 수정·탈퇴, 나의 시선의 대표 등록 시간대와 받은 엽서 수 |
| 홈·사진 | 오늘의 사진과 탐색 중인 사진, 새 매칭 조회, 사진 등록·삭제, 분석 진행 상태, 비공개 S3 이미지 조회 |
| AI 매칭 | 사진 검증, AI 사진 제목 저장, pgvector 임베딩, 최근 7일 활성 사진 검색, 본인·차단 관계 제외, 매칭 결과·평가·공개 범위 관리 |
| 순간·엽서 | 순간 목록·월간 요약, 엽서 발송 전 욕설·비속어 검사, 받은·보낸 목록과 매칭별 필터, 읽음·삭제·공개 범위 관리, 차단 관계에 따른 목록 필터링 |
| 알림·안전 | 알림 읽음·삭제, 기기 토큰 등록·해제와 FCM 푸시, 기록 알림·방해 금지, 신고 접수·조회, 사용자 차단, 운영자 검토·제재 |

사진 업로드는 최대 30 MiB이며 기본 최소 크기는 800×1000 px입니다. 검증을 통과하면 임베딩 및 매칭으로 이어집니다. 매칭 시 기본 설명을 제공하고, 작업 큐를 통해 AI 설명을 나중에 반영할 수 있습니다. 이 작업에는 Alembic 리비전 `0022_match_explanation_jobs`가 필요합니다.

- 운영 API와 실제 응답 스키마는 [운영 Swagger](https://dalm-api.duckdns.org/docs) 또는 [운영 OpenAPI JSON](https://dalm-api.duckdns.org/openapi.json)에서 확인합니다.
- 로컬 서버를 시작한 뒤 [로컬 Swagger](http://localhost:8000/docs) 또는 [로컬 OpenAPI JSON](http://localhost:8000/openapi.json)을 사용합니다.
- 저장소의 정적 계약과 열람 방법은 [OpenAPI 문서](docs/openapi/README.md)에 있습니다.

숨긴 사진의 이미지 URL은 매칭 상대에게 발급되지 않습니다. 인증·사진 업로드·신고 요청은 빈도 제한을 초과하면 `429`와 `Retry-After` 헤더를 반환합니다.

프로필 이미지 등록·삭제는 현재 `PROFILE_IMAGE_STORAGE_NOT_CONFIGURED`를 반환합니다.

## 폴더 구조

```text
app/
  main.py            앱 조립: 설정·외부 연결 생성, 미들웨어, 예외 처리, 라우터 등록
  schemas.py         요청·응답 스키마(OpenAPI 문서의 원본)
  api/
    dependencies.py  DB 세션, 저장소, 인증 같은 FastAPI 의존성
    common.py        라우터 공용 의존성(설정, 빈도 제한, 내부 키 확인)과 커서·응답 도우미
    routes/          화면·기능별 라우터(auth, users, home, photos, moments, matches,
                     postcards, notifications, reports, blocks, moderation, worker_jobs,
                     admin, system)
  core/              설정, DB·Redis 연결, 오류 형식, 다국어 문구, 빈도 제한
  auth/              카카오·Apple 로그인, JWT, Refresh Token 저장소
  db/                SQLAlchemy 모델과 저장소(쿼리)
  photos/            사진 저장소(S3), 업로드 처리, 임베딩, 탐색 만료, 삭제 정리
  matching/          임베딩 작업과 매칭, 후보 점수, 매칭 설명 작업
  postcards/         엽서 내용 검사와 번역 작업
  notifications/     알림 문구와 FCM 푸시 발송
  users/             닉네임 규칙
  workers/           로컬 검증용 모의 AI 워커(scripts/run_photo_*_worker.py가 사용)
alembic/             DB 마이그레이션
scripts/             사진 유지보수, 축소본 백필, 모의 워커 실행 스크립트
deploy/aws/          운영 Compose, Caddy, 자동 배포·백업 스크립트
docs/                API·사진 전달·닉네임 문서와 통합 명세
tests/
```

새 API는 `app/api/routes/`에서 같은 화면의 라우터에 넣고, 라우터 파일을 새로 만들면
`app/main.py`의 `include_router` 목록에 더합니다. 라우터는 설정이나 공용 객체를 직접
만들지 않고 `app/api/common.py`·`app/api/dependencies.py`의 의존성으로 받습니다.

## 로컬 개발

Python 3.11 이상, Git, Docker Compose를 사용합니다. 로컬 Compose는 PostgreSQL 16과 pgvector, Redis 7을 구성합니다. 의존성과 개발 도구는 [pyproject.toml](pyproject.toml)에 정의되어 있습니다.

### Docker Compose로 실행

저장소 루트에서 `.env`를 만들고 `DALM_JWT_SECRET`을 32자 이상의 무작위 값으로 바꿉니다. `.env`는 Git에 커밋하지 않습니다.

```bash
cp .env.example .env
docker compose up --build -d
docker compose exec api alembic upgrade head
curl -fsS http://localhost:8000/health
curl -fsS http://localhost:8000/ready
```

API는 `localhost:8000`, PostgreSQL은 `localhost:5433`, Redis는 `localhost:6380`에서 접근합니다. `POSTGRES_PORT`와 `REDIS_PORT`로 DB와 Redis의 호스트 포트를 바꿀 수 있습니다. 로그는 `docker compose logs -f api`로 보고, 종료할 때는 `docker compose down`을 실행합니다.

### 호스트에서 API 실행

선택 설정까지 테스트할 때는 Compose로 DB와 Redis를 띄우고 API를 호스트에서 실행할 수 있습니다. `.env`는 위와 같이 먼저 준비합니다.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
docker compose up -d --wait postgres redis
set -a
source .env
set +a
alembic upgrade head
uvicorn app.main:app --reload
```

- Apple 로그인은 `DALM_APPLE_CLIENT_IDS`에 실제 Bundle ID 또는 Service ID를 쉼표로 구분해 설정합니다.
- 사진 업로드·조회에는 `DALM_S3_BUCKET`, 해당 버킷 리전(`AWS_DEFAULT_REGION`)과 저장소 접근 권한이 필요합니다. 클라이언트는 사진 조회 API에서 받는 짧은 수명의 서명 URL을 사용합니다.
- 로컬에서 AI 파이프라인을 검증하려면 API와 워커에 같은 `DALM_INTERNAL_API_KEY`를 설정하고 별도 터미널에서 아래 스크립트를 실행합니다. 검증 워커와 임베딩 워커는 각각 별도 터미널에서 실행합니다. 각 명령에 `--once`를 붙이면 한 건만 처리합니다.

```bash
python -m scripts.run_photo_validation_worker
python -m scripts.run_photo_embedding_worker
```

## Flutter 연동

운영 Base URL에는 `/v1`을 포함합니다.

```dotenv
API_BASE_URL=https://dalm-api.duckdns.org/v1
```

로컬에서는 `http://localhost:8000/v1`을 사용합니다. Android Emulator에서는 호스트의 API에 `http://10.0.2.2:8000/v1`로 접근합니다. 실제 기기에서는 개발 PC의 LAN 주소를 사용합니다.

### 공통 응답

성공 응답은 다음 형식을 사용합니다.

```json
{
  "data": {},
  "error": null
}
```

오류 응답은 Flutter의 `ApiErrorDto`가 읽을 수 있는 형식을 사용합니다.

```json
{
  "data": null,
  "error": {
    "code": "AUTHENTICATION_FAILED",
    "message": "인증 토큰이 유효하지 않거나 만료되었습니다.",
    "request_id": "request-uuid"
  }
}
```

### Apple 로그인

Flutter의 `sign_in_with_apple` 등으로 받은 `identityToken`을 그대로 전달합니다. 이메일과
이름은 최초 승인 시에만 제공될 수 있으므로 로그인 요청의 사용자 식별값으로 사용하지
않습니다.

```http
POST /v1/auth/apple
Content-Type: application/json

{"identity_token":"<Apple identityToken JWT>"}
```

서버는 Apple 공개키로 JWT 서명과 `iss`, `aud`, `exp`를 검증합니다. iOS Bundle ID와
웹 Service ID를 쉼표로 구분해 `DALM_APPLE_CLIENT_IDS`에 설정할 수 있습니다.

성공 응답과 상태 코드는 카카오 로그인과 같습니다. 신규 회원은 `201`, 기존 회원은
`200`이며 응답의 DALM Access/Refresh Token을 이후 API 호출에 사용합니다.

### 토큰 재발급

`POST /v1/auth/refresh`는 Access Token 인증 없이 호출합니다.

```json
{
  "refresh_token": "..."
}
```

성공하면 두 토큰을 모두 새 값으로 교체합니다.

```json
{
  "data": {
    "access_token": "...",
    "refresh_token": "...",
    "token_type": "Bearer",
    "expires_in": 1800
  },
  "error": null
}
```

- 보호 API에는 `Authorization: Bearer <access_token>` 헤더를 전송합니다.
- 로그인과 재발급 요청에는 기존 Access Token을 첨부하지 않습니다.
- 재발급 요청 자체가 401이면 무한 재시도하지 않고 저장된 두 토큰을 삭제합니다.
- 동시에 여러 요청이 401이어도 프론트는 재발급 요청을 한 번만 실행해야 합니다.

### 홈 화면

`GET /v1/home`은 로그인한 사용자의 오늘 사진, 탐색 중인 사진 목록, 확인할 새 매칭과 오늘 업로드 가능 여부를 반환합니다. 화면 상태는 `EMPTY`, `TODAY_AVAILABLE_WITH_HISTORY`, `TODAY_SEARCHING`, `PREVIOUS_MATCHED`, `TODAY_MATCHED`입니다.

## 운영

시드니의 개인 AWS EC2가 API와 PostgreSQL·Redis를 실행하고, 사진은 비공개 S3에 보관합니다. Caddy가 HTTPS를 처리하고 API 블루·그린 슬롯을 전환합니다. OCI 시드니의 AI 워커는 사설 경로로 사진 검증·임베딩·매칭 설명 작업을 처리합니다. GitHub CI를 통과한 `main`은 EC2에서 자동 배포합니다.

배포 상태 확인, AI 워커, FCM, 사진 유지보수, 신고 검토, 롤백은 [시드니 운영 가이드](deploy/aws/README.md)를 참고합니다.

## 개발 검증

모델 변경과 해당 Alembic 마이그레이션을 같은 PR에 포함합니다. 커밋 전에 Ruff를 실행하고 PR 전에는 테스트도 확인합니다. 협업과 병합 절차는 [CONTRIBUTING.md](CONTRIBUTING.md)에 있습니다.

```bash
ruff check app tests alembic scripts deploy/aws
pytest -q
```

서비스 설계와 데이터 모델은 [통합 명세](docs/notion-dalm-spec-v2/00-DALM-DB-및-기능-명세서.md)에서 확인합니다.
