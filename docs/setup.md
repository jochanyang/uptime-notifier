# 설치 가이드

처음부터 알림을 받기까지의 순서입니다. 15분 정도 걸립니다.

## 1. 텔레그램 봇 만들기

1. 텔레그램에서 [@BotFather](https://t.me/BotFather)를 열고 `/newbot`을 보냅니다.
2. 봇 이름(표시명)과 사용자명(`..._bot`으로 끝나야 함)을 입력합니다.
3. BotFather가 알려주는 토큰(`123456789:AAH...` 형식)을 복사합니다. 이것이 `TELEGRAM_BOT_TOKEN`입니다.

> ⚠️ 토큰이 있으면 누구나 이 봇으로 메시지를 보낼 수 있습니다. 코드·이슈·채팅에 붙여넣지 말고 시크릿에만 넣으세요.
> 유출됐다면 BotFather에서 `/revoke`로 바로 재발급하고 시크릿을 갱신하세요.

## 2. 채팅 ID 확인하기

알림을 **어디로** 받을지에 따라 방법이 조금 다릅니다.

### 개인 채팅(1:1)으로 받기

1. 방금 만든 봇을 텔레그램에서 검색해 열고 **시작(/start)** 을 누르거나 아무 메시지나 보냅니다.
   (봇은 먼저 말을 걸 수 없어서, 내가 한 번은 메시지를 보내야 합니다.)
2. 브라우저에서 아래 주소를 엽니다. `<TOKEN>`은 봇 토큰으로 바꿉니다.

   ```
   https://api.telegram.org/bot<TOKEN>/getUpdates
   ```

3. 응답에서 `"chat":{"id":123456789, ...}` 부분의 숫자가 `TELEGRAM_CHAT_ID`입니다.

터미널을 쓴다면:

```bash
curl -s "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/getUpdates" | python3 -m json.tool | grep -A3 '"chat"'
```

> 💡 결과가 `{"ok":true,"result":[]}`로 비어 있으면 봇에 메시지를 다시 보내고 새로고침하세요.
> 웹훅을 설정한 봇이면 `getUpdates`가 동작하지 않으니 알림 전용 봇을 따로 만드는 걸 권장합니다.

### 그룹으로 받기 (팀과 함께 보기)

1. 그룹에 봇을 초대합니다.
2. 그룹에서 `/start@봇사용자명`을 보냅니다. (봇은 기본 설정(privacy mode)에서 명령어만 읽기 때문입니다.)
3. 위와 같이 `getUpdates`를 열면 `"chat":{"id":-1001234567890, "type":"supergroup"...}`가 보입니다.
   그룹 ID는 **마이너스(-)를 포함한 전체 숫자**를 그대로 씁니다.

포럼(토픽)이 켜진 그룹에서 특정 토픽으로 받으려면, 그 토픽에서 메시지를 보낸 뒤 `getUpdates`의 `"message_thread_id"` 값을 `TELEGRAM_THREAD_ID` 시크릿에 넣습니다.

### 채널로 받기

봇을 채널 **관리자**로 추가하고 채널에 글을 하나 올린 뒤 `getUpdates`에서 `channel_post.chat.id`(`-100...`)를 확인합니다.

## 3. 체크 대상 JSON 작성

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

## 4. GitHub Secrets 등록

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

## 5. Actions 권한·보안 설정 확인

**Settings → Actions → General**에서:

- **Actions permissions**: Allow all actions (또는 `actions/*`만 허용)
- **Fork pull request workflows from outside collaborators**: `Require approval for all external contributors` 선택 권장
  (모르는 사람이 PR로 워크플로를 바꿔 실행하는 걸 막습니다. 자세한 이유는 [운영 및 보안 가이드](operations.md#공개-저장소-보안-체크리스트))

## 6. 첫 실행

1. **Actions** 탭 → 왼쪽 **Health Check** → **Run workflow**
2. `send_test_message` 체크 → **Run workflow** → 텔레그램에 "테스트 메시지입니다"가 오면 토큰·채팅 ID 설정 완료
3. 체크 해제하고 한 번 더 실행 → 실행 결과의 **Summary**에서 대상별 ✅/❌ 확인

처음 실행에서 이미 장애인 대상이 있으면 바로 💀 알림이 옵니다. 모두 정상이면 알림이 오지 않는 것이 정상입니다(상태가 바뀔 때만 알림).

이후엔 매시간 7분에 자동 실행됩니다. 단, GitHub 스케줄은 지연될 수 있습니다. → [운영 가이드](operations.md#스케줄cron의-한계)
