# 로컬 테스트

시크릿에 등록하기 전에 내 PC에서 설정과 동작을 확인할 수 있습니다. Python 3.9 이상만 있으면 되고 설치할 패키지는 없습니다.

## 1. 드라이런 (텔레그램 전송 없이)

```bash
cp examples/targets.example.json targets.json   # 실제 값으로 수정 (커밋되지 않음)
python3 scripts/healthcheck.py --config targets.json --dry-run --state .state/local.json
```

- 각 대상의 `[UP]` / `[DOWN]` 결과가 출력됩니다.
- 보낼 텔레그램 메시지가 `----- telegram message (dry-run, URL masked) -----` 아래에 출력됩니다. 드라이런 출력에서도 URL은 `***`로 가려지고, 실제 텔레그램 메시지에는 전체 URL이 들어갑니다.
- `REPORT_URL` 환경 변수를 주면 리포트 API로 보낼 JSON이 `----- report payload (dry-run) -----` 아래에 출력됩니다(전송은 안 함).
- 상태는 `.state/local.json`에 저장됩니다. 같은 명령을 다시 실행하면 상태가 바뀐 대상만 알림이 나오는 걸 확인할 수 있습니다.
- 처음부터 다시 보고 싶으면 `rm -rf .state`.

> 💡 로그에는 URL·호스트가 `***`로 가려져서 나옵니다. GitHub Actions에서 보이는 것과 같습니다.

## 2. 실제 텔레그램으로 보내 보기

```bash
export TELEGRAM_BOT_TOKEN='123456789:AAH...'
export TELEGRAM_CHAT_ID='123456789'

# 테스트 메시지만 보내기
python3 scripts/healthcheck.py --test-message

# 실제 체크 + 알림
python3 scripts/healthcheck.py --config targets.json --state .state/local.json
```

토큰을 쉘 히스토리에 남기기 싫다면 `.env` 파일(커밋되지 않음)에 넣고 불러옵니다.

```bash
# .env
export TELEGRAM_BOT_TOKEN='...'
export TELEGRAM_CHAT_ID='...'
```

```bash
source .env
```

`--config` 대신 `TARGETS_JSON` 환경 변수로 줄 수도 있습니다(Actions와 같은 방식).

```bash
TARGETS_JSON="$(cat targets.json)" python3 scripts/healthcheck.py --dry-run
```

## 3. 장애·복구 알림 흐름 확인

일부러 실패하는 대상을 넣어 봅니다.

```json
[
  { "name": "will-fail", "url": "https://httpbin.org/status/503", "retries": 0 }
]
```

1. 실행 → 💀 서비스 체크 비정상 감지!
2. 다시 실행 → 알림 없음 (이미 장애 상태)
3. URL을 `https://httpbin.org/status/200`으로 바꾸면 `url`이 바뀌어 새 대상으로 취급되니, 대신 `expected_status`를 `[503]`으로 바꾸고 실행 → ✅ 서비스 체크 정상 복구!

로컬 실행에서는 적응형 복구 추적이 기본 꺼짐(`RECOVERY_WATCH_SECONDS=0`)이라 바로 종료됩니다. 복구 추적 루프까지 로컬에서 확인하려면 환경 변수를 지정하세요.

```bash
RECOVERY_WATCH_SECONDS=60 RECOVERY_WATCH_INTERVAL=10 \
  python3 scripts/healthcheck.py --config targets.json --dry-run --state .state/local.json
```

## 4. 옵션

| 옵션 | 설명 |
|---|---|
| `--config PATH` | 대상 JSON 파일 (없으면 `TARGETS_JSON` 환경 변수) |
| `--state PATH` | 상태 파일 경로 (기본 `.state/state.json`) |
| `--dry-run` | 텔레그램으로 보내지 않고 메시지를 출력 |
| `--test-message` | 테스트 메시지만 보내고 종료 |
| `--fail-on-down` | 장애 대상이 있으면 종료 코드 3 |
| `--summary` | 시각과 관계없이 전체 대상 상태 요약도 보냄 (워크플로의 `send_summary` 입력) |
| `--workers N` | 병렬 체크 수 (기본 8) |

종료 코드: `0` 정상, `1` 설정 오류, `2` 텔레그램 전송 실패, `3` 장애 있음(`--fail-on-down`일 때만).

## 5. 단위 테스트

```bash
python3 -m unittest discover -s tests -v
```

로컬 HTTP 서버를 띄워 HEAD/GET/POST, 파라미터, 재시도, 리다이렉트, 상태 전이, 로그 마스킹, 리포트 API 전송을 확인합니다. 외부 네트워크나 시크릿이 필요 없고, PR을 올리면 `Test` 워크플로가 같은 테스트를 실행합니다.
