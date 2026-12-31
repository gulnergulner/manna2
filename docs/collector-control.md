# 수집 구조: Vercel이 찾고, NAS가 받습니다

```text
Vercel (apps/control, 정해진 시각마다)          NAS (services/collector, 항상 대기)
1. 채널 라이브 목록에서 방송 추출
2. NAS 현황 조회  ── GET  nc.godagent.net/api/collector ──▶ 게시된 ID, 실패 기록
3. 빠진 방송 요청 ── POST nc.godagent.net/api/collector ──▶ 대기열에 저장
                                                        4. 다운로드 → MP3 변환 → 검증 → 게시
```

| 바꾸고 싶은 것 | 고칠 곳 | NAS 작업 |
| --- | --- | --- |
| 예배 시간대·제목 단서, 며칠 전까지 다시 요청할지, 재시도 횟수, 음질·형식·유튜브 클라이언트, 길이 허용 오차 | `apps/control/lib/rules.js` | 없음 |
| 확인 시각 | `apps/control/vercel.json`의 `crons` (UTC) | 없음 |
| 방송 추출·판단 방법 | `apps/control/lib/youtube.js`, `decide.js` | 없음 |
| yt-dlp 버전, 다운로드·변환·게시 과정 | `services/collector` | `git pull` 후 이미지 재빌드 |

## 고치고 배포하기

```sh
cd apps/control
npm test          # 규칙 검사
npm run preview   # 실제 채널로 판단만 확인 (NAS에 요청하지 않음)
cd ../.. && vercel deploy --prod
```

## 확인 시각 (한국 시간)

| 예배 | 요일 | 첫 확인 | 재확인 |
| --- | --- | --- | --- |
| 새벽 | 월–금 | 06시대 | 07시대 |
| 저녁 | 월–목 | 22시대 | 23시대 |
| 금요일 저녁 | 토 | 00시대 | 01시대 |
| 주일 | 일 | 13시대 | 14시대 |

Vercel Hobby 요금제에서는 각 예약이 하루 한 번만 가능하고, 표시된 시간대 안의 임의 시각에 실행됩니다. 드물게 실행이 누락될 수 있으므로 확인할 때마다 최근 `lookbackDays`일의 빠진 방송도 함께 요청합니다.

## 판단 방식

- 개별 영상 페이지는 Vercel 서버에서 막히므로(`LOGIN_REQUIRED`) 채널 목록의 종료 여부, 길이, "N시간 전"으로 시작 시각을 계산합니다. 시각만으로 확실하지 않으면 제목이 맞는 예배만 요청합니다.
- NAS는 실제 시작 시각이 요청한 예배 시간대와 다르면 `unexpected_start_time`으로 거부합니다. 다음 확인 때 Vercel이 그 시각으로 예배 종류를 바로잡습니다.
- 유튜브 목록 화면의 구조가 바뀌면 `youtube_page_unreadable` 또는 `youtube_list_empty` 오류가 납니다. `lib/youtube.js`를 고칩니다.

## 비밀값

| 이름 | 위치 | 용도 |
| --- | --- | --- |
| `COLLECTOR_TOKEN` | Vercel, NAS `.env.nas` (같은 값, 32자 이상) | Vercel이 NAS에 요청할 때 확인 |
| `CRON_SECRET` | Vercel | 확인 작업을 실행할 권한 |
| `NAS_COLLECTOR_URL` | Vercel | `https://nc.godagent.net/api/collector` |

NAS는 `schemas/collect-request.schema.json`에 맞는 요청만 받습니다. 유튜브 영상 주소와 정해진 옵션만 허용하고, 처음 저장한 채널이 아닌 영상은 거부합니다.

## 지금 바로 확인하기

`CRON_SECRET`이 필요합니다. `?dry=1`을 붙이면 판단만 보여 주고 요청하지 않습니다.

```sh
curl -H "Authorization: Bearer $CRON_SECRET" 'https://manna2-control.vercel.app/api/check?dry=1'
```

Vercel 프로젝트의 **Logs**에도 확인할 때마다 같은 내용이 남습니다. NAS 쪽 과정은 [로그 분석](operations.md#로그-분석)을 참고하세요.
