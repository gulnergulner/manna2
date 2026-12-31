// 수집 규칙. 고쳐서 배포하면 NAS를 건드리지 않아도 다음 확인부터 적용됩니다.
// 시각은 한국 시간, 요일은 0=일 … 6=토입니다. 확인 시각은 vercel.json의 crons(UTC)에 있습니다.
export const rules = {
  channelUrl: "https://www.youtube.com/@새가나안교회/streams",

  // start 이상 end 미만에 시작한 방송이 해당 예배입니다. over는 보통 끝나는 시각,
  // title은 시각만으로 구분되지 않을 때 쓰는 제목 단서입니다.
  services: [
    { kind: "dawn", days: [1, 2, 3, 4, 5], start: "00:00", end: "06:30", over: "06:00", title: /새벽/ },
    { kind: "evening", days: [1, 2, 3, 4], start: "17:00", end: "24:00", over: "22:00", title: /영성|저녁|전야/ },
    { kind: "evening", days: [5], start: "17:00", end: "24:00", over: "24:00", title: /금요|성령|저녁/ },
    { kind: "sunday", days: [0], start: "06:00", end: "12:00", over: "13:00", title: /주일/ },
  ],

  // 이 기간 안의 빠진 방송은 확인할 때마다 다시 요청합니다.
  lookbackDays: 7,
  // 같은 방송이 이만큼 실패하면 더 요청하지 않습니다.
  maxAttempts: 6,

  // NAS에 전달하는 다운로드 옵션
  download: {
    format: "bestaudio",
    bitrate: "192K",
    retries: 3,
    fragmentRetries: 3,
    timeoutSeconds: 7200,
    // 유튜브가 특정 클라이언트를 막을 때 지정합니다. 예: ["tv", "web_safari"]
    playerClients: [],
  },
  // 유튜브가 알린 길이와 MP3 길이의 허용 오차: 둘 중 큰 값
  tolerance: { seconds: 10, ratio: 0.02 },
};
