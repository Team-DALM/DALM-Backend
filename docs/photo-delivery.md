# 사진 전송: 현황과 축소본·캐시 설계

앱에서 사진이 늦게 뜨는 문제(한국→시드니 왕복 약 140ms, API 307 + 저장소 두 곳 연결, 목록 칸에도 원본)에 대한 백엔드 쪽 정리다.
리전 이전과 CloudFront 도입 계획은 이번 작업 범위에서 뺐다.

## 현황 (변경 전 코드 기준)

| 항목 | 내용 | 위치 |
| --- | --- | --- |
| 업로드 입력 | JPEG·PNG·WEBP, 최대 30 MiB(`DALM_PHOTO_MAX_BYTES`), 최소 800×1000, 비율 4:5(±0.01) | `app/photos/upload.py`, `app/core/config.py` |
| 저장 형식 | EXIF 회전을 적용한 뒤 RGB WebP(화질 90, method 6)로 다시 인코딩하고 EXIF를 지운다 | `process_photo` |
| 리사이즈 | 없음. 해상도는 올린 그대로(예: 3000×3750 원본이면 그대로 저장) | — |
| 저장 경로 | `photos/{user_id}/{photo_id}/original.webp`, 덮어쓰기 금지(`IfNoneMatch="*"`) | `app/api/routes/photos.py` `create_photo` |
| 버킷 리전 | 코드는 `AWS_DEFAULT_REGION`을 그대로 쓰고 기본값·`.env.example` 모두 `ap-northeast-2`(서울). 운영 `.env` 값은 저장소에 없어 확인하지 못했다 → `aws s3api get-bucket-location --bucket <버킷>`으로 확인 필요 | `app/core/config.py`, `deploy/aws/.env.example` |
| 307 대상 URL | S3 SigV4 presigned GET, 유효 900초(`DALM_PHOTO_SIGNED_URL_TTL_SECONDS`), 요청마다 새로 서명 → URL이 매번 다름 | `get_photo_image` |
| 307 응답 헤더 | `Cache-Control: no-store` | 같은 곳 |
| 저장소 객체 헤더 | `Content-Type: image/webp`만. `Cache-Control` 없음 | `S3PhotoStorage.upload` |

버킷이 정말 서울에 있다면 사진 한 장은 "한국→시드니(API, 권한 확인·307)" 다음 "한국→서울(S3)" 순서로 두 번 연결된다. 버킷이 시드니에 있다면 두 번 모두 시드니다. 운영 버킷 리전을 먼저 확인해야 한다.

## 바꾼 것

### 크기별 축소본

- `GET /v1/photos/{photo_id}/image?size=thumb|medium|full`
  - `thumb`: 긴 변 400px WebP(화질 80), `medium`: 긴 변 1080px WebP(화질 82), `full`·생략: 원본
  - 원본이 요청 크기보다 작거나 축소본이 아직 없으면 원본으로 보낸다. 실제로 준 크기는 `X-DALM-Image-Size` 헤더에 담는다.
  - 모르는 값은 422 `VALIDATION_ERROR`.
- 저장 경로: 원본 옆 `thumb.webp`, `medium.webp`. DB `photos.image_variants`(JSONB)에 `{"thumb": {"key", "width", "height"}, ...}`로 기록한다. `NULL`은 아직 안 만든 사진, `{}`는 원본이 작아 필요 없는 사진이다.
- 삭제 정리(`photo_purge`)가 축소본 객체도 함께 지운다.

**업로드 때 만드는 방식을 고른 이유**

| | 업로드 때 생성(채택) | 첫 요청 때 생성 |
| --- | --- | --- |
| 첫 조회 지연 | 없음. 홈의 "검증 중" 화면부터 바로 축소본 | 첫 사람은 S3 다운로드 + 리사이즈 + 업로드를 기다림(시드니↔저장소 왕복 포함) |
| 동시성 | 한 번만 실행 | 같은 사진을 여러 명이 동시에 처음 열면 중복 생성·경합 처리 필요 |
| 비용 | 업로드 요청이 약 0.3초 늘어남(3000×3750 기준, 기존 처리 약 2.2초) | API 프로세스가 요청 중에 이미지 처리 |
| 낭비 | 거절된 사진도 축소본이 생김(삭제 정리 때 함께 지워짐) | 열어 본 사진만 생성 |

검증 통과 시점에 만드는 안도 봤지만, 검증 결과는 AI 워커가 내부 API로 보내므로 그 요청 안에서 원본을 다시 내려받아야 하고, 검증 중 화면에서는 축소본을 쓸 수 없다.

같은 합성 사진(3000×3750)으로 잰 크기: 원본 WebP 1.9MB, medium 377KB, thumb 74KB. 실제 사진은 이보다 작다(합성 사진은 잡음이 많아 압축이 잘 안 되는 최악에 가까움).

### 캐시 헤더

- 저장소 객체: 새로 올리는 원본·축소본 모두 `Cache-Control: private, max-age=31536000, immutable`. 키마다 내용이 바뀌지 않기 때문이다. 기존 원본은 백필 스크립트의 `--set-cache-control`로 붙일 수 있다.
- 307 응답: `Cache-Control: private, max-age=<같은 URL을 재사용해도 되는 남은 초>`, `Vary: Authorization`.
- 서명 URL 재사용: 같은 사진·크기에는 `DALM_PHOTO_SIGNED_URL_REUSE_SECONDS`(기본 300초) 동안 같은 URL을 돌려준다. 서명 유효 시간이 900초이므로 돌려준 URL은 언제나 최소 600초 동안 유효하다. 재사용은 `ttl - 60`초를 넘지 않는다.
  - 권한 확인(삭제·차단·숨김·신고)은 요청마다 그대로 한다. URL만 재사용한다.
  - 캐시는 API 프로세스 메모리(최대 1만 개)다. 운영은 uvicorn 프로세스 하나라 충분하고, 블루·그린 전환 때 비워진다.
  - 같은 사진을 보는 다른 사용자도 같은 URL을 받는다. 이전에도 URL은 사용자별이 아니었으므로 노출 범위는 같다.

## 사람이 할 일

1. 운영 버킷 리전 확인: `aws s3api get-bucket-location --bucket "$DALM_S3_BUCKET"`
2. 마이그레이션 `0023_photo_image_variants` 적용(자동 배포가 main 반영 때 실행함). 되돌리기: `alembic downgrade 0022_match_explanation_jobs`(컬럼만 지움, 객체는 남아도 무해).
3. 백필(운영 EC2, `dalm-aws` 프로젝트 컨테이너 안):
   ```bash
   python -m scripts.backfill_photo_variants                      # 대상 수 확인(변경 없음)
   python -m scripts.backfill_photo_variants --apply --limit 100   # 100장씩 반복
   python -m scripts.backfill_photo_variants --apply --set-cache-control   # 원본에도 Cache-Control
   ```
   되돌리기: `UPDATE photos SET image_variants = NULL;` 하면 모든 요청이 원본으로 간다. 축소본 객체를 지우려면 `photos/*/*/thumb.webp`, `medium.webp`를 삭제한다.
