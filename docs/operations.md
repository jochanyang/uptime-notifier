# 운영 및 보안 가이드

## 실행 주기: GitHub 스케줄 대신 cron-job.org

GitHub Actions 스케줄(`schedule`)은 정밀한 모니터링 도구가 아닙니다.

- **실행이 지연되거나 건너뛰어집니다.** GitHub 부하가 높을 때(특히 매시 정각) 수 분~수십 분 늦어지거나 아예 실행되지 않습니다.
- 공개 저장소에서 **60일 동안 활동이 없으면 스케줄 워크플로가 자동으로 비활성화**됩니다.
- cron 시간은 UTC 기준이고, 기본 브랜치의 워크플로 파일로만 동작합니다.

그래서 이 저장소는 **[cron-job.org](cron-job-org.md)가 매시간 GitHub API로 워크플로를 실행**합니다. `schedule`은 워크플로에 주석으로만 남아 있습니다.

- 외부 호출(`workflow_dispatch`)은 보통 수 초 안에 시작되고, 60일 자동 중지 대상이 아닙니다.
- 주기를 바꾸려면 cron-job.org 작업의 Execution schedule만 바꾸면 됩니다. 단 `reminder_minutes`는 주기의 배수로 맞추세요.
- 1시간 주기에선 **장애 감지까지 최대 1시간**이 걸립니다. 1분 단위 감지가 필요하면 UptimeRobot, Better Stack 같은 전용 서비스를 함께 쓰세요.
- cron-job.org에 저장한 GitHub 토큰은 만료일이 있습니다. 만료 전에 새로 발급해 cron-job.org의 `Authorization` 헤더를 바꿔 주세요.

### GitHub 스케줄을 백업으로 켜는 경우

`.github/workflows/healthcheck.yml`의 `schedule` 주석을 풀면 GitHub도 매시간 실행합니다. 중복 실행돼도 알림·요약은 중복되지 않습니다. 이 경우엔 아래 60일 자동 중지를 유의하세요.

## 60일 비활성 자동 중지

GitHub 스케줄을 켠 경우에만 해당합니다. 공개 저장소에서 **60일 동안 저장소 활동(커밋 등)이 없으면** GitHub이 스케줄 워크플로를 비활성화하고, 그러면 cron-job.org의 호출도 `422`로 실패합니다.

- **Actions** 탭 상단에 "This workflow is disabled" 배너가 보이면 **Enable workflow**로 되살립니다.
- cron-job.org의 실패 알림 메일을 켜 두면 바로 알 수 있습니다.

## 비용 (Actions 사용 시간)

| 저장소 | GitHub 호스팅 표준 러너 비용 |
|---|---|
| **공개(public)** | **무료, 사용 시간 제한 없음** |
| 비공개(private) | 플랜별 무료 시간 후 과금 (Free 플랜 월 2,000분) |

이 프로젝트는 공개 저장소라 비용이 들지 않습니다.

나중에 저장소를 비공개로 바꾼다면 계산해 보세요. **작업(job)마다 1분 단위로 올림**되어 과금되므로, 한 번 실행이 20초여도 1분으로 계산됩니다.

| 주기 | 월 실행 횟수 | 월 사용량 (실행당 1분) |
|---|---|---|
| **1시간 (현재)** | 약 720회 | 약 720분 → 무료 범위 |
| 30분 | 약 1,440회 | 약 1,440분 → 무료 범위 |
| 15분 | 약 2,880회 | 약 2,880분 → 초과 |
| 5분 | 약 8,640회 | 약 8,640분 → 초과 |

주의: 무료 시간과 요금은 바뀔 수 있으니 [GitHub Actions 요금 문서](https://docs.github.com/billing/managing-billing-for-github-actions/about-billing-for-github-actions)에서 최신 내용을 확인하세요.

실행 시간을 줄이려면 대상 수가 많아도 병렬로 체크되니 문제없고, `timeout`과 `retries`를 너무 크게 잡지 않는 것이 중요합니다(장애 시 `timeout × (retries+1) + retry_delay × retries`만큼 걸림).

## 공개 저장소 보안 체크리스트

공개 저장소의 **Actions 실행 로그와 Summary는 누구나 볼 수 있습니다.** 이 도구는 다음과 같이 비밀을 지킵니다.

| 비밀 | 보관 위치 | 로그 노출 | 비고 |
|---|---|---|---|
| 봇 토큰, 채팅 ID | Secrets | 마스킹(`***`) | 스크립트가 출력하지 않음 |
| 리포트 API 주소·인증 헤더 | `REPORT_URL`, `REPORT_HEADERS` Secret | 출력 안 함 + 마스킹 | |
| URL, 호스트, 경로, 쿼리 값 | `TARGETS_JSON` Secret | 출력 안 함 + `::add-mask::`로 이중 마스킹 | 에러 메시지에 호스트가 섞여도 가려짐 |
| 헤더·파라미터·바디 값 | `TARGETS_JSON` Secret | 출력 안 함 + 마스킹 | |
| 상태 정보 | Actions 캐시 | - | 대상 키는 HMAC 해시, 나머지는 횟수·시각뿐 |
| 대상 `name` | Secret | **노출됨** | 중립적인 이름 사용 권장 |

직접 확인해야 할 것:

- [ ] **실제 `targets.json`, `.env`를 커밋하지 않기.** `.gitignore`에 들어 있지만 `git add -f`는 막지 못합니다. 실수로 푸시했다면 커밋을 지우는 것만으로는 부족하니 **토큰·헤더 키를 바로 재발급**하세요.
- [ ] **대상 `name`을 중립적으로** (`api`, `web-1` 등). 이름은 로그·Summary에 그대로 찍힙니다.
- [ ] **Settings → Actions → General → Fork pull request workflows**에서 `Require approval for all external contributors` 선택.
  포크 PR의 워크플로에는 시크릿이 전달되지 않지만, 승인 없이 남의 코드가 실행되는 것 자체를 막는 게 안전합니다.
- [ ] 워크플로에 `pull_request_target` 트리거를 **추가하지 않기**. 이 트리거는 포크 코드에 시크릿을 노출시킬 수 있습니다.
- [ ] 워크플로를 수정할 때 시크릿을 `echo` 하거나, `set -x`로 디버깅하거나, 파일로 만들어 artifact로 올리지 않기.
- [ ] 헤더에 넣는 인증 토큰은 **헬스체크 전용, 최소 권한(읽기 전용)** 토큰으로 발급하기.
- [ ] (선택) 공급망 공격 대비로 외부 액션을 태그(`@v4`) 대신 **커밋 SHA로 고정**하고 Dependabot으로 업데이트 받기.
- [ ] (선택) **Settings → Code security → Secret scanning / Push protection** 켜기. 토큰을 실수로 푸시하면 막아줍니다(공개 저장소 무료).

### 알아두면 좋은 동작

- GitHub은 시크릿 값을 로그에서 자동으로 `***` 처리하지만, `TARGETS_JSON`처럼 JSON 전체가 하나의 시크릿이면 **그 안의 URL 일부만 출력되는 경우는 자동으로 가려지지 않습니다.** 그래서 스크립트가 URL·호스트·값을 개별로 마스킹 등록합니다.
- 상태 캐시는 같은 저장소의 다른 브랜치·PR 워크플로에서도 복원될 수 있습니다. 그래서 상태 파일에는 URL을 넣지 않고 해시만 저장합니다.
- 텔레그램 알림에는 전체 URL과 에러 상세가 그대로 들어갑니다(비공개 채팅이므로). 텔레그램에서도 URL을 숨기고 싶으면 대상에 `show_url: false`를 넣으면 이름만 표시됩니다.
- 알림을 그룹으로 받는다면 그 그룹의 모든 멤버가 URL을 볼 수 있다는 점을 고려하세요.

## 모니터 자체를 감시하기 (하트비트)

cron-job.org나 GitHub 토큰이 멈추거나, 워크플로가 비활성화되거나, 시크릿이 잘못되면 **장애 알림도 안 옵니다.** "알림이 없다 = 정상"이 아닐 수 있다는 뜻입니다.

이를 위해 [healthchecks.io](https://healthchecks.io)(무료 플랜 있음) 같은 dead man's switch 서비스를 연결할 수 있습니다.

1. healthchecks.io에서 체크를 만들고 Period를 `1시간`, Grace를 `30분` 정도로 설정
2. 알림 채널로 텔레그램을 연결
3. 발급된 핑 URL을 `HEARTBEAT_URL` 시크릿에 등록

이제 매 실행 끝에 핑을 보내고, 일정 시간 핑이 없으면 healthchecks.io가 알려줍니다.

## 문제 해결

| 증상 | 확인할 것 |
|---|---|
| `config error: TARGETS_JSON is empty` | 시크릿 이름 오타, 또는 포크/다른 저장소에서 실행 |
| `config error: ... not valid JSON (line X, column Y)` | 로컬에서 `jq . targets.json`으로 문법 확인 후 다시 등록 |
| `Telegram send failed: HTTP 401` | 봇 토큰이 잘못됐거나 재발급됨 |
| `Telegram send failed: HTTP 400: chat not found` | 채팅 ID 오류, 또는 봇에 먼저 메시지를 보내지 않음 / 그룹에서 봇이 빠짐 |
| `Telegram send failed: HTTP 403: bot was blocked` | 1:1 채팅에서 봇을 차단함 |
| 대상은 정상인데 계속 `DOWN` | 서버 방화벽·WAF(Cloudflare 등)가 GitHub 러너 IP(해외 데이터센터)를 차단하는지 확인. 헬스체크 경로만 허용하거나 인증 헤더로 통과시키기 |
| 정부·공공기관 사이트만 타임아웃/연결 실패 | 공공기관 사이트는 해외 IP 접속을 막는 경우가 많습니다. GitHub 러너는 해외(주로 미국)에 있어서 이런 사이트는 체크할 수 없습니다. 내 서버에서 그 사이트를 호출하는 중계 API를 만들어 그걸 체크하거나, 대상에서 빼세요 |
| www가 SNS 등 외부로 리다이렉트되고 429/403이 남 | 외부 사이트의 응답으로 판단 중입니다. `follow_redirects: false` + `expected_status: [301, 302, 307, 308]`로 내 서버까지만 확인 → [예시](configuration.md#리다이렉트-자체를-확인-리다이렉트-대상은-체크하지-않음) |
| `TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required` | 시크릿이 빈 값. Variables 탭이 아니라 **Secrets 탭**의 Repository secrets에 정확한 이름으로 넣었는지 확인 |
| `unexpected status 429` / `rate limited` | 대상 서버가 요청을 제한함. 기본(`treat_429_as: "up"`)으론 장애로 안 봄. [429 처리](configuration.md#429-요청-너무-많음-처리) 참고 |
| 로그에 `]`, `{` 같은 문자까지 `***`로 보임 | `TARGETS_JSON`을 여러 줄로 등록하면 GitHub이 줄마다 마스킹함. `jq -c`로 한 줄로 압축해 다시 등록 |
| `HEAD` 요청만 실패(405) | 서버가 HEAD를 지원하지 않음 → `GET` 사용 |
| 응답 시간이 예상보다 김 | GitHub 러너는 주로 미국에 있어서 한국 서버까지 왕복 지연이 큼. `max_response_ms`는 여유 있게 |
| 알림이 전혀 안 옴 | 이상이 없으면 09·17시 요약 외엔 안 오는 게 정상. Actions 탭에서 매시간 실행이 생기는지, cron-job.org 실행 기록의 응답 코드(204/200)를 확인. `send_test_message`로 테스트 |
| 매시간 "이상 없음"이 옴 | 예전 방식 워크플로가 남아 있거나 cron-job.org body에 `send_summary`를 넣은 경우. body는 `{"ref":"main"}`만 |
| cron-job.org 응답 401/403/404/422 | 토큰 만료·권한·주소 오타·워크플로 비활성화 → [응답 코드 표](cron-job-org.md#2-토큰이-동작하는지-먼저-확인-선택) |
| `report API failed: HTTP 401/403` 경고 | `REPORT_HEADERS`의 인증 값 확인. JSON 객체 형식인지 확인 |
| 같은 장애 알림이 반복됨 | 텔레그램 전송 실패로 상태가 저장되지 않았거나, 캐시가 삭제됨. 실행 로그 확인 |

## 상태 초기화

모든 대상을 "정상" 상태에서 다시 시작하려면 **Actions → Caches**에서 `healthcheck-state-`로 시작하는 캐시를 삭제하세요.
캐시는 7일간 접근이 없으면 GitHub이 자동 삭제하므로, 워크플로를 오래 꺼 두었다면 상태가 초기화된 채로 시작합니다.
