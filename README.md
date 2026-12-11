# uptime-notifier

GitHub Actions로 웹 서비스를 주기적으로 헬스체크하고, 장애가 나면 텔레그램으로 알려주는 도구입니다.
**공개(public) 저장소에서 돌리는 것을 전제로** 만들어서, 체크 대상 URL·텔레그램 토큰·채팅 ID는 전부 GitHub Secrets에만 두고 로그에도 남기지 않습니다.

## 주요 기능

- **여러 URL 체크**: `TARGETS_JSON` 시크릿 하나에 JSON 리스트로 관리
- **HEAD / GET / POST** (PUT, PATCH, DELETE, OPTIONS도 지원), 쿼리 파라미터·헤더·JSON/폼/원문 바디
- **성공 조건**: 기대 상태 코드(기본 `200-399`, `401`, `403` / 대상별 `200`, `2xx` 등 지정 가능), 응답 본문 포함 문자열, 최대 응답 시간
- **재시도**와 타임아웃: 일시적인 네트워크 오류로 알림이 오지 않게. 새 장애는 알리기 전에 30초 뒤 한 번 더 확인(`confirm_delay`)
- **구간별 장애 체크**: DNS → TCP → TLS → TTFB → HTTP/본문 단계별 응답 시간 측정 및 정확한 장애 구간(`fail_stage`) 판별
- **장애 원인 분석 및 자동 그룹화**: 서버 꺼짐 / 서비스만 꺼짐 / 응답·연결 지연 / DNS / TLS / HTTP 오류 원인 판별과 함께, 동일 서버 IP·`/24` 대역·루트 도메인 기준으로 장애/복구 대상을 자동 그룹화하여 카드형 메시지로 전송 (근거와 구간 시간은 결과 리포트에 포함)
- **상태 기반 알림**: 정상→장애, 장애→복구로 바뀔 때만 알림 (실행마다 같은 알림이 쌓이지 않음)
  - N회 연속 실패 시에만 알림(`alert_after`), 장애 지속 시 주기적 재알림(`reminder_minutes`)
  - 복구 알림에 장애 지속 시간 표시
  - **적응형 복구 추적**: 평소엔 10분 주기를 유지하고, 장애 중인 대상이 있을 때만 같은 실행 안에서 1분 간격(최대 7분 30초)으로 추적해 복구 즉시 알림 (`RECOVERY_WATCH_SECONDS`, `RECOVERY_WATCH_INTERVAL`)
- **비공개 유지**: URL·호스트·헤더 값을 로그에서 마스킹, 상태 파일엔 해시만 저장
- **외부 cron으로 정확한 10분 주기 실행**: [cron-job.org](https://cron-job.org)가 GitHub API(`workflow_dispatch`)를 호출 (GitHub 스케줄 지연 회피)
- **텔레그램 테스트 메시지** (`send_test_message`)
- **정상 상태 요약**: 매일 09시·17시(설정 가능)에 하루 한 번씩 "이상 없음" 요약 전송. 실행 방식(cron-job.org, 수동)과 관계없이 같은 규칙
- **무음 시간대**: 평일 22~08시, 토·일 22~10시엔 소리 없이 전송 (`QUIET_HOURS`, `QUIET_HOURS_WEEKEND`로 변경)
- **결과 기록 API**: 체크 결과를 지정한 API로 JSON POST (`REPORT_URL`, 기본 `REPORT_MODE=all`로 매 실행 전체 전송, `error` 설정 시 실패 대상만 전송)
- 의존성 없음 (Python 표준 라이브러리만 사용)

## 빠른 시작

1. 텔레그램 봇 토큰과 알림 받을 채팅 ID를 준비합니다.
2. 체크할 대상을 JSON으로 작성합니다. → [설정 레퍼런스](docs/configuration.md), [예시](examples/targets.example.json)
   - 대상 `name`은 공개 로그에 찍히니 중립적인 이름(`web`, `api-1`)으로 짓고, URL은 로그에 남지 않습니다.
3. 저장소 **Settings → Secrets and variables → Actions**의 **Secrets 탭**(Variables 탭 아님)에 등록합니다. `TARGETS_JSON`은 `jq -c . targets.json`으로 한 줄로 압축해서 넣으세요.

   | 이름 | 필수 | 내용 |
   |---|---|---|
   | `TELEGRAM_BOT_TOKEN` | ✅ | BotFather가 준 봇 토큰 |
   | `TELEGRAM_CHAT_ID` | ✅ | 알림 받을 채팅 ID |
   | `TARGETS_JSON` | ✅ | 체크 대상 JSON |
   | `TELEGRAM_THREAD_ID` | | 포럼(토픽) 그룹의 토픽 ID |
   | `REPORT_URL` | | 체크 결과 기록을 받을 API 주소 (기본 매 실행 전체, `REPORT_MODE=error` 시 실패 대상만) → [리포트 API](docs/configuration.md#결과-리포트-api) |
   | `REPORT_HEADERS` | | 리포트 API 인증 헤더 (JSON 객체) |

4. 선택 설정은 같은 화면의 **Variables 탭**에 등록합니다 (비워 두면 기본값 사용).

   | 이름 | 기본값 | 설명 |
   |---|---|---|
   | `REPORT_MODE` | `all` | 리포트 API 전송 범위: `all`(성공·실패 전체), `error`(실패 대상만) |
   | `ALERT_TIMEZONE` | `Asia/Seoul` | 알림·요약 기준 시간대 |
   | `SUMMARY_HOURS` | `9,17` | 매일 상태 요약 시각 (`off`로 비활성화) |
   | `QUIET_HOURS` | `22-8` | 평일 무음 시간대 (`off`로 비활성화) |
   | `QUIET_HOURS_WEEKEND` | `22-10` | 주말 무음 시간대 |
   | `RECOVERY_WATCH_SECONDS` | `450` | 장애 시 복구 추적 최대 시간(초, 실행 시작 기준). `0` 또는 `off`로 비활성화 |
   | `RECOVERY_WATCH_INTERVAL` | `60` | 장애 시 복구 추적 체크 간격(초, 최소 `5`) |

5. **Actions → Health Check → Run workflow**에서 `send_test_message`를 체크하고 실행해 텔레그램 수신을 확인합니다. 요약을 바로 받아 보려면 `send_summary`를 체크합니다.
6. [cron-job.org에 10분마다 실행하는 작업을 등록](docs/cron-job-org.md)합니다 (이 저장소만 Actions 쓰기 권한을 준 토큰 사용).
7. 이후엔 10분마다 체크해서 이상이 있을 때만 알림이 오고, 매일 09시·17시(KST)경에 "이상 없음" 요약이 옵니다.

## 문서

- [설치 가이드](docs/setup.md): 대상 작성, 시크릿 등록, 첫 실행
- [설정 레퍼런스](docs/configuration.md): `TARGETS_JSON` 형식과 필드, 예시
- [cron-job.org로 10분마다 실행](docs/cron-job-org.md): 토큰 발급, 작업 등록, 알림 규칙, 요금
- [로컬 테스트](docs/local-testing.md): 내 PC에서 실행하고 단위 테스트 돌리기
- [운영 및 보안 가이드](docs/operations.md): 실행 주기, 비용, 공개 저장소 보안 체크리스트, 문제 해결

## 구조

```
.github/workflows/healthcheck.yml   # 헬스체크 (cron-job.org가 10분마다 workflow_dispatch로 실행)
.github/workflows/test.yml          # 단위 테스트 (시크릿 사용 안 함)
scripts/healthcheck.py              # 체크/알림 로직
tests/test_healthcheck.py           # 단위 테스트
examples/targets.example.json       # TARGETS_JSON 예시 (가짜 값)
docs/                               # 한국어 가이드
```

## 알림 예시

실행 한 번에 상태가 바뀐 대상만 모아 메시지 하나로 보내며, 같은 서버 IP·`/24` 대역·루트 도메인 대상은 자동으로 묶여 표시됩니다.

```
🚨 서비스 장애 감지 (3건)
🕒 2026-11-28 10:30:25

━━━━━━━━━━━━━━━━━━
🖥️ 203.0.113.10 · 2/2 전체 장애 (동일 서버)
• 구간: DNS ✅ → TCP ✅ → TLS ✅ → TTFB ✅ → HTTP ❌ (503)
• 원인: ⚙️ 서비스 일시 중단
• 대상:
  ├ api.example.com/health  (HTTP 503)
  └ admin.example.com  (HTTP 503)

━━━━━━━━━━━━━━━━━━
🔴 www.example.com
• 상태: 응답 없음 · 시도 3회 (재확인 포함)
• 구간: DNS 14ms ✅ → TCP 45ms ✅ → TLS 81ms ✅ → TTFB ❌ (15s 타임아웃)
• 원인: 🐢 응답 지연 (서버는 켜져 있음) · 응답 대기 타임아웃
```

```
📋 서비스 체크 결과
🕒 2026-11-28 12:07:10

🚨 장애 감지 (1건)
━━━━━━━━━━━━━━━━━━
🔴 api.example.com/orders
• 상태: HTTP 502 · 시도 3회 (재확인 포함)
• 구간: DNS 12ms ✅ → TCP 38ms ✅ → TLS 72ms ✅ → TTFB 95ms ✅ → HTTP ❌ (502)
• 원인: ⚙️ 애플리케이션 다운 추정

✅ 정상 복구 (1건)
━━━━━━━━━━━━━━━━━━
✅ 200 0.2s api.example.com/health · 장애 2시간
```

시각은 한국 시간(KST) 기준입니다. URL은 비공개 텔레그램 채팅에만 표시되고 Actions 로그에는 남지 않습니다. 형식 전체는 [설정 레퍼런스](docs/configuration.md#알림-메시지-형식)에 있습니다.
