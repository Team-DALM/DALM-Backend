# 시드니 운영 가이드

운영 API는 [https://dalm-api.duckdns.org](https://dalm-api.duckdns.org)입니다. API는 개인 AWS 계정의 시드니 리전(`ap-southeast-2`) EC2에서 실행합니다. 공개 사진 요청은 API를 통해 권한을 확인한 뒤 비공개 S3의 서명 URL로 연결합니다. EC2 인스턴스 역할에 버킷 접근 권한을 부여합니다.

## EC2 접속과 상태 확인

시드니 리전 AWS CloudShell에서 대상 인스턴스의 상태와 현재 공인 IP를 확인합니다. 인스턴스 ID와 운영 도메인의 DNS 레코드를 대조한 뒤 SSM으로 접속합니다.

```bash
aws ec2 describe-instances --region ap-southeast-2 --instance-ids i-07da4e0dc50adf680   --query 'Reservations[].Instances[].[InstanceId,State.Name,PublicIpAddress]' --output table
dig +short dalm-api.duckdns.org A
aws ssm start-session --region ap-southeast-2 --target i-07da4e0dc50adf680
```

접속 후 다음 명령으로 공개 경로와 워커가 사용하는 루프백 경로를 확인합니다. `/health`는 API 프로세스, `/ready`는 PostgreSQL과 Redis의 연결 상태를 확인합니다.

```bash
curl -fsS --max-time 5 https://dalm-api.duckdns.org/ready
curl -fsS --max-time 5 http://127.0.0.1:8000/ready
sudo docker ps --format '{{.Names}} {{.Image}} {{.Status}}'
sudo systemctl is-active dalm-deploy.timer
sudo journalctl -u dalm-deploy.service -n 30 --no-pager
```

## 자동 배포와 API 슬롯

- 운영 환경 파일은 `/opt/dalm/deploy/aws/.env`입니다. 공유 Redis, 마이그레이션, 사진 유지보수는 `dalm-aws` Compose 프로젝트에서 실행합니다. 이 프로젝트와 API 슬롯은 `/opt/dalm/deploy/aws/compose.yaml`과 `/opt/dalm-db/api-network.yaml`을 함께 사용합니다. PostgreSQL은 별도 Compose 프로젝트에서 운영합니다. [PostgreSQL 구성과 복원 절차](postgres/README.md)
- `dalm-deploy.timer`가 `/usr/local/sbin/dalm-sydney-deploy`를 호출합니다. 배포 스크립트는 CI를 통과하고 운영 AI 기능과 이미 적용된 `0022_match_explanation_jobs`를 포함한 `main`으로 이미지를 빌드하고 DB 마이그레이션을 적용합니다.
- 블루는 `dalm-aws-blue-api-1`(`127.0.0.1:8001`), 그린은 `dalm-aws-green-api-1`(`127.0.0.1:8002`)입니다. 두 슬롯이 DB와 Redis를 공유하며 포트는 `/etc/dalm-deploy/blue-green.yaml`에서 설정합니다.
- `/usr/local/sbin/dalm-sydney-api-slot`이 대기 슬롯의 `/ready`를 확인한 뒤 `dalm-caddy`를 전환합니다. 공개 HTTPS와 루프백 `127.0.0.1:8000`의 준비 상태를 모두 확인한 뒤 이전 슬롯을 종료합니다.
- 활성 Caddy 설정은 `/etc/dalm-caddy/Caddyfile`입니다. Caddy는 인증서를 자동 갱신하고 공개 `/internal` 및 하위 경로를 차단합니다. 요청 본문 한도는 32 MiB이며 API의 사진 파일 한도는 30 MiB입니다.

## 롤백과 배포 재개

배포와 롤백은 `/run/lock/dalm-deploy.lock`을 공유합니다. 슬롯 전환은 잠금을 관리하는 배포 또는 롤백 명령을 통해 실행합니다.

```bash
sudo /usr/local/sbin/dalm-sydney-rollback --check
sudo /usr/local/sbin/dalm-sydney-rollback
```

`--check`로 `dalm-api:rollback`과 현재 DB 리비전을 확인합니다. 현재 리비전이 롤백 이미지의 Alembic 헤드와 일치할 때 API와 사진 유지보수를 함께 전환합니다. 롤백은 스키마 다운그레이드 없이 진행합니다.

롤백을 시작하면 `/etc/dalm-deploy/hold`를 만들어 자동 배포를 보류합니다. 전환이 실패해도 보류 상태가 유지됩니다. 공개·루프백 `/ready`, 활성 슬롯과 이미지 태그, 타이머를 확인합니다. 수정된 `main`의 CI 통과를 확인한 뒤 자동 배포를 재개합니다.

```bash
sudo docker image inspect -f '{{json .RepoTags}}' dalm-api:rollback
sudo /usr/local/sbin/dalm-sydney-rollback --resume
```

## 디스크와 사진 유지보수

이미지 빌드 직전과 배포 성공 직후 `dalm-sydney-disk-cleanup`을 실행합니다. 운영 이미지, 컨테이너가 참조하는 이미지, `dalm-api:rollback`을 보존하면서 미사용 `dalm-api` 이미지, 정리 가능한 종료 슬롯 컨테이너와 BuildKit 캐시를 정리합니다. 수동으로 정리할 때는 먼저 후보를 확인합니다.

```bash
sudo flock -w 30 /run/lock/dalm-deploy.lock /usr/local/sbin/dalm-sydney-disk-cleanup
sudo flock -w 30 /run/lock/dalm-deploy.lock /usr/local/sbin/dalm-sydney-disk-cleanup --apply
df -h /
```

루트 EBS 암호화 교체 작업의 실행 결과는 SSM Automation `DALM-Sydney-EncryptRoot-20261210` 버전 2에서 확인합니다. 이 작업은 2026년 12월 10일 05:00 KST에 한 번 실행하도록 예약했으며, 암호화된 복제본으로 교체하고 원본 볼륨을 분리해 복구용으로 보존하도록 구성했습니다. 정기 DB 백업과 스냅샷 생성은 이 작업 범위에 포함되지 않습니다.

`dalm-aws`의 `photo-maintenance` 서비스는 30초마다 탐색 기한이 지난 사진을 `EXPIRED`로 바꾸고 삭제 대기 중인 사진 데이터를 정리합니다.

## OCI AI 워커

OCI 시드니에서 `~/dalm-sydney/worker`의 Compose 프로젝트 `dalm-sydney`로 `ai-worker`를 실행합니다. `../worker-network.yaml`과 `dalm-sydney-tunnel`을 사용해 EC2의 루프백 API에 접속합니다. 작업 선점 및 결과·실패 전달에는 `X-DALM-Internal-Key` 헤더와 API의 `DALM_INTERNAL_API_KEY`를 사용합니다.

워커는 사진 검증·임베딩과 매칭 설명 작업을 처리합니다. 검증 결과의 AI 사진 제목은 API가 저장합니다. 2026년 12월 10일에 배포한 DALM-AI 리비전은 `e387672dea630334abcfa1084d1a470334cc65cf`이며 Gemini 사진 제목 기능을 활성화했습니다.

## FCM 시스템 푸시

운영 Firebase 프로젝트는 `dalm-8c65b`입니다. 운영 환경 파일의 `DALM_FCM_PROJECT_ID`와 `DALM_FCM_CREDENTIALS_JSON`을 사용합니다. 자격 증명은 IMDSv2를 사용하는 외부 계정 형식이며, Workload Identity Federation 공급자 `ec2-sydney-production`은 시드니 운영 EC2 세션만 허용합니다. iOS 발송에는 Firebase의 APNs 설정도 필요합니다.

발송은 사용자 수신 설정을 따릅니다. 기록 알림과 방해 금지는 한국 시간 기준이며, 기록 알림은 당일 기록이 없는 사용자를 대상으로 하루 한 번 예약합니다. 발송 실패는 재시도하며 FCM에서 등록 해제를 확인한 토큰은 제거합니다. 앱은 `notification_id`로 중복 전달을 처리할 수 있습니다.

## 신고 운영 API

EC2에서 루프백 주소 `http://127.0.0.1:8000`으로 아래 경로를 호출합니다. 각 요청에 `X-DALM-Moderation-Key` 헤더를 전달합니다.
`DALM_MODERATION_OPERATOR_KEYS_JSON`에 운영자 ID별 고유 키를 JSON으로 설정하면 감사
기록에 운영자 ID가 남습니다. 기존 `DALM_MODERATION_API_KEY`로 호출한 작업은
`shared-key`로 기록됩니다. 키는 운영 환경 파일에 저장합니다.

| 요청 | 동작 |
| --- | --- |
| `GET /internal/v1/reports` | 신고 목록 조회. `status`, `size`, `cursor` 지원 |
| `GET /internal/v1/reports/{report_id}` | 신고 사유와 대상 사진·엽서·사용자 정보 조회 |
| `GET /internal/v1/reports/{report_id}/image` | 대상 사진의 60초 유효 접근 URL로 이동 |
| `PATCH /internal/v1/reports/{report_id}/status` | 본문의 `status`를 `REVIEWING`, `RESOLVED`, `REJECTED` 중 하나로 변경 |
| `POST /internal/v1/reports/{report_id}/actions` | 검토 중 또는 조치 완료한 신고에 대해 본문 `action`으로 `RESTRICT_CONTENT` 또는 `RESTRICT_USER` 적용 |

접수된 신고는 검토 중 상태를 거쳐 종료합니다. 제재를 적용한 뒤 상태를 종료하면
신고자에게 결과 알림이 생성됩니다. 콘텐츠 제한은 앱에서 사진이나 엽서의 노출을
차단하고 운영 검토용 증거를 보존합니다. 사용자 제재는 계정을 `RESTRICTED`로
변경하고 기존 세션의 앱 API 접근 및 갱신을 차단합니다.

목록·상세·사진 조회 승인 및 상태 변경·제재는 PostgreSQL의
`moderation_audit_events`에 기록됩니다. 감사 로그에는 키나 콘텐츠 본문을 저장하지 않습니다.
