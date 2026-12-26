# 설정 레퍼런스 (`TARGETS_JSON`)

## 형식

두 가지 형식 중 하나를 씁니다.

**1) 대상 리스트만**

```json
[
  { "name": "web", "url": "https://example.com" },
  { "name": "api", "url": "https://api.example.com/health" }
]
```

**2) 공통 기본값 + 대상 리스트** (대상이 많을 때 권장)

```json
{
  "defaults": { "timeout": 15, "retries": 1, "alert_after": 1 },
  "targets": [
    { "name": "web", "url": "https://example.com" },
    { "name": "api", "url": "https://api.example.com/health", "timeout": 5 }
  ]
}
```

값 우선순위는 **대상별 값 > `defaults` > 내장 기본값**입니다. `headers`는 덮어쓰지 않고 합쳐집니다(같은 키는 대상 쪽이 우선).
`json` / `form` / `body`는 `defaults`에 둘 수 없고 대상마다 지정합니다.

## 필드

### 요청

| 필드 | 기본값 | 설명 |
|---|---|---|
| `name` | `target-N` | 알림·로그에 표시될 이름. **중복 불가**. 공개 로그에 찍히므로 중립적인 이름 권장 |
| `url` | (필수) | `http://` 또는 `https://`로 시작 |
| `method` | `GET` | `HEAD`, `GET`, `POST` (그 외 `PUT`, `PATCH`, `DELETE`, `OPTIONS`) |
| `params` | | 쿼리 파라미터 객체. URL에 이미 있는 쿼리 뒤에 붙음. 값에 배열을 주면 `?a=1&a=2` |
| `headers` | | 요청 헤더 객체. 인증 토큰 등 |
| `json` | | JSON 바디. `Content-Type: application/json` 자동 설정 |
| `form` | | 폼 바디 객체. `application/x-www-form-urlencoded` 자동 설정 |
| `body` | | 원문 문자열 바디. 필요하면 `headers`에 `Content-Type` 지정 |
| `timeout` | `15` | 요청당 타임아웃(초) |
| `follow_redirects` | `true` | `false`면 3xx 응답을 그대로 결과로 봄 |
| `verify_ssl` | `true` | `false`면 인증서 검증 생략 (자체 서명 인증서용. 권장하지 않음) |
| `enabled` | `true` | `false`면 건너뜀 (지우지 않고 잠시 끄기) |

`json` / `form` / `body`는 하나만 쓸 수 있고, `HEAD`·`GET`에는 쓸 수 없습니다(파라미터는 `params`로).
User-Agent는 기본 `uptime-notifier/1.0 (+GitHub Actions)`이며 `headers`의 `User-Agent`로 바꿀 수 있습니다.

### 성공 조건

아래 조건을 **모두** 만족해야 정상으로 판단합니다.

| 필드 | 기본값 | 설명 |
|---|---|---|
| `expected_status` | `["200-399", 401, 403]` | 정상으로 볼 상태 코드. `200`, `"2xx"`, `"200-299"` 또는 이들의 배열 |
| `expected_body_contains` | | 응답 본문에 이 문자열이 있어야 정상 (`HEAD` 불가, 앞 2MB만 검사) |
| `max_response_ms` | | 응답이 이보다 느리면 장애로 판단 |
| `treat_429_as` | `"up"` | 재시도 후에도 `429 Too Many Requests`면 어떻게 볼지. `"up"`은 정상(서버는 살아 있고 요청만 제한함), `"down"`은 장애 |

> 💡 `expected_status` 기본값에 `3xx`가 포함된 건 `follow_redirects: false`일 때를 위한 것이고, `401`·`403`이 포함된 건 인증·권한 체크 응답도 서비스가 정상 동작 중이라고 보기 때문입니다. 리다이렉트를 따라가면 최종 응답 코드로 판단하며, 인증 실패를 장애로 잡고 싶은 대상은 `"expected_status": [200]`처럼 명시하세요.

#### 429 (요청 너무 많음) 처리

일부 사이트는 봇이나 해외 IP(GitHub 러너)의 요청에 `429`를 돌려줍니다. 서버가 죽은 게 아니라 요청을 제한하는 것이라 기본값으로는 장애로 보지 않습니다.

1. `429`를 받으면 서버가 준 `Retry-After` 시간만큼 기다렸다가 재시도합니다(`retry_delay`보다 길 때만, 최대 30초).
2. 재시도 중 정상 응답이 오면 그대로 정상입니다.
3. 끝까지 `429`면 `treat_429_as`를 따릅니다. 기본 `"up"`이면 정상으로 처리하고, 로그·Summary에 "rate limited"로 표시합니다. 이 상태로는 장애 알림이 가지 않습니다.

`429`도 장애로 알림받고 싶은 대상만 `"treat_429_as": "down"`을 지정하세요. `expected_status`에 `429`를 넣으면 제한 여부와 관계없이 그냥 정상 응답으로 봅니다.

`429`가 자주 나오면 User-Agent를 브라우저처럼 바꾸면 나아지기도 합니다.

```json
{ "name": "www", "url": "https://www.example.com", "headers": { "User-Agent": "Mozilla/5.0 (compatible; uptime-check)" } }
```

### 재시도와 알림

| 필드 | 기본값 | 설명 |
|---|---|---|
| `retries` | `1` | 한 번 실행 안에서 실패 시 재시도 횟수 (총 시도 = `retries + 1`). 새 장애는 `confirm_delay` 재확인이 한 번 더 붙어 기본값이면 재시도 2회(총 3회 시도) 후 알림 |
| `retry_delay` | `3` | 재시도 간격(초) |
| `confirm_delay` | `30` | 새 장애 알림을 보내기 직전에 이만큼(초) 기다렸다가 **한 번 더** 체크. 그때 성공하면 알림을 보내지 않음. `0`이면 재확인 없이 바로 알림 |
| `alert_after` | `1` | **연속 몇 번의 실행**에서 실패해야 장애 알림을 보낼지. 10분 주기라서 `2`면 약 10~20분 연속 장애 후 알림. 배포 중 잠깐 내려가는 걸 거르려면 `2` 권장 |
| `reminder_minutes` | `0` | 장애가 계속되면 몇 분마다 재알림할지. `0`은 재알림 없음. 실행할 때만 판단하므로 10분 주기에선 `10`의 배수로 (예: `60`이면 1시간마다). 실행 시각 차이를 감안해 최대 5분 일찍 와도 보냄 |
| `show_url` | `true` | 텔레그램 알림에 전체 URL(파라미터 포함)을 표시. `false`면 URL 대신 `name`을 표시. 어느 쪽이든 Actions 로그에는 URL이 안 찍힘 |

`retries`, `confirm_delay`, `alert_after`의 차이:
- `retries`는 **같은 실행 안에서** 몇 초 간격으로 다시 시도합니다. 순간적인 네트워크 끊김을 걸러냅니다.
- `confirm_delay`는 `retries`까지 모두 실패해서 **새 장애 알림을 보내려는 순간에만** 조금 더 길게 기다렸다가 한 번 더 확인합니다. 서비스 재시작처럼 수십 초 걸리는 일시 장애를 거릅니다. 이미 장애로 알린 대상(재알림)이나 아직 `alert_after`에 못 미친 대상은 재확인하지 않으므로 평소 실행 시간은 늘지 않습니다.
- `alert_after`는 **여러 번의 실행(10분 간격)** 에 걸쳐 연속 실패해야 알립니다. 배포 중 잠깐 내려가는 경우 등을 걸러냅니다.

## 알림 동작

| 이전 상태 | 이번 결과 | 알림 |
|---|---|---|
| 정상 | 실패 (연속 `alert_after`회 도달) | 🚨 서비스 장애 감지 |
| 장애 | 실패 | 없음 (`reminder_minutes` 경과 시 ⚠️ 서비스 장애 지속) |
| 장애 | 성공 | ✅ 서비스 정상 복구 |
| 정상 | 성공 | 없음 |

같은 실행에서 상태가 바뀐 대상들은 메시지 하나로 묶어서 보냅니다. → [알림 메시지 형식](#알림-메시지-형식)
텔레그램 전송이 실패하면 상태를 저장하지 않고 워크플로를 실패 처리하므로, 다음 실행에서 같은 알림을 다시 시도합니다. (워크플로 실패 시 GitHub이 메일로도 알려줍니다.)

대상의 `name`, `method`, `url` 중 하나를 바꾸면 새 대상으로 취급되어 상태가 초기화됩니다. 설정에서 지운 대상의 상태는 자동으로 정리됩니다.

### 적응형 복구 추적 (`RECOVERY_WATCH_*`)

평소(모든 대상 정상)에는 기존 10분 주기 그대로 실행하고, **`down` 상태인 대상이 하나라도 있을 때만** 워크플로를 바로 끝내지 않고 장애 대상만 짧은 간격으로 재확인합니다.

- 초기 체크에서 장애 알림(💀)과 초기 리포트를 먼저 발송하고 상태를 저장한 뒤 추적 루프에 들어갑니다.
- 추적 중 복구되면 **즉시 ✅ 복구 알림을 보내고** 상태를 갱신합니다. `REPORT_MODE=all`이면 복구된 대상의 성공 기록도 리포트 API로 즉시 전송합니다(중간 실패 회차는 리포트를 중복 전송하지 않고 `consecutive_failures`도 늘리지 않습니다).
- 모든 장애 대상이 복구되면 즉시 종료하고, 예산 시간(`RECOVERY_WATCH_SECONDS`) 안에 복구되지 않으면 다음 10분 정각 실행이 이어서 추적합니다.
- `alert_after` 횟수에 아직 도달하지 않아 `down` 알림을 보내지 않은 대상은 추적하지 않습니다.

**Settings → Secrets and variables → Actions → Variables 탭**에서 조정할 수 있습니다.

| 이름 | 워크플로 기본값 | 설명 |
|---|---|---|
| `RECOVERY_WATCH_SECONDS` | `450` | 실행 시작 기준 복구 추적 최대 시간(초, 7분 30초). 다음 10분 실행과 겹치지 않게 여유를 둡니다. `0` 또는 `off`로 끄기 |
| `RECOVERY_WATCH_INTERVAL` | `60` | 복구 추적 체크 간격(초, 최소 `5`) |

로컬 실행(`python3 scripts/healthcheck.py`)에서는 기본값이 `0`(꺼짐)이라 바로 종료되며, 로컬에서 복구 추적을 테스트할 때만 환경 변수를 지정합니다.

## 알림 메시지 형식

한 번의 실행에서 **상태가 바뀐 대상만 모아 텔레그램 메시지 하나로** 보냅니다. 상태가 그대로인 대상(계속 정상, 계속 장애)은 포함되지 않습니다.
시각은 `ALERT_TIMEZONE`(기본 `Asia/Seoul`, 즉 KST) 기준 `YYYY-MM-DD HH:MM:SS`입니다.

같은 서버 IP·`/24` 대역·루트 도메인에 속한 대상은 **별도 설정 없이 자동으로 그룹화**되며, 같은 그룹에서 장애 구간과 원인이 같으면 구간 흐름과 원인을 1번만 표시하고 대상 목록을 트리로 묶습니다(스마트 통합 카드).

**단독 장애 / 서로 다른 원인이 섞인 장애**

```
🚨 서비스 장애 감지 (2건)
🕒 2026-11-28 10:30:25

━━━━━━━━━━━━━━━━━━
🔴 api.example.com/health
• 상태: HTTP 503 · 시도 3회 (재확인 포함)
• 구간: DNS 12ms ✅ → TCP 41ms ✅ → TLS 78ms ✅ → TTFB 95ms ✅ → HTTP ❌ (503)
• 원인: ⚙️ 서비스 일시 중단

━━━━━━━━━━━━━━━━━━
🔴 www.example.com
• 상태: 응답 없음 · 시도 3회 (재확인 포함)
• 구간: DNS 14ms ✅ → TCP 45ms ✅ → TLS 81ms ✅ → TTFB ❌ (15s 타임아웃)
• 원인: 🐢 응답 지연 (서버는 켜져 있음) · 응답 대기 타임아웃
```

**동일 서버·대역 통합 장애** (동일 서버 IP 또는 `/24` 대역의 대상이 같은 원인으로 함께 실패할 때)

```
🚨 서비스 장애 감지 (3건)
🕒 2026-11-28 10:30:25

━━━━━━━━━━━━━━━━━━
🖥️ 203.0.113.10 · 3/3 전체 장애 (동일 서버)
• 구간: DNS ✅ → TCP ❌ (연결 타임아웃)
• 원인: 🔌 서버 꺼짐 또는 네트워크 단절 추정 · 연결 타임아웃
• 대상:
  ├ api.example.com/health  (-)
  ├ www.example.com  (-)
  └ admin.example.com  (-)
```

같은 서버/대역에 정상인 다른 대상이 있으면 `🌐 203.0.113.0/24 · 1/3 일부 장애 (2건 정상)`처럼 정상 건수도 함께 표시됩니다.

**복구만 있을 때** (같은 서버·대역 대상 2건 이상이 함께 복구되면 트리로 묶임)

```
✅ 서비스 정상 복구 (1건)
🕒 2026-11-28 12:07:10

━━━━━━━━━━━━━━━━━━
✅ 200 0.2s api.example.com/health
```

**장애 지속 재알림만 있을 때** (`reminder_minutes`를 설정한 경우)

```
⚠️ 서비스 장애 지속 (1건)
🕒 2026-11-28 13:07:10

━━━━━━━━━━━━━━━━━━
🔴 api.example.com/health
• 상태: HTTP 503 · 지속 3시간
• 구간: DNS 12ms ✅ → TCP 41ms ✅ → TLS 78ms ✅ → TTFB 95ms ✅ → HTTP ❌ (503)
• 원인: ⚙️ 서비스 일시 중단
```

**여러 종류가 섞였을 때**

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
✅ 200 0.2s api.example.com/health
```

섞인 경우 순서는 장애 감지 → 장애 지속 → 정상 복구입니다.

- **구간 흐름(`• 구간:`)**: `DNS → TCP → (TLS) → TTFB → HTTP/전송/본문` 순으로 통과한 구간(ms)은 `✅`, 실패한 구간은 `❌`로 표시합니다.
- **원인 줄(`• 원인:`)**: `추정 원인 · 실제로 본 현상`입니다. → [장애 원인 분석](#장애-원인-분석)
- 판단 근거(TCP 직접 연결 결과, 시도별 실패 종류, 재확인 결과, 상세 구간 시간)와 원본 오류 문구는 알림에 넣지 않고 [결과 리포트 API](#결과-리포트-api)의 `cause_evidence`, `fail_stage`, `timings`, `error`에 남습니다.
- 복구 알림은 `✅ 200 0.2s 주소`처럼 응답 코드·소요 시간과 주소를 표시합니다.
- 주소는 `https://`를 뺀 형태로 보이고, 누르면 `params`를 붙인 실제 요청 주소가 열립니다. 비공개 텔레그램 채팅에만 가고 Actions 로그·Summary에는 찍히지 않습니다. `show_url: false`인 대상은 `name`만 표시되며, 호스트·IP 노출을 막기 위해 자동 그룹화에서도 제외됩니다.
- 장애만 있을 때의 시각은 가장 먼저 실패가 감지된 시각입니다(`alert_after`가 2 이상이면 첫 실패 시각).
- 텔레그램 메시지 길이 제한(4096자)을 넘으면 카드·트리 단위로 여러 메시지로 나눠 보냅니다. 이어지는 메시지는 제목 끝에 `(계속)`이 붙고, 섞인 경우엔 해당 구역 제목도 다시 표시됩니다.

## 장애 원인 분석 및 자동 그룹화

요청 단계별로 `DNS → TCP → TLS → TTFB → HTTP/전송/본문` 소요 시간과 실패 지점(`fail_stage`)을 측정하고, 재확인까지 실패하면 **어느 구간에서 왜 실패했는지** 추정 결과를 표시합니다.

- **자동 그룹화 기준** (우선순위):
  1. **동일 서버 IP (`🖥️`)**: DNS로 해석된 IP가 같은 대상끼리 묶음
  2. **동일 `/24` 대역 (`🌐`)**: 같은 `/24`(IPv6는 `/64`) 대역에 여러 IP가 있고 2개 이상 IP가 함께 실패하거나 해당 IP의 단독 대상일 때 대역 단위로 묶음
  3. **동일 루트 도메인 (`🌐`)**: DNS 조회 실패 등으로 IP를 얻지 못한 경우 루트 도메인(`.go.kr`, `.re.kr`, `.co.kr` 등 다단 접미사 포함) 기준으로 묶음
  4. `show_url: false`인 대상은 호스트/IP 비공개 유지를 위해 단독 카드로 표시
- **전체/일부 장애 자동 판정**: 같은 실행에서 체크한 전체 대상을 기준으로 해당 서버·대역 내 `장애 건수 / 전체 건수`를 계산합니다. 모두 실패하면 `전체 장애`, 정상 대상이 남아 있으면 `일부 장애 (N건 정상)`으로 표시해 서버·대역 전체 장애인지 개별 앱 장애인지 한눈에 구분할 수 있습니다.

```
🚨 서비스 장애 감지 (2건)
🕒 2026-11-28 10:30:25

━━━━━━━━━━━━━━━━━━
🔴 home.example.com/health
• 상태: 응답 없음 · 시도 3회 (재확인 포함)
• 구간: DNS 14ms ✅ → TCP ❌ (15s 타임아웃)
• 원인: 🔌 서버 꺼짐 또는 네트워크 단절 추정 · 연결 타임아웃

━━━━━━━━━━━━━━━━━━
🔴 api.example.com/orders
• 상태: HTTP 502 · 시도 3회 (재확인 포함)
• 구간: DNS 12ms ✅ → TCP 38ms ✅ → TLS 72ms ✅ → TTFB 95ms ✅ → HTTP ❌ (502)
• 원인: ⚙️ 애플리케이션 다운 추정
```

판단 근거(TCP 직접 연결 결과, 시도별 실패 종류, 재확인 결과, 단계별 시간 등)는 알림에 넣지 않고 결과 리포트 API의 `cause_evidence`, `fail_stage`, `timings`에 남습니다.

HTTP 응답이 아예 없을 때는 실패 종류에 더해, 해당 호스트의 포트(https는 443, http는 80, URL에 포트가 있으면 그 포트)로 **TCP 연결만 따로 시도**(최대 5초)해서 판단합니다.

| 원인 표시 | 판단 근거 | 의미 |
|---|---|---|
| 🔌 서버 꺼짐 또는 네트워크 단절 추정 | 연결 타임아웃 / 호스트 도달 불가, TCP 연결도 응답 없음 | 서버 전원·OS가 내려갔거나 재부팅 중, 공유기·회선 장애, 방화벽이 패킷을 버림 |
| ⚙️ 서버는 켜져 있음, 서비스 꺼짐 | 연결 거부(connection refused) | OS는 응답하지만 그 포트에서 듣는 프로그램이 없음 (웹서버·앱 중지, 재부팅 후 아직 기동 전) |
| 🐢 응답 지연 (서버는 켜져 있음) | TCP 연결은 성공, HTTP 응답 대기 중 타임아웃 | 앱 멈춤·과부하·DB 지연 등 |
| 🐢 연결 지연 (서버는 켜져 있음) | HTTP 연결 단계 타임아웃이지만 TCP 직접 연결은 성공 | 간헐적 네트워크 지연, 동시 접속 과다 |
| 🔒 TLS 핸드셰이크 지연/실패 / TLS/인증서 오류 | TCP 연결 성공 후 TLS 협상 타임아웃 또는 인증서/SSL 오류 | 인증서 만료·갱신 실패, TLS 협상 차단/지연 |
| ⚙️ 연결 끊김 / 응답 본문 전송 중단 | 연결 후 서버가 끊음(reset) 또는 헤더 수신 후 본문 전송 실패 | 서비스 재시작 중, 프록시/네트워크 중단 |
| 🌐 DNS 문제 | 도메인 이름 조회 실패 | DNS·DDNS 설정, 도메인 만료 |
| ⚙️ 애플리케이션 다운 추정 / 🐢 애플리케이션 응답 지연 | HTTP 502 / 504 | 리버스 프록시(nginx 등)는 살아 있고 뒤쪽 앱이 꺼졌거나 느림 |
| ⚙️ 서비스 일시 중단 | HTTP 503 | 기동 중·과부하·점검 |
| 🔌 원본 서버 꺼짐 추정 등 | HTTP 520~526 | Cloudflare를 거칠 때 원본 서버 상태 |
| ⚙️ 서버 내부 오류 / 예상과 다른 응답 | 그 밖의 HTTP 상태 코드 | 서버는 켜져 있고 응답함 |

여러 번 시도한 결과가 바뀐 경우 그 흐름도 근거(`cause_evidence`)에 남깁니다.
- `응답 없음 → 연결 거부로 바뀜`: 서버가 재부팅을 마치고 OS는 올라왔지만 서비스가 아직 안 뜬 상태일 수 있습니다.
- `연결 거부 → 응답 없음으로 바뀜`: 서버가 종료·재부팅되는 중일 수 있습니다.

참고: 판단은 GitHub Actions 러너(외부 인터넷)에서 본 결과입니다. "서버 꺼짐 또는 네트워크 단절"은 서버 자체가 꺼진 경우와 집 인터넷·공유기 장애를 밖에서 구분할 수 없어서 함께 표시합니다. 원인 분석 결과와 실패 구간은 정상 상태 요약 메시지(`⚠️ ...` 목록)에도 표시되고, 결과 리포트 API에는 `failure_kind`, `fail_stage`, `timings`, `cause`, `cause_evidence` 필드로 들어갑니다.

## 정상 상태 요약

장애가 없으면 평소엔 알림이 오지 않으니, 모니터가 잘 돌고 있는지 확인할 수 있도록 **전체 대상의 현재 상태**를 정해진 때에 보냅니다.

- **매일 정해진 시각**: 기본 09시와 17시(`ALERT_TIMEZONE` 기준, 기본 KST). 시각마다 하루 한 번만 보냅니다.
- **`send_summary`를 체크해 실행**했을 때 (Actions → Health Check → Run workflow, 또는 API body의 `inputs`)

cron-job.org가 부른 실행이든 Actions 화면에서 누른 실행이든 똑같이 취급합니다. 그래서 10분마다 실행해도 정해진 시각이 아니면 이상이 없을 땐 아무것도 오지 않습니다.

```
✅ 서비스 체크 정상 (3/3)
• 확인 시각: 2026-11-28 09:07:12

✅ 301 0.1s www.example.com
✅ 200 0.2s api.example.com/health
✅ 200 1.1s api.example.com/orders
```

응답 시간도 함께 표시됩니다. 비정상인 대상이 섞여 있으면 제목이 바뀌고, **비정상 항목을 굵게 맨 위에** 모은 뒤 빈 줄 아래에 정상 항목을 둡니다.

```
⚠️ 서비스 체크 상태: 비정상 1건 (2/3 정상)
• 확인 시각: 2026-11-28 09:07:12

💀   -    - home.example.com/health
   🔌 서버 꺼짐 또는 네트워크 단절 추정 · 연결 타임아웃

✅ 301 0.1s www.example.com
✅ 200 0.2s api.example.com/health
```

같은 실행에서 상태가 바뀐 대상이 있으면 장애·복구 알림은 따로 먼저 갑니다.

### 시각 바꾸기

저장소 **Settings → Secrets and variables → Actions → Variables 탭**에 `SUMMARY_HOURS`를 추가합니다.

| 값 | 의미 |
|---|---|
| (없음) | 기본값 `9,17` |
| `9` | 매일 09시만 |
| `8,12,18` | 08시, 12시, 18시 |
| `off` | 정해진 시각 요약 끄기 (`send_summary` 실행 요약은 그대로) |

cron-job.org가 10분마다 부르면 09시 요약은 09:00 실행(보통 1분 안)에 오고, 09:10 이후 회차는 건너뜁니다. 그 회차가 늦어지거나 실패해도 정한 시각부터 2시간 안에 처음 실행되는 회차에서 한 번만 보냅니다. `send_summary`로 미리 보냈다면 그 시각 슬롯은 이미 보낸 것으로 처리되어 중복되지 않습니다.

## 무음 시간대 (야간·주말 아침)

정해진 시간대에는 텔레그램 메시지를 **소리·진동 없이**(`disable_notification`) 보냅니다. 메시지는 그대로 오고 알림음만 울리지 않습니다. 장애·복구 알림, 정상 상태 요약, 테스트 메시지 모두 같은 규칙을 따릅니다.

기본값 (`ALERT_TIMEZONE` 기준, 기본 KST):

| 요일 | 무음 시간 |
|---|---|
| 평일(월~금) | 22:00 ~ 다음 날 08:00 |
| 토·일 | 22:00 ~ 다음 날 10:00 (아침은 10시까지 무음) |

판정은 **메시지를 보내는 시점의 요일** 규칙을 씁니다.

- 금요일 23시: 평일 규칙의 시작(22시)이 적용되어 무음, 토요일 10시 전까지 계속 무음
- 일요일 23시: 무음, 월요일은 평일 규칙이라 08시부터 소리 있음
- 토·일 09시 정상 상태 요약은 무음으로 갑니다 (17시 요약은 소리 있음)

### 시간대 바꾸기

**Settings → Secrets and variables → Actions → Variables 탭**에 아래 변수를 추가합니다. 형식은 `시작-끝`(0~23시, 끝 시각 미포함)입니다.

| 이름 | 기본값 | 적용 요일 | 예시 |
|---|---|---|---|
| `QUIET_HOURS` | `22-8` | 월~금 | `23-7`, `0-6`, `12-13`(같은 날 안의 구간도 가능) |
| `QUIET_HOURS_WEEKEND` | `22-10` | 토·일 | `21-11` |

`off`로 두면 그 요일엔 무음 없이 항상 소리가 납니다. 값이 잘못되면 실행 로그에 경고를 남기고 무음 없이 보냅니다(체크는 정상 진행).

> 💡 장애 알림까지 무음이면 밤중 장애를 아침에야 볼 수 있습니다. 밤에도 장애는 꼭 깨워야 한다면 `QUIET_HOURS`/`QUIET_HOURS_WEEKEND`를 `off`로 두세요.

## 결과 리포트 API

텔레그램 알림과 별개로, 체크 결과를 지정한 API로 보냅니다. 기본값(`REPORT_MODE=all`)은 **매 실행마다 성공·실패 대상 모두** 보냅니다. 성공 기록과 복구 시점까지 남아 대시보드에서 대상별 현재 상태·응답 시간·가용률을 볼 수 있습니다. 실패한 대상만 보내려면 `REPORT_MODE=error`로 설정합니다(이 경우 복구 후 성공 기록은 남지 않음).

### 설정

| 이름 | 종류 | 설명 |
|---|---|---|
| `REPORT_URL` | Secret | 기록을 받을 API 주소. 비어 있으면 리포트 기능이 꺼짐 |
| `REPORT_HEADERS` | Secret | 붙일 헤더 JSON 객체. 예: `{"Authorization":"Bearer xxx"}`, `{"X-Api-Key":"xxx"}` |
| `REPORT_MODE` | Variable | 무엇을 언제 보낼지. 기본 `all` (`all` / `error`) |

`REPORT_MODE` 값:

| 값 | 보내는 때·내용 |
|---|---|
| `all` (기본) | 매 실행마다 성공·실패 대상 모두 전송 |
| `error` | 실패한 대상이 있을 때만 전송하며, `results`에 **실패한 대상만** 담아 보냄 |

### 요청 형식

`POST REPORT_URL`, `Content-Type: application/json`, 타임아웃 15초, 실패 시 다시 시도합니다(4xx는 429 외 재시도 안 함). 모든 대상이 정상인 회차는 10·30·60·90초 간격으로 최대 5번(최악 약 4.5분) 시도해, 받는 쪽이 잠깐 내려가도(예: 저장소 재시작 2~3분) 그 회차 기록이 빠지지 않게 합니다. 이때 리포트는 텔레그램 알림·상태 저장을 마친 **뒤** 마지막에 보내므로 재시도가 알림을 늦추지 않습니다. 다운된 대상이 있는 회차와 복구 감시 중에는 받는 쪽도 함께 내려갔을 수 있어 감시 시간을 지키도록 2·4초 간격 3번만 시도합니다. 끝내 실패하면 경고만 남기고 알림·상태 저장에는 영향이 없습니다(`scripts/healthcheck.py`의 `REPORT_RETRY_DELAYS`).

```json
{
  "source": "uptime-notifier",
  "checked_at": "2026-11-28T03:07:12Z",
  "run_url": "https://github.com/<owner>/<repo>/actions/runs/123456789",
  "runner": { "os": "Linux", "arch": "X64", "name": "GitHub Actions 12", "environment": "github-hosted", "region": "eastus2" },
  "summary": { "total": 2, "up": 1, "down": 1 },
  "results": [
    {
      "name": "web",
      "method": "HEAD",
      "url": "https://www.example.com",
      "ok": true,
      "status_code": 200,
      "response_ms": 182,
      "attempts": 1,
      "error": null,
      "failure_kind": null,
      "fail_stage": null,
      "timings": { "dns_ms": 12, "tcp_ms": 41, "tls_ms": 78, "ttfb_ms": 51, "transfer_ms": null, "tls_proto": "TLSv1.3", "resolved_ips": ["203.0.113.10"] },
      "cause": null,
      "cause_evidence": null,
      "attempt_kinds": null,
      "confirmed": null,
      "probe": null,
      "rate_limited": false,
      "state": "up",
      "consecutive_failures": 0,
      "down_since": null,
      "event": null
    },
    {
      "name": "api",
      "method": "GET",
      "url": "https://api.example.com/health",
      "ok": false,
      "status_code": 503,
      "response_ms": 95,
      "attempts": 3,
      "error": "unexpected status 503",
      "failure_kind": "http",
      "fail_stage": "HTTP",
      "timings": { "dns_ms": 11, "tcp_ms": 22, "tls_ms": 31, "ttfb_ms": 30, "transfer_ms": null, "tls_proto": "TLSv1.3", "resolved_ips": ["203.0.113.20"] },
      "cause": "⚙️ 서비스 일시 중단",
      "cause_evidence": ["서버는 켜져 있으나 서비스가 기동 중이거나 과부하/점검 중(503)", "응답 시간 95ms", "시도 3회: HTTP 오류 응답 ×3", "30초 후 재확인에서도 실패"],
      "attempt_kinds": ["http", "http", "http"],
      "confirmed": true,
      "probe": null,
      "rate_limited": false,
      "state": "down",
      "consecutive_failures": 1,
      "down_since": "2026-11-28T03:07:12Z",
      "event": "down"
    }
  ]
}
```

| 필드 | 설명 |
|---|---|
| `checked_at`, `down_since` | UTC, ISO 8601 |
| `ok` | 이번 체크 성공 여부 |
| `status_code` | 응답 코드. 연결 실패·타임아웃이면 `null` |
| `error` | 실패 이유. 성공이면 `null` |
| `failure_kind` | 실패 종류 `dns` / `refused` / `unreachable` / `connect_timeout` / `read_timeout` / `reset` / `ssl` / `http` / `content` / `slow` / `rate_limited` / `other`. 성공이면 `null` |
| `fail_stage` | 실패 구간 `DNS` / `TCP` / `TLS` / `TTFB` / `TRANSFER` / `HTTP` / `BODY` / `SLOW`. 성공이면 `null` |
| `timings` | 요청 단계별 소요 시간(ms) 및 TLS·IP 정보: `dns_ms`, `tcp_ms`, `tls_ms`, `ttfb_ms`, `transfer_ms`, `tls_proto`, `resolved_ips` |
| `cause`, `cause_evidence` | [장애 원인 분석](#장애-원인-분석-및-자동-그룹화) 결과와 근거 목록. 성공이면 `null` |
| `runner` | 실행한 러너: `os`, `arch`, `name`, `environment`, `region`. `region`은 환경 변수 `RUNNER_REGION`(셀프 호스티드 러너용)이 있으면 그 값, 없으면 GitHub 호스티드 러너(Azure)의 메타데이터 서비스에서 2초 안에 읽고, 못 읽으면 `null`. 러너 공인 IP는 받는 API가 접속 IP로 알 수 있어 따로 보내지 않음 |
| `attempt_kinds` | 실패한 시도들의 종류(오래된 순). 성공이면 `null` |
| `confirmed` | `confirm_delay` 뒤 재확인까지 했는지. 성공이면 `null` |
| `probe` | HTTP 응답이 없던 실패에서 원인 분석용으로 직접 확인한 결과: `dns`(`ok`/`fail`), `tcp`(`open`/`refused`/`timeout`/`unreachable`/`error`/`skipped`), `tcp_ms`, `port`, `resolved_ips`(DNS로 해석된 서버 IP). 그 외엔 `null` |
| `attempts` | 이번 실행에서 시도한 횟수 (재확인 포함) |
| `state` | 알림 기준 상태 `up` / `down` (`alert_after` 반영) |
| `consecutive_failures` | 연속 실패한 실행 횟수 |
| `rate_limited` | 끝까지 `429`를 받아 `treat_429_as: "up"`으로 정상 처리됐으면 `true` |
| `event` | 이번 실행에서 보낸 알림 종류 `down` / `still_down` / `recovered`, 없으면 `null` |

- `url`은 쿼리 파라미터를 붙이기 전의 원래 주소입니다. 헤더·바디는 보내지 않습니다.
- `resolved_ips`, `url`처럼 민감한 값은 리포트 API로만 가고 공개 실행 로그에는 찍히지 않습니다.
- 받는 쪽 예시: backend-java의 `POST /api/uptime/reports` (OpenSearch에 저장, `REPORT_HEADERS`에 `{"X-Api-Key":"..."}`).
- 리포트 API 호출이 실패해도 텔레그램 알림은 그대로 나가고 워크플로도 실패하지 않습니다(로그에 경고만 남음).
- 받는 API는 2xx로 응답하면 됩니다. 응답 본문은 보지 않습니다.
- 로컬에서 `--dry-run`으로 실행하면 보낼 페이로드를 출력만 합니다.

## 예시

### HEAD로 가볍게

```json
{ "name": "web", "url": "https://www.example.com", "method": "HEAD" }
```

일부 서버는 HEAD를 지원하지 않아 405를 돌려줍니다. 그럴 땐 GET을 쓰세요.

### GET + 쿼리 파라미터 + 본문 확인

```json
{
  "name": "api",
  "url": "https://api.example.com/health",
  "params": { "deep": "true", "region": ["kr", "jp"] },
  "expected_status": [200],
  "expected_body_contains": "\"status\":\"ok\"",
  "max_response_ms": 2000
}
```

실제 요청: `GET https://api.example.com/health?deep=true&region=kr&region=jp`

### POST + 인증 헤더 + JSON 바디

```json
{
  "name": "ping-api",
  "url": "https://api.example.com/v1/ping",
  "method": "POST",
  "headers": { "Authorization": "Bearer xxxxx" },
  "json": { "source": "uptime-notifier" },
  "expected_status": ["200-204"]
}
```

### POST + 폼 데이터

```json
{
  "name": "legacy",
  "url": "https://legacy.example.com/check",
  "method": "POST",
  "form": { "mode": "ping" }
}
```

### POST 조회 API + 날짜 범위

검색·조회 API처럼 바디에 기간 조건이 필요한 경우, `endDate`를 먼 미래로 두면 시간이 지나도 고칠 필요가 없습니다. 결과는 적게 받도록 `size` 같은 값을 줄여 두면 서버 부담도 적습니다.

```json
{
  "name": "search-api",
  "url": "https://api.example.com/v1/search",
  "method": "POST",
  "headers": { "X-Api-Key": "xxxxx" },
  "json": { "keyword": "test", "startDate": "2020-01-01", "endDate": "2099-12-31", "page": 1, "size": 1 },
  "expected_status": [200]
}
```

응답에 특정 값이 있어야 정상으로 보고 싶다면 `expected_body_contains`를 함께 쓰세요(예: `"\"resultCode\":\"00\""`).

### 원문 바디 (XML 등)

```json
{
  "name": "soap",
  "url": "https://soap.example.com/service",
  "method": "POST",
  "headers": { "Content-Type": "text/xml; charset=utf-8" },
  "body": "<Envelope><Body><Ping/></Body></Envelope>"
}
```

### 리다이렉트 자체를 확인 (리다이렉트 대상은 체크하지 않음)

`www`가 다른 사이트(예: 인스타그램)로 리다이렉트하는 경우, 기본 설정(`follow_redirects: true`)으로는 리다이렉트된 외부 사이트까지 따라가서 그쪽 응답(예: 429)으로 판단하게 됩니다.
내 서버(nginx 등)가 살아 있는지만 보려면 리다이렉트를 따라가지 않고 리다이렉트 응답 자체를 정상으로 봅니다.

```json
{
  "name": "www",
  "url": "https://www.example.com",
  "method": "HEAD",
  "follow_redirects": false,
  "expected_status": [301, 302, 307, 308]
}
```

이렇게 하면 요청은 내 서버까지만 가고, 내 서버가 3xx로 응답하면 정상입니다. 서버가 죽었거나 5xx를 주면 장애로 잡힙니다.

## 제한

- GitHub 시크릿 하나는 최대 48KB입니다. 대상 수백 개 정도는 충분합니다.
- 체크는 최대 8개씩 병렬로 실행됩니다(`CHECK_WORKERS` 환경 변수로 조정).
- 헤더 값, 파라미터 값, 바디 값 중 4자 이상인 것은 로그 마스킹 대상으로 등록됩니다. `true` 같은 흔한 값이 로그에서 `***`로 보일 수 있는데 정상입니다.
