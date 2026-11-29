# cron-job.org로 10분마다 실행하기

GitHub Actions의 `schedule`은 실행이 수십 분씩 밀리거나 아예 건너뛰는 일이 잦습니다. 그래서 이 저장소는 GitHub 스케줄 대신 **[cron-job.org](https://cron-job.org)가 10분마다 GitHub API를 호출해 워크플로를 실행**(`workflow_dispatch`)하는 방식을 씁니다. 워크플로 파일에는 GitHub `schedule`(cron)이 없습니다.

```
cron-job.org (10분마다: 00, 10, 20, 30, 40, 50분)
   └─ POST https://api.github.com/repos/OWNER/REPO/actions/workflows/healthcheck.yml/dispatches
        └─ GitHub Actions: Health Check 실행
             ├─ 이상 있음 → 텔레그램 장애/복구 알림
             └─ 09시·17시 회차 → "이상 없음" 요약 (하루 슬롯당 한 번)
```

아래 예시의 `OWNER/REPO`는 본인 저장소(예: `내아이디/uptime-notifier`)로 바꿔 넣으세요.

## 알림 규칙

어떤 방식으로 실행되든(cron-job.org, Actions 화면의 Run workflow) 규칙은 같습니다. 10분마다 돌아도 이상이 없으면 평소엔 아무것도 오지 않습니다.

| 상황 | 텔레그램 |
|---|---|
| 상태 변화 없음, 모두 정상 | **안 보냄** |
| 정상 → 장애, 장애 → 복구 | 💀 / ✅ 알림 |
| 장애가 계속됨 | `reminder_minutes`마다 재알림 (설정한 경우) |
| 09시·17시 이후 첫 실행 (2시간 안) | 전체 상태 요약 1회. 같은 날 같은 시각엔 다시 안 보냄 |
| `send_summary: true`로 실행 | 지금 바로 요약 전송 (그 시각 슬롯도 보낸 것으로 처리) |
| `send_test_message: true`로 실행 | 테스트 메시지만 보내고 헬스체크는 안 함 |

요약 시각은 `SUMMARY_HOURS` 변수로 바꿉니다. → [정상 상태 요약](configuration.md#정상-상태-요약)

## 1. GitHub 토큰 만들기 (Fine-grained PAT)

cron-job.org가 GitHub API를 부를 때 쓸 토큰입니다. **이 저장소 하나, Actions 권한 하나만** 주는 것이 핵심입니다.

1. GitHub 오른쪽 위 프로필 → **Settings** → 맨 아래 **Developer settings**
2. **Personal access tokens → Fine-grained tokens → Generate new token**
3. 입력:
   - **Token name**: `cron-job.org healthcheck` 처럼 용도가 보이게
   - **Expiration**: 1년 이내로 지정하고 만료일을 달력에 적어 두세요 (만료되면 실행이 조용히 멈춥니다)
   - **Repository access**: **Only select repositories** → 이 저장소만 선택
   - **Permissions → Repository permissions → Actions**: **Read and write**
     (Metadata: Read-only는 자동으로 붙습니다. 다른 권한은 주지 마세요)
4. **Generate token** → 표시된 `github_pat_...` 값을 복사 (다시 볼 수 없습니다)

이 토큰으로 할 수 있는 건 이 저장소의 워크플로 실행·취소, 실행 기록 삭제 정도입니다. 코드나 Secrets 값은 읽을 수 없습니다. 그래도 비밀번호처럼 다루고, 유출이 의심되면 같은 화면에서 바로 **Revoke** 하세요.

## 2. 토큰이 동작하는지 먼저 확인 (선택)

내 PC 터미널에서:

```bash
curl -i -X POST \
  -H "Accept: application/vnd.github+json" \
  -H "Authorization: Bearer github_pat_xxxxxxxx" \
  -H "X-GitHub-Api-Version: 2022-11-28" \
  -H "Content-Type: application/json" \
  https://api.github.com/repos/OWNER/REPO/actions/workflows/healthcheck.yml/dispatches \
  -d '{"ref":"main"}'
```

`HTTP/2 204`(또는 `200`)이 나오면 성공이고, **Actions** 탭에 새 실행이 생깁니다. 모두 정상이고 09·17시대가 아니면 텔레그램은 오지 않는 게 정상입니다.

| 응답 | 원인 |
|---|---|
| `401` | 토큰 값이 틀렸거나 만료됨 |
| `403` | 토큰에 Actions 쓰기 권한이 없거나, 다른 저장소만 선택됨 |
| `404` | `OWNER/REPO` 또는 파일 이름(`healthcheck.yml`) 오타. 권한 부족일 때도 404가 날 수 있음 |
| `422` | `ref` 브랜치가 없거나, 워크플로가 비활성화됨(Actions 탭에서 Enable) |

## 3. cron-job.org에 작업 등록

1. [cron-job.org](https://cron-job.org)에 가입·로그인 → 계정 설정에서 **2단계 인증(2FA)을 켜 두세요** (토큰이 여기에 저장됩니다)
2. **Dashboard → Cronjobs → Create cronjob**
3. **Common** 탭
   - **Title**: `uptime-notifier every 10 min`
   - **URL**: `https://api.github.com/repos/OWNER/REPO/actions/workflows/healthcheck.yml/dispatches`
   - **Execution schedule**: **Every 10 minutes**
     (사용자 지정이면 crontab `*/10 * * * *`)
   - **Notifications**: "execution fails"와 "disabled because of too many failures"를 켜 두면 토큰 만료 등으로 호출이 실패할 때 메일로 알 수 있습니다
4. **Advanced** 탭
   - **Time zone**: `Asia/Seoul`
   - **Request method**: `POST`
   - **Headers** (Key / Value)

     | Key | Value |
     |---|---|
     | `Accept` | `application/vnd.github+json` |
     | `Authorization` | `Bearer github_pat_xxxxxxxx` |
     | `X-GitHub-Api-Version` | `2022-11-28` |
     | `Content-Type` | `application/json` |

   - **Request body**:

     ```json
     {"ref":"main"}
     ```

5. **Create** → 목록에서 **Test run**(또는 다음 실행 대기) → 응답이 `204`/`200`인지, Actions 탭에 실행이 생겼는지 확인

### 요약·테스트를 cron-job.org에서 보내고 싶다면

body에 `inputs`를 넣으면 됩니다. 보통은 필요 없습니다 (09·17시 요약은 10분 주기 작업이 알아서 보냅니다).

```json
{"ref":"main","inputs":{"send_summary":"true"}}
```

```json
{"ref":"main","inputs":{"send_test_message":"true"}}
```

### 시간대 메모

- cron-job.org의 시간대(`Asia/Seoul`)는 **언제 호출할지**만 정합니다.
- "이상 없음" 요약 시각은 GitHub 변수 `ALERT_TIMEZONE`(기본 `Asia/Seoul`)과 `SUMMARY_HOURS`(기본 `9,17`)로 정해집니다.
- 10분마다 부르면 09:00, 17:00 회차에 요약이 갑니다. 09:10, 09:20 … 회차는 이미 보낸 것으로 보고 건너뜁니다. 09:00 회차가 실패해도 2시간 안의 다음 회차가 대신 보냅니다.

### 10분 주기에서 대상 설정 팁

- `alert_after`: 연속 실패 횟수라서 `2`면 약 10~20분 연속 장애 후 알림. 배포 중 잠깐 내려가는 걸 거르려면 `2`를 권장합니다.
- `reminder_minutes`: 10의 배수로 (예: `60`이면 장애가 계속될 때 1시간마다 재알림).
- 한 번 실행이 10분을 넘지 않도록 `timeout`·`retries`를 적당히 두세요. 앞 실행이 안 끝났으면 다음 실행은 기다렸다가 돌고, 그동안 쌓인 대기 실행은 최신 하나만 남습니다.

## 4. 요금

**cron-job.org는 무료**이고, 비용이 생길 수 있는 건 GitHub Actions 실행 시간뿐입니다. 저장소가 공개인지 비공개인지에 따라 완전히 다릅니다.

| 저장소 | GitHub 호스팅 표준 러너(`ubuntu-latest`) |
|---|---|
| **공개(public)** (현재) | **무료, 사용량 제한 없음.** cron-job.org가 1분마다 호출해도 무료입니다 |
| 비공개(private) | 플랜에 포함된 월 무료 사용량까지 무료, 넘으면 과금 또는 실행 차단 |

비공개 저장소의 월 무료 사용량 (Linux 2코어 러너 기준 환산):

| 플랜 | 월 포함 사용량 | Linux 러너로 환산 |
|---|---|---|
| GitHub Free | $12 | 약 **2,000분** |
| GitHub Pro / Team | $18 | 약 **3,000분** |

비공개일 때 알아둘 점:

- **작업(job)마다 1분 단위로 올림**합니다. 한 번 실행이 20초여도 1분으로 계산됩니다.
- 초과분은 Linux 2코어 기준 **분당 $0.006**입니다.
- 결제 수단이 등록되어 있지 않으면 무료 사용량을 다 쓴 순간부터 **실행이 막힙니다.** 모니터링이 월 중간에 조용히 멈출 수 있다는 뜻입니다.

주기별 월 사용량 (30일, 실행당 1분):

| 호출 주기 | 월 실행 횟수 | 월 사용량 | 공개 저장소 | 비공개 Free (2,000분) |
|---|---|---|---|---|
| 1분 | 43,200회 | 43,200분 | 무료 | 초과 (약 $247) |
| 5분 | 8,640회 | 8,640분 | 무료 | 초과 (약 $40) |
| **10분 (현재)** | **4,320회** | **4,320분** | **무료** | **초과 (2,320분, 약 $14)** |
| 30분 | 1,440회 | 1,440분 | 무료 | 범위 안 |
| 1시간 | 720회 | 720분 | 무료 | 범위 안 |

그러니 **공개 저장소로 쓰는 동안은 10분이든 1분이든 비용 걱정이 없습니다.** 비공개로 바꾼다면 Free 플랜은 30분 주기 이상(Pro는 약 15분 이상)으로 늘리거나, 초과 요금을 감안하세요.

GitHub API 호출 한도도 문제없습니다. 토큰 하나당 시간당 5,000회까지인데, 10분 주기는 시간당 6회, 1분 주기도 60회입니다.

요금과 무료 사용량은 바뀔 수 있으니 [GitHub Actions 요금 문서](https://docs.github.com/en/billing/concepts/product-billing/github-actions)와 [러너 요금표](https://docs.github.com/en/billing/reference/actions-runner-pricing)에서 최신 내용을 확인하세요. (2026년 11월 기준으로 확인한 수치입니다)

## 5. 모니터가 멈췄는지 알기

cron-job.org나 토큰이 멈추면 **아무 알림도 오지 않아서** 모든 게 정상인 것처럼 보입니다. 두 가지로 대비하세요.

- 매일 09시·17시 요약이 안 오면 모니터 쪽 문제입니다. 요약은 "아직 살아 있다"는 신호이기도 합니다.
- 확실하게 하려면 [하트비트](operations.md#모니터-자체를-감시하기-하트비트)(`HEARTBEAT_URL`)를 설정해, 실행이 끊기면 외부 서비스가 알려주게 하세요.
