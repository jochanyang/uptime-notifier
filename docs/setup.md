# 설치 가이드

처음부터 알림을 받기까지의 순서입니다.

1. [체크 대상 JSON 작성](#1-체크-대상-json-작성)
2. [GitHub Secrets 등록](#2-github-secrets-등록)
3. [선택 설정 (Variables)](#3-선택-설정-variables)
4. [Actions 권한·보안 설정 확인](#4-actions-권한보안-설정-확인)
5. [첫 실행](#5-첫-실행)
6. [cron-job.org에 10분 주기 실행 등록](#6-cron-joborg에-10분-주기-실행-등록)

## 1. 체크 대상 JSON 작성

[예시 파일](../examples/targets.example.json)을 복사해 내 PC에 `targets.json`을 만듭니다. 이 파일명은 `.gitignore`에 들어 있어서 실수로 커밋되지 않습니다.

```bash
cp examples/targets.example.json targets.json   # 실제 주소로 수정
```

자주 쓰는 패턴은 아래와 같습니다. 필드 전체 설명은 [설정 레퍼런스](configuration.md)에 있습니다.

```json
{
  "defaults": { "timeout": 15, "retries": 1 },
  "targets": [
    { "name": "web", "url": "https://www.example.com", "method": "HEAD" },
    { "name": "api", "url": "https://api.example.com/health", "expected_status": [200] },
    {
      "name": "redirect-www",
      "url": "https://www.example.org",
      "method": "HEAD",
      "follow_redirects": false,
      "expected_status": [301, 302, 307, 308]
    },
    {
      "name": "search-api",
      "url": "https://api.example.com/v1/search",
      "method": "POST",
      "headers": { "Authorization": "Bearer REPLACE_ME" },
      "json": { "keyword": "test", "startDate": "2020-01-01", "endDate": "2099-12-31" },
      "expected_status": [200]
    }
  ]
}
```

- **다른 사이트로 리다이렉트하는 주소**(예: www → SNS 페이지)는 `follow_redirects: false`로 두고 3xx를 정상으로 지정하세요. 그래야 내 서버(nginx 등)까지만 확인하고, 리다이렉트된 외부 사이트의 429 같은 응답에 휘둘리지 않습니다.
- **POST 조회 API**에 날짜 조건이 필요하면 `endDate`를 `2099-12-31`처럼 먼 미래로 두세요. 시크릿에 고정된 값이라 시간이 지나도 범위를 벗어나지 않습니다.
- **429(요청 너무 많음)**는 기본적으로 장애로 보지 않습니다(`treat_429_as: "up"`). 429도 장애로 알림받으려면 해당 대상에 `"treat_429_as": "down"`을 넣으세요. → [429 처리](configuration.md#429-요청-너무-많음-처리)

> 💡 **`name`은 공개 로그에 그대로 찍힙니다.** 회사명이나 내부 시스템명처럼 서비스를 추측할 수 있는 이름 대신 `web`, `api-1` 같은 중립적인 이름을 쓰세요. URL은 로그에 찍히지 않습니다.

등록 전에 [로컬 테스트](local-testing.md)로 형식과 동작을 확인하는 걸 추천합니다.

```bash
python3 scripts/healthcheck.py --config targets.json --dry-run --summary
```

## 2. GitHub Secrets 등록

저장소 **Settings → Secrets and variables → Actions**로 가서 **Secrets 탭**의 **New repository secret**으로 등록합니다.

> ⚠️ **Variables 탭이 아니라 Secrets 탭**에 넣어야 합니다. Variables 탭이나 Environments, Codespaces, Dependabot 시크릿에 넣으면 워크플로에서 빈 값으로 보여서 `TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required` 오류로 실패합니다. 이름도 대소문자까지 정확히 같아야 합니다.

| 이름 | 필수 | 값 |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | ✅ | 텔레그램 봇 토큰 |
| `TELEGRAM_CHAT_ID` | ✅ | 알림 받을 채팅 ID |
| `TARGETS_JSON` | ✅ | 1단계 JSON (한 줄로 압축) |
| `TELEGRAM_THREAD_ID` | | 포럼(토픽) 그룹에서 특정 토픽으로 받을 때 그 토픽 ID |
| `REPORT_URL` | | 체크 결과 기록을 보낼 API 주소 (기본 매 실행 전체, `REPORT_MODE=error` 시 실패 대상만) → [결과 리포트 API](configuration.md#결과-리포트-api) |
| `REPORT_HEADERS` | | 리포트 API에 붙일 헤더 JSON. 예: `{"Authorization":"Bearer xxx"}` |

### `TARGETS_JSON`은 한 줄로

여러 줄 JSON을 그대로 붙여넣으면 GitHub이 줄마다 따로 마스킹해서, 로그의 `]`, `{` 같은 문자까지 `***`로 가려집니다. 동작은 하지만 로그를 읽기 어려워지니 한 줄로 압축해서 등록하세요.

```bash
jq -c . targets.json            # 출력된 한 줄을 복사해서 시크릿 값에 붙여넣기
```

[GitHub CLI](https://cli.github.com/)를 쓰면 바로 등록할 수 있고, 쉘 히스토리에도 값이 남지 않습니다.

```bash
gh secret set TELEGRAM_BOT_TOKEN                     # 프롬프트에 붙여넣기
gh secret set TELEGRAM_CHAT_ID
jq -c . targets.json | gh secret set TARGETS_JSON
```

> 💡 시크릿은 등록 후 다시 볼 수 없습니다. 원본 `targets.json`은 비밀번호 관리자 등 안전한 곳에 보관하세요. 대상을 추가하거나 바꿀 땐 파일을 고친 뒤 같은 방법으로 다시 등록합니다.

## 3. 선택 설정 (Variables)

비밀이 아닌 설정은 같은 화면의 **Variables 탭**에 넣습니다. 넣지 않으면 기본값으로 동작합니다.

| 이름 | 기본값 | 설명 |
|---|---|---|
| `ALERT_TIMEZONE` | `Asia/Seoul` | 알림에 찍히는 시각과 요약 시각의 기준 시간대 |
| `SUMMARY_HOURS` | `9,17` | 매일 전체 상태 요약을 보낼 시각. 예: `9`, `8,12,18`. 끄려면 `off` → [정상 상태 요약](configuration.md#정상-상태-요약) |
| `QUIET_HOURS` | `22-8` | 평일(월~금) 무음 시간대. 이 시간엔 소리 없이 전송. 끄려면 `off` → [무음 시간대](configuration.md#무음-시간대-야간주말-아침) |
| `QUIET_HOURS_WEEKEND` | `22-10` | 토·일 무음 시간대 (아침 10시까지 무음) |
| `REPORT_MODE` | `all` | 리포트 API 전송 범위: `all`(기본, 성공·실패 전체), `error`(실패 대상만) |
| `RECOVERY_WATCH_SECONDS` | `450` | 장애 시 복구 추적 최대 시간(초, 실행 시작 기준). 끄려면 `0` 또는 `off` → [적응형 복구 추적](configuration.md#적응형-복구-추적-recovery_watch_) |
| `RECOVERY_WATCH_INTERVAL` | `60` | 장애 시 복구 추적 체크 간격(초, 최소 `5`) |

## 4. Actions 권한·보안 설정 확인

**Settings → Actions → General**에서:

- **Actions permissions**: Allow all actions (또는 `actions/*`만 허용)
- **Fork pull request workflows from outside collaborators**: `Require approval for all external contributors` 선택 권장
  (모르는 사람이 PR로 워크플로를 바꿔 실행하는 걸 막습니다. 자세한 이유는 [운영 및 보안 가이드](operations.md#공개-저장소-보안-체크리스트))

## 5. 첫 실행

1. **Actions** 탭 → 왼쪽 **Health Check** → **Run workflow**
2. `send_test_message` 체크 → **Run workflow** → 텔레그램에 "테스트 메시지입니다"가 오면 토큰·채팅 ID 설정 완료
3. `send_test_message`는 해제하고 `send_summary`를 체크해 한 번 더 실행 → 텔레그램에 `✅ 서비스 체크 정상 (N/N)` 요약이 오고, 실행 결과의 **Summary**에서 대상별 ✅/❌를 확인할 수 있습니다.

아무것도 체크하지 않고 실행하면 평소 10분 주기 실행과 똑같이 동작합니다. 이상이 없고 09시·17시대가 아니면 텔레그램은 오지 않습니다. 이미 장애인 대상이 있으면 💀 장애 알림이 옵니다.

### 처음 실행이 실패하면

| 로그 | 원인 |
|---|---|
| `TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required` | 시크릿이 비어 있음. Secrets 탭에 정확한 이름으로 넣었는지 확인 (2단계) |
| `config error: TARGETS_JSON is empty` | `TARGETS_JSON` 시크릿이 없거나 이름 오타 |
| `config error: ... not valid JSON` | `jq . targets.json`으로 문법 확인 후 다시 등록 |
| 특정 대상만 계속 `DOWN` | 서버가 해외 IP를 막는 경우가 많습니다. [문제 해결](operations.md#문제-해결) 참고 |

## 6. cron-job.org에 10분 주기 실행 등록

GitHub 스케줄은 자주 늦어지거나 건너뛰기 때문에, 워크플로는 외부 cron이 실행하도록 되어 있습니다(워크플로에 GitHub `schedule`은 없음). [cron-job.org 가이드](cron-job-org.md)를 따라 등록하세요.

- 이 저장소에만 **Actions: Read and write** 권한을 준 Fine-grained 토큰 발급
- cron-job.org에서 10분마다(`*/10 * * * *`), `POST .../actions/workflows/healthcheck.yml/dispatches`, body `{"ref":"main"}`

등록 후엔 10분마다 체크해서 이상이 있을 때만 알림이 오고, 매일 09시·17시경에 "이상 없음" 요약이 옵니다.
