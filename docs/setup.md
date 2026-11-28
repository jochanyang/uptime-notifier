# 설치 가이드

처음부터 알림을 받기까지의 순서입니다. 

## 1. 체크 대상 JSON 작성

[예시 파일](../examples/targets.example.json)을 참고해 내 PC에 `targets.json`을 만듭니다.
이 파일명은 `.gitignore`에 들어 있어서 실수로 커밋되지 않습니다.

```json
[
  { "name": "homepage", "url": "https://www.my-service.com", "method": "HEAD" },
  { "name": "api", "url": "https://api.my-service.com/health", "expected_status": [200] }
]
```

필드 전체 설명은 [설정 레퍼런스](configuration.md)를 보세요. 등록 전에 [로컬 테스트](local-testing.md)로 형식과 동작을 확인하는 걸 추천합니다.

> 💡 `name`은 공개 로그에 그대로 찍힙니다. `my-company-admin`처럼 서비스를 추측할 수 있는 이름 대신 `api`, `web-1` 같은 중립적인 이름을 쓰세요.

## 2. GitHub Secrets 등록

저장소 **Settings → Secrets and variables → Actions → Secrets 탭 → New repository secret**에서 등록합니다.

| 이름 | 필수 | 값 |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | ✅ | 1단계의 토큰 |
| `TELEGRAM_CHAT_ID` | ✅ | 2단계의 채팅 ID |
| `TARGETS_JSON` | ✅ | 3단계 JSON 전체 |
| `TELEGRAM_THREAD_ID` | | 토픽 ID (포럼 그룹만) |
| `REPORT_URL` | | 매 실행의 성공/실패 기록을 보낼 API 주소. [설정 레퍼런스](configuration.md#결과-리포트-api) 참고 |
| `REPORT_HEADERS` | | 리포트 API에 붙일 헤더 JSON. 예: `{"Authorization":"Bearer xxx"}` |
| `HEARTBEAT_URL` | | [운영 가이드의 하트비트](operations.md#모니터-자체를-감시하기-하트비트) 참고 |

[GitHub CLI](https://cli.github.com/)를 쓰면 더 편하고, 쉘 히스토리에 값이 남지 않습니다.

```bash
gh secret set TELEGRAM_BOT_TOKEN          # 입력 프롬프트에 붙여넣기
gh secret set TELEGRAM_CHAT_ID
jq -c . targets.json | gh secret set TARGETS_JSON   # 한 줄로 압축해서 등록
```

> 💡 JSON은 **한 줄로 압축해서** 넣는 걸 권장합니다(`jq -c`). 여러 줄 시크릿도 동작은 하지만 한 줄이 마스킹이 더 확실합니다.
> 시크릿은 등록 후 다시 볼 수 없으니, 원본 `targets.json`은 비밀번호 관리자 등 안전한 곳에 보관하세요.

### 선택: 알림 시간대 변경

알림에 찍히는 시간은 기본 `Asia/Seoul`입니다. 바꾸려면 **Variables 탭**에 `ALERT_TIMEZONE`(예: `UTC`, `America/New_York`)을 추가합니다. 비밀이 아니므로 Secret이 아닌 Variable로 둡니다.

### 선택: 정상 상태 요약 시각 변경

수동 실행 때와 매일 09시·17시에 전체 대상 상태를 텔레그램으로 보냅니다. 시각을 바꾸려면 **Variables 탭**에 `SUMMARY_HOURS`(예: `9`, `8,18`, 끄려면 `off`)를 추가합니다. → [정상 상태 요약](configuration.md#정상-상태-요약)

## 3. Actions 권한·보안 설정 확인

**Settings → Actions → General**에서:

- **Actions permissions**: Allow all actions (또는 `actions/*`만 허용)
- **Fork pull request workflows from outside collaborators**: `Require approval for all external contributors` 선택 권장
  (모르는 사람이 PR로 워크플로를 바꿔 실행하는 걸 막습니다. 자세한 이유는 [운영 및 보안 가이드](operations.md#공개-저장소-보안-체크리스트))

## 4. 첫 실행

1. **Actions** 탭 → 왼쪽 **Health Check** → **Run workflow**
2. `send_test_message` 체크 → **Run workflow** → 텔레그램에 "테스트 메시지입니다"가 오면 토큰·채팅 ID 설정 완료
3. 체크 해제하고 한 번 더 실행 → 실행 결과의 **Summary**에서 대상별 ✅/❌ 확인

처음 실행에서 이미 장애인 대상이 있으면 바로 💀 알림이 옵니다. 모두 정상이면 알림이 오지 않는 것이 정상입니다(상태가 바뀔 때만 알림).

이후엔 매시간 7분에 자동 실행됩니다. 단, GitHub 스케줄은 지연될 수 있습니다. → [운영 가이드](operations.md#스케줄cron의-한계)
