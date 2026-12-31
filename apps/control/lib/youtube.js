// 채널의 라이브 목록 페이지에서 방송을 추출합니다.
// 개별 영상 페이지는 Vercel 서버에서 LOGIN_REQUIRED로 막히므로 사용하지 않습니다.
const UNIT = { 초: 1, 분: 60, 시간: 3600, 일: 86400, 주: 604800, 개월: 2592000, 년: 31536000 };

export async function fetchBroadcasts(channelUrl, fetcher = fetch) {
  const url = new URL(channelUrl);
  url.search = "hl=ko&gl=KR";
  const response = await fetcher(url, {
    headers: { "accept-language": "ko-KR,ko;q=0.9" },
    signal: AbortSignal.timeout(20_000),
  });
  if (!response.ok) throw new Error(`youtube_http_${response.status}`);
  return parseBroadcasts(await response.text());
}

export function parseBroadcasts(html) {
  const raw = /var ytInitialData = (\{.*?\});<\/script>/s.exec(html)?.[1];
  if (!raw) throw new Error("youtube_page_unreadable");
  const videos = [];
  walk(JSON.parse(raw), (key, value) => {
    if (key === "lockupViewModel" && /^[\w-]{11}$/.test(value.contentId ?? "")) videos.push(read(value));
  });
  if (!videos.length) throw new Error("youtube_list_empty");
  return videos;
}

function read(item) {
  const badges = [];
  walk(item.contentImage, (key, value) => key === "thumbnailBadgeViewModel" && badges.push(value.text));
  const lines = [];
  walk(item.metadata?.lockupMetadataViewModel?.metadata, (key, value) => key === "content" && lines.push(value));
  const clock = badges.find((b) => /^\d+(:\d\d){1,2}$/.test(b ?? ""));
  // "스트리밍 시간: 2시간 전"은 방송이 끝난 뒤에만 나오며, 끝난 시각이 기준입니다.
  const ago = lines.map((l) => /^스트리밍 시간:\s*(\d+)\s*(초|분|시간|일|주|개월|년) 전/.exec(l)).find(Boolean);
  return {
    id: item.contentId,
    title: item.metadata?.lockupMetadataViewModel?.title?.content ?? "",
    durationSeconds: clock ? clock.split(":").reduce((sum, n) => sum * 60 + Number(n), 0) : null,
    // 표시는 버림한 값이라 실제 경과 시간은 [min, max) 사이입니다.
    endedAgo: ago ? { min: ago[1] * UNIT[ago[2]], max: (Number(ago[1]) + 1) * UNIT[ago[2]] } : null,
  };
}

function walk(node, visit) {
  if (!node || typeof node !== "object") return;
  for (const [key, value] of Object.entries(node)) {
    visit(key, value);
    walk(value, visit);
  }
}
