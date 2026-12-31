// Vercel Cron이 호출합니다: 유튜브에서 방송 링크 추출 → NAS에 없는 것만 다운로드 요청
import { createHash, timingSafeEqual } from "node:crypto";
import { decide } from "../lib/decide.js";
import { rules } from "../lib/rules.js";
import { fetchBroadcasts } from "../lib/youtube.js";

const digest = (text) => createHash("sha256").update(text).digest();
const same = (a, b) => timingSafeEqual(digest(a), digest(b));

async function nas(method, body) {
  const response = await fetch(process.env.NAS_COLLECTOR_URL, {
    method,
    redirect: "error",
    headers: { authorization: `Bearer ${process.env.COLLECTOR_TOKEN}`, "content-type": "application/json" },
    body: body && JSON.stringify(body),
    signal: AbortSignal.timeout(15_000),
  });
  if (!response.ok) throw new Error(`nas_http_${response.status}: ${(await response.text()).slice(0, 200)}`);
  return response.json();
}

export async function GET(request) {
  const secret = process.env.CRON_SECRET ?? "";
  if (secret.length < 16 || !same(request.headers.get("authorization") ?? "", `Bearer ${secret}`))
    return Response.json({ error: "unauthorized" }, { status: 401 });
  // ?dry=1 은 판단만 보여 주고 NAS에 요청하지 않습니다.
  const dry = new URL(request.url).searchParams.has("dry");
  const report = { event: "check", dry };
  try {
    const [videos, current] = await Promise.all([fetchBroadcasts(rules.channelUrl), nas("GET")]);
    const { expected, decisions, request: order } = decide(videos, current, Date.now(), rules);
    const shown = decisions.filter((d) => !["published", "too_old"].includes(d.result));
    Object.assign(report, { expected, videos: videos.length, decisions: shown, worker: current.worker });
    if (!dry) report.accepted = (await nas("POST", order)).accepted;
    console[expected.outcome === "missing" || expected.outcome === "gave_up" ? "warn" : "log"](JSON.stringify(report));
    return Response.json(report);
  } catch (error) {
    report.error = [error.message, error.cause?.code].filter(Boolean).join(" ");
    console.error(JSON.stringify(report));
    return Response.json(report, { status: 502 });
  }
}
