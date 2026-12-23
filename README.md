# CoreBrief Auto — GitHub Actions 자동화 파이프라인

`@corebrief_kr`(KR, Threads·Instagram)와 `@CoreBrief_gl`(Global, X)용 **1080×1080 카드뉴스 자동 생성·발행** 파이프라인입니다.
GitHub Actions(Public 저장소 무료)에서 하루 4번(08:00 / 12:00 / 16:00 / 20:00 KST) 실행됩니다.

- 저장소: https://github.com/kimnuo/corebrief-auto (Public)
- 워크플로: `.github/workflows/corebrief.yml`

## 동작 흐름

1. **`scripts/fetch_and_build.py`**
   - **KR RSS**: 연합뉴스 경제(`economy.xml`) · 산업(`industry.xml`) · 최신(`news.xml`)
   - **GL RSS**: TechCrunch AI · CNBC Tech · CNBC Top · BBC World
   - 위 피드가 실패하거나 신규 기사가 없으면 Google News RSS(KR/EN)로 자동 폴백
   - `state/posted.json`(정규화 URL · guid · 제목) 기준 엄격 중복 제외
   - AI · 테크 · 경제 · 정책 키워드 + 최신성(48h, 없으면 168h)으로 팩트 기사 1건 선택 (연예·스포츠·부고·칼럼·Cramer 등 의견/낚시성 제외)
   - 헤드라인 + 사실 불릿 3개를 **출처 텍스트에서만** 추출: RSS 제목/요약 + 원문 기사 본문 발췌(베스트 에포트, 실패 시 RSS 요약만 사용). 없는 사실을 지어내지 않음
   - **선택**: `GEMINI_API_KEY`가 있으면 Gemini REST API로 "사실만, 의견 금지, JSON" 프롬프트를 적용. 키가 없거나 호출/형식이 잘못되면 조용히 RSS 추출로 폴백
   - `render_card.py`로 `output/{YYYYMMDD-HHMM}-kr.png`, `-gl.png` 렌더 + `output/{YYYYMMDD-HHMM}-bundle.json` 저장
   - KR 카드는 Instagram용 JPEG 사본 `output/{YYYYMMDD-HHMM}-kr.jpg`(quality 92)도 함께 저장 (번들 `card_image_jpg`). PNG는 기존 그대로 Threads용 `card_image`
   - `--dry-run`이면 `state/posted.json`을 바꾸지 않음
2. **커밋·푸시** — 카드 PNG가 공개 raw URL로 먼저 열려 있어야 Threads/X가 이미지를 가져갈 수 있으므로 게시 전에 `state/`·`output/`을 커밋·푸시합니다.
3. **`scripts/publish_social.py`**
   - **Threads Graph API (`@corebrief_kr`)**: 이미지 게시 + 출처·구독 링크 댓글. `THREADS_USER_ID`, `THREADS_ACCESS_TOKEN`, `PUBLIC_IMAGE_BASE_URL`이 모두 있을 때만 발행
   - **Instagram API with Instagram Login (`@corebrief_kr`)**: `https://graph.instagram.com/v21.0` 컨테이너 생성(`/{IG_USER_ID}/media`, image_url+caption) → `status_code=FINISHED`까지 최대 60초 폴링 → `media_publish` → `permalink` 조회. caption은 KR 캡션 + `\n\n` + reply(출처·원문·구독 링크)를 합쳐 최대 2,200자. `IG_USER_ID`, `IG_ACCESS_TOKEN`, `PUBLIC_IMAGE_BASE_URL`(없으면 `GITHUB_REPOSITORY`에서 자동 유추)이 모두 있을 때만 발행. 이미지가 있으면 `card_image_jpg`(`-kr.jpg`) 우선, 없으면 PNG URL로 폴백
   - **X API v2 (`@CoreBrief_gl`)**: v1.1 미디어 업로드(OAuth 1.0a) + v2 트윗 + 원문·구독 링크 답글. `X_API_KEY`, `X_API_SECRET`, `X_ACCESS_TOKEN`, `X_ACCESS_TOKEN_SECRET`이 모두 있을 때만 발행
   - 토큰이 없는 플랫폼은 로그만 남기고 정상 종료(exit 0). 한 플랫폼 오류가 다른 플랫폼 발행을 막지 않음
   - 발행 결과는 번들 JSON의 `publish` 필드와 `output/publish-log.jsonl`에 기록
4. **발행 상태 커밋** — 번들 JSON의 발행 상태를 커밋·푸시

## 파일 구조

```
.
├─ .github/workflows/corebrief.yml   # 스케줄(UTC 23,3,7,11 = KST 08,12,16,20) + workflow_dispatch
├─ assets/logo-kr.png, logo-gl.png    # 카드 로고
├─ render_card.py                     # 1080×1080 카드 렌더러 (Noto Sans CJK KR 자동 탐색)
├─ scripts/fetch_and_build.py         # RSS 수집 → 팩트 추출 → PNG + 번들
├─ scripts/publish_social.py          # Threads / Instagram / X 발행 (토큰 없으면 skip)
├─ state/posted.json                  # 중복 방지 기록 (초기값: 빈 목록)
├─ output/                            # {YYYYMMDD-HHMM}-kr.png / -kr.jpg / -gl.png / -bundle.json / latest.json
├─ requirements.txt                   # Pillow, requests, requests-oauthlib
└─ README.md
```

## 로컬 실행

```bash
pip install -r requirements.txt

# 카드·번들만 생성 (state/posted.json 변경 없음, 게시 API 호출 없음)
python3 scripts/fetch_and_build.py --dry-run

# 실제 실행 (state/posted.json 갱신; 게시는 토큰 있을 때만)
python3 scripts/fetch_and_build.py

# 발행 페이로드 미리보기
python3 scripts/publish_social.py --dry-run
```

옵션: `--no-article`(기사 본문 발췌 생략), `--no-gemini`(AI 정리 생략), `--bundle <path>`(특정 번들 발행)

폰트: 워크플로가 `sudo apt-get install -y fonts-noto-cjk`로 설치합니다. 로컬에서는 Noto Sans CJK KR / AppleSDGothicNeo / Malgun Gothic을 자동 탐색하며, 필요 시 `COREBRIEF_FONT_PATH`, `COREBRIEF_MONO_FONT_PATH` 환경변수로 지정할 수 있습니다.

## ⚠️ 워크플로 파일이 아직 등록되지 않았다면 (수동 1회 등록)

Pickle의 GitHub 연결 앱 권한으로는 `.github/workflows/` 파일을 푸시할 수 없습니다 (`403: refusing to allow a GitHub App ... without workflows permission`).
아래 파일만 GitHub 웹에서 **1회** 직접 저장해 주세요.

1. https://github.com/kimnuo/corebrief-auto/new/main?filename=.github/workflows/corebrief.yml 열기
   (또는 저장소 → **Add file → Create new file** → 파일명에 `.github/workflows/corebrief.yml` 입력)
2. 이 저장소의 `setup/corebrief.workflow.yml` 내용을 전체 복사해 붙여넣기
   - raw: https://raw.githubusercontent.com/kimnuo/corebrief-auto/main/setup/corebrief.workflow.yml
3. **Commit changes** → 저장소 **Actions** 탭 → `CoreBrief Auto Publish` 확인 → **Run workflow**

이후에는 매일 08:00 / 12:00 / 16:00 / 20:00 KST 에 자동 실행됩니다.

## 저장소 만들기 / 무료 Actions 확인

1. GitHub에서 `kimnuo/corebrief-auto` **Public** 저장소 생성 (완료됨)
2. 이 폴더 내용을 `main` 브랜치에 푸시
3. 저장소 **Actions** 탭 → `CoreBrief Auto Publish` 워크플로 활성화 확인
4. **Public 저장소**는 표준 GitHub-hosted runner(`ubuntu-latest`)가 무료입니다. (Private로 바꾸면 월 2,000분 무료 한도를 소모합니다.)
5. 수동 1회 실행: Actions → CoreBrief Auto Publish → **Run workflow** (`dry_run` 체크하면 빌드만 하고 커밋·발행하지 않음)

## Secrets 설정 (Settings → Secrets and variables → Actions)

| Secret | 필수 여부 | 설명 |
|---|---|---|
| `GEMINI_API_KEY` | 선택 | 있으면 Gemini로 헤드라인·3줄을 팩트 전용 프롬프트로 다듬음. 없어도 기본 RSS 추출로 완전 동작 |
| `GEMINI_MODEL` (Variable) | 선택 | 기본 시도 순서 `gemini-3.5-flash-lite` → `gemini-3.6-flash` → `gemini-3.8-flash` |
| `THREADS_USER_ID` | Threads 발행 시 | Threads Graph API user id |
| `THREADS_ACCESS_TOKEN` | Threads 발행 시 | Threads 장기 액세스 토큰 (`threads_basic`, `threads_content_publish`) |
| `PUBLIC_IMAGE_BASE_URL` | 선택 | 예: `https://raw.githubusercontent.com/kimnuo/corebrief-auto/main`. 비워 두면 `GITHUB_REPOSITORY`에서 자동 유추 (Threads·Instagram 공통) |
| `IG_USER_ID` | Instagram 발행 시 | Instagram 프로페셔널 계정 숫자 ID (Instagram API with Instagram Login) |
| `IG_ACCESS_TOKEN` | Instagram 발행 시 | Instagram 장기 액세스 토큰 (약 60일 유효, 주기적 갱신 필요) |
| `X_API_KEY` | X 발행 시 | X Developer 앱 API Key (Consumer Key) |
| `X_API_SECRET` | X 발행 시 | X API Secret (Consumer Secret) |
| `X_ACCESS_TOKEN` | X 발행 시 | OAuth 1.0a Access Token |
| `X_ACCESS_TOKEN_SECRET` | X 발행 시 | OAuth 1.0a Access Token Secret |

### Threads Graph API 참고

- Meta for Developers에서 Threads API 앱 생성 → `threads_basic`, `threads_content_publish` 권한 → 장기 토큰 발급(약 60일 만료, 주기적 갱신 필요)
- 게시 한도: 계정당 24시간 250건(정책 변동 가능)
- 이미지 URL은 공개 접근 가능한 HTTPS여야 함 → 이 워크플로는 카드를 먼저 커밋·푸시한 뒤 게시하므로 `raw.githubusercontent.com/.../output/...png`가 바로 열림
- 흐름: 이미지 컨테이너 생성(`media_type=IMAGE`) → 처리 완료(`FINISHED`) 대기 → `threads_publish` → 텍스트 댓글(`reply_to_id`) 게시

### Instagram API 참고 (Instagram API with Instagram Login)

- Facebook 페이지 연결 없이 `https://graph.instagram.com/v21.0` + Instagram 로그인 사용자 토큰으로 동작
- Meta for Developers 앱 → **Instagram API setup with Instagram Login** → 권한 `instagram_business_basic`, `instagram_business_content_publish` → Instagram 프로페셔널 계정으로 로그인해 장기(60일) 액세스 토큰 발급 → `IG_USER_ID`(숫자 ID)와 함께 Secret 등록
- 흐름: `POST /{IG_USER_ID}/media`(`image_url`, `caption`) → `GET /{creation_id}?fields=status_code,status`를 `FINISHED`까지 최대 60초 폴링 → `POST /{IG_USER_ID}/media_publish` → `GET /{media_id}?fields=permalink`
- 게시 한도: 계정당 24시간 100건(정책 변동 가능)
- **이미지 형식**: Meta Instagram Content Publishing은 JPEG를 요구할 수 있습니다. 그래서 `fetch_and_build.py`가 KR 카드의 JPEG 사본(`-kr.jpg`, quality 92)을 함께 저장하고, `publish_instagram`이 `.jpg`가 있으면 우선 사용합니다. 예전 번들처럼 PNG만 있으면 PNG URL로 시도하고, 실패하면 에러 메시지에 JPEG 필요 힌트와 `-kr.jpg` 경로를 남깁니다

### Instagram 자동 발행 켜기 — 워크플로에 env 2줄 추가 (GitHub 웹에서 1회)

`.github/workflows/corebrief.yml`의 **"3) Publish to Threads (@corebrief_kr) & X (@CoreBrief_gl)"** 스텝 `env:`에 아래 **2줄**을 직접 추가하세요 (저장소 Settings → Secrets and variables → Actions에 `IG_USER_ID`, `IG_ACCESS_TOKEN` 등록 후):

```yaml
          IG_USER_ID: ${{ secrets.IG_USER_ID }}
          IG_ACCESS_TOKEN: ${{ secrets.IG_ACCESS_TOKEN }}
```

또는 이 저장소의 `setup/corebrief.workflow.yml` 전체를 복사해 `.github/workflows/corebrief.yml`에 붙여넣어도 됩니다(이미 두 줄이 반영됨).

### X API v2 참고

- OAuth 1.0a 사용자 컨텍스트(4개 키)로 `POST https://api.x.com/2/tweets`, 미디어는 `POST https://upload.twitter.com/1.1/media/upload.json`
- 앱 권한이 **Read and Write**여야 하며, X Developer Portal에서 앱 생성 후 수동으로 권한을 올리고 토큰을 재발급해야 할 수 있음
- **무료(Free) 플랜 제한**: 읽기 호출이 극히 제한적이고 게시 월 한도가 존재(약 500건/월 수준으로 알려짐 — 최신 한도·정책은 X Developer Portal 기준으로 확인 필요). 리플·미디어 업로드 권한도 플랜에 따라 제한될 수 있음
- 위 제한 때문에 KR(Threads)은 무료로 무리 없이 돌고, X는 무료 한도 내에서 하루 4건 이내로 운영하는 것을 권장

## 출력 파일

- `output/{YYYYMMDD-HHMM}-kr.png` — KR 카드 (다크 네이비)
- `output/{YYYYMMDD-HHMM}-kr.jpg` — KR 카드 JPEG 사본 (Instagram용, quality 92)
- `output/{YYYYMMDD-HHMM}-gl.png` — GL 카드 (라이트)
- `output/{YYYYMMDD-HHMM}-bundle.json` — 헤드라인·3줄·캡션·댓글·원문 URL·구독 CTA(`https://corebriefkr.substack.com/subscribe`, `https://corebriefgl.substack.com/subscribe`)·발행 상태
- `output/latest.json` — 최신 번들 포인터
- `output/publish-log.jsonl` — 발행 시도 로그
- `state/posted.json` — 중복 방지 기록(최근 400건 유지)
- 오래된 output 파일은 최근 24회차(약 6일)만 남기고 자동 삭제

## 트러블슈팅

- **Actions에서 워크플로 파일 푸시가 403 (`refusing to allow ... to create or update workflow`)** → GitHub 연결 앱/토큰에 Workflows 권한이 없는 경우입니다. GitHub 웹에서 직접 파일을 올리거나 앱 권한을 확인하세요.
- **푸시 권한 오류** → 워크플로 `permissions: contents: write`가 있으므로 저장소 Settings → Actions → General → Workflow permissions 가 "Read and write permissions"인지 확인.
- **한글 폰트 깨짐/폰트 없음 오류** → `fonts-noto-cjk` 설치 여부 확인 (`fc-list | grep -i "Noto Sans CJK"`).
- **기사 본문 발췌 실패** → RSS 요약 기반으로 자동 폴백되며 카드는 정상 생성됩니다.
