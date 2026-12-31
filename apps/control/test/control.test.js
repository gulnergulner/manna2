import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import Ajv from "ajv";
import { decide, matchService } from "../lib/decide.js";
import { parseBroadcasts } from "../lib/youtube.js";

const file = (path) => JSON.parse(readFileSync(new URL(path, import.meta.url)));
const valid = new Ajv({ strict: false }).compile(file("../../../schemas/collect-request.schema.json"));
const at = (text) => Date.parse(`${text.replace(" ", "T")}:00+09:00`);
const HOUR = 3600;
const id = (n) => `video${String(n).padStart(6, "0")}`;
const video = (n, title, ended, now, duration = 55 * 60) => {
  // Same rounding as YouTube: whole hours under a day, then whole days.
  const s = (at(now) - at(ended)) / 1000;
  const unit = s < HOUR ? 60 : s < 24 * HOUR ? HOUR : 24 * HOUR;
  const min = Math.floor(s / unit) * unit;
  return { id: id(n), title, durationSeconds: duration, endedAgo: { min, max: min + unit } };
};
const run = (videos, now, nas = {}) => {
  const result = decide(videos, { published: [], jobs: [], ...nas }, at(now));
  assert.ok(valid(result.request), JSON.stringify(valid.errors));
  return result;
};
const label = (match) => match && `${match.date} ${match.kind}`;

const lockup = (contentId, title, badge, line) => ({
  richItemRenderer: { content: { lockupViewModel: {
    contentId,
    contentImage: { thumbnailViewModel: { overlays: [{ thumbnailBottomOverlayViewModel: { badges: [{ thumbnailBadgeViewModel: { text: badge } }] } }] } },
    metadata: { lockupMetadataViewModel: { title: { content: title }, metadata: { contentMetadataViewModel: { metadataRows: [{ metadataParts: [{ text: { content: "조회수 114회" } }, { text: { content: line } }] }] } } } },
  } } },
});
const page = (items) => `<script>var ytInitialData = ${JSON.stringify({ contents: items })};</script>`;

test("broadcasts are extracted from the channel page", () => {
  const list = parseBroadcasts(page([
    lockup("jW6_-ij-Es4", "26.12.31 (목) 새벽기도회", "58:54", "스트리밍 시간: 2시간 전"),
    lockup("ht9mhrL6dA0", "주일3부예배", "1:33:18", "스트리밍 시간: 3일 전"),
    lockup("aaaaaaaaaaa", "방송 중", "라이브", "120명 시청 중"),
    lockup("bbbbbbbbbbb", "예정", "예정", "예정일: 26. 12. 31. 오후 8:40"),
  ]));
  assert.deepEqual(list.map((v) => [v.durationSeconds, v.endedAgo]), [
    [3534, { min: 7200, max: 10800 }], [5598, { min: 259200, max: 345600 }], [null, null], [null, null],
  ]);
  assert.throws(() => parseBroadcasts("<html>consent</html>"), /youtube_page_unreadable/);
  assert.throws(() => parseBroadcasts(page([])), /youtube_list_empty/);
});

test("fresh broadcasts are matched by time even when the title is wrong", () => {
  // Real case: the 2026-11-16 evening broadcast was titled as a dawn service.
  assert.equal(label(matchService(video(1, "26.11.16 (월) 새벽기도회", "2026-11-16 21:35", "2026-11-16 22:30"), at("2026-11-16 22:30"))), "2026-11-16 evening");
  // Real case: Thursday's dawn broadcast carried Wednesday's date.
  assert.equal(label(matchService(video(1, "26.12.16(목) 새벽기도회", "2026-12-17 05:40", "2026-12-17 07:30"), at("2026-12-17 07:30"))), "2026-12-17 dawn");
});

test("older broadcasts need a matching title; morning specials are not evenings", () => {
  const now = "2026-12-31 08:30";
  const match = (title, ended, duration) => label(matchService(video(1, title, ended, now, duration), at(now)));
  assert.equal(match("26.12.25 (금) 성탄절 감사 예배 2부", "2026-12-25 12:40", 5613), null);
  assert.equal(match("26.12.25 (금) 금요성령집회", "2026-12-25 22:50", 7402), "2026-12-25 evening");
  assert.equal(match("26.12.29 (화) 매일영성집회", "2026-12-29 21:40"), "2026-12-29 evening");
  assert.equal(match("26.12.27 (주일) 주일3부예배", "2026-12-27 12:50", 5598), "2026-12-27 sunday");
});

test("the start time confirmed by the NAS overrides the title", () => {
  const now = "2026-11-19 07:30";
  const wrong = video(1, "26.11.16 (월) 새벽기도회", "2026-11-16 21:35", now);
  assert.equal(label(matchService(wrong, at(now))), "2026-11-16 dawn");
  const { request } = run([wrong], now, { jobs: [{ id: id(1), state: "failed", attempts: 1, code: "unexpected_start_time", startedAt: "2026-11-16T20:30:32+09:00" }] });
  assert.equal(request.items[0].serviceKind, "evening");
});

test("Friday night: only the missing broadcast is requested", () => {
  const now = "2026-11-21 00:30";
  const videos = [video(1, "26.11.20(금) 금요성령집회", "2026-11-20 22:54", now, 8202), video(2, "26.11.20(금) 새벽기도회", "2026-11-20 05:35", now)];
  const { request, expected } = run(videos, now, { published: [id(2)] });
  assert.deepEqual(request.items.map((i) => [i.url.slice(-11), i.serviceKind, i.startsBetween]), [[id(1), "evening", ["2026-11-20T08:00:00.000Z", "2026-11-20T15:00:00.000Z"]]]);
  assert.deepEqual([expected.outcome, request.status], ["requested", { serviceDate: "2026-11-20", state: "waiting" }]);
  const done = run(videos, now, { published: [id(1), id(2)] });
  assert.deepEqual([done.request.items.length, done.request.status.state], [0, "ready"]);
});

test("a missing service, a broadcast in progress and repeated failures are told apart", () => {
  const now = "2026-11-20 06:30";
  assert.equal(run([], now).expected.outcome, "missing");
  const live = { id: id(1), title: "26.11.20(금) 새벽기도회", durationSeconds: null, endedAgo: null };
  assert.equal(run([live], now).decisions[0].result, "not_ended");
  const ended = video(1, "26.11.20(금) 새벽기도회", "2026-11-20 05:40", now);
  const job = (state, attempts) => run([ended], now, { jobs: [{ id: id(1), state, attempts }] });
  assert.equal(job("working", 1).expected.outcome, "in_progress");
  assert.equal(job("failed", 5).expected.outcome, "requested");
  assert.deepEqual([job("failed", 6).expected.outcome, job("failed", 6).request.status.state], ["gave_up", "failed"]);
});

test("recent omissions are requested newest first, old ones are left alone", () => {
  const now = "2026-12-31 08:30";
  const { request, decisions } = run([video(1, "26.12.23 (수) 매일영성집회", "2026-12-23 21:40", now), video(2, "26.12.28 (월) 매일영성집회", "2026-12-28 21:30", now), video(3, "26.12.30 (수) 매일영성집회", "2026-12-30 21:35", now)], now);
  assert.deepEqual(request.items.map((i) => i.url.slice(-11)), [id(3), id(2)]);
  assert.equal(decisions[0].result, "too_old");
});

test("cron slots cover every service twice and suit the Hobby plan", () => {
  const { crons } = file("../vercel.json");
  const seen = {};
  for (const { schedule } of crons) {
    const [minute, hour, , , days] = schedule.split(" ");
    const [first, last = first] = days.split("-").map(Number);
    for (let day = first; day <= last; day++) {
      const now = Date.UTC(2026, 10, 15 + day, Number(hour), Number(minute));
      const { serviceDate, serviceKind } = decide([], { published: [], jobs: [] }, now).expected;
      (seen[`${serviceDate} ${serviceKind}`] ??= []).push(new Date(now + 9 * HOUR * 1000).toISOString().slice(11, 16));
    }
  }
  assert.equal(Object.keys(seen).length, 11);
  assert.ok(Object.values(seen).every((times) => times.length === 2));
  assert.deepEqual(seen["2026-11-20 evening"], ["00:30", "01:30"]);
});

test("the endpoint needs the secret, asks the NAS and reports failures", async (t) => {
  const { GET } = await import("../api/check.js");
  const call = (secret, query = "") => GET(new Request(`https://x/api/check${query}`, { headers: { authorization: `Bearer ${secret}` } }));
  delete process.env.CRON_SECRET;
  assert.equal((await call("undefined")).status, 401);
  Object.assign(process.env, { CRON_SECRET: "c".repeat(32), COLLECTOR_TOKEN: "n".repeat(40), NAS_COLLECTOR_URL: "https://nas.example/api/collector" });
  assert.equal((await call("wrong")).status, 401);
  const sent = [];
  let nasStatus = 200;
  t.mock.method(console, "log", () => {});
  t.mock.method(console, "warn", () => {});
  t.mock.method(console, "error", () => {});
  t.mock.method(globalThis, "fetch", async (url, init) => {
    if (String(url).startsWith("https://www.youtube.com/"))
      return new Response(page([lockup("jW6_-ij-Es4", "새벽기도회", "58:54", "스트리밍 시간: 2시간 전")]));
    assert.equal(init.headers.authorization, `Bearer ${"n".repeat(40)}`);
    sent.push(init.method);
    return Response.json(init.method === "GET" ? { published: [], jobs: [], worker: {} } : { accepted: 1 }, { status: nasStatus });
  });
  assert.equal((await call("c".repeat(32))).status, 200);
  assert.equal((await call("c".repeat(32), "?dry=1")).status, 200);
  assert.deepEqual(sent, ["GET", "POST", "GET"]);
  nasStatus = 503;
  const failed = await call("c".repeat(32));
  assert.equal(failed.status, 502);
  assert.match((await failed.json()).error, /nas_http_503/);
});
