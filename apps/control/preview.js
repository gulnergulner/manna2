// 배포 전에 규칙을 실제 채널로 시험합니다. NAS에는 아무 요청도 보내지 않습니다: npm run preview
import { decide } from "./lib/decide.js";
import { rules } from "./lib/rules.js";
import { fetchBroadcasts } from "./lib/youtube.js";

const videos = await fetchBroadcasts(rules.channelUrl);
const { items } = await (await fetch("https://nc.godagent.net/api/sermons")).json();
const { expected, decisions } = decide(videos, { published: items.map((i) => i.id), jobs: [] }, Date.now());
console.log(expected);
console.table(decisions);
