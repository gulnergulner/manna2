// 추출한 방송 목록과 NAS의 현황으로 무엇을 요청할지 정하는 순수 함수
import { rules as defaultRules } from "./rules.js";

const KST = 9 * 3_600_000;
const DAY = 86_400_000;
const time = (date, clock) => {
  const [h, m] = clock.split(":").map(Number);
  return Date.parse(date) - KST + (h * 60 + m) * 60_000;
};
const kstDate = (ms) => new Date(ms + KST).toISOString().slice(0, 10);

/** from~to(ms)에 걸친 날짜별 예배 */
function occurrences(from, to, rules) {
  const found = [];
  for (let ms = from - DAY; ms <= to + DAY; ms += DAY) {
    const date = kstDate(ms);
    const day = new Date(date).getUTCDay();
    for (const s of rules.services)
      if (s.days.includes(day))
        found.push({ kind: s.kind, date, day, title: s.title, start: time(date, s.start), end: time(date, s.end), over: time(date, s.over) });
  }
  return found;
}

/**
 * 방송 시각으로 후보를 좁히고, 여럿이면 제목의 종류 → 날짜 → 요일 순으로 가립니다.
 * startedAt은 NAS가 확인해 준 정확한 시작 시각이며, 있으면 제목은 보지 않습니다.
 */
export function matchService(video, now, rules = defaultRules, startedAt = null) {
  if (startedAt) {
    const exact = Date.parse(startedAt);
    return occurrences(exact, exact, rules).find((o) => o.start <= exact && exact < o.end) ?? null;
  }
  const length = (video.durationSeconds ?? 3600) * 1000;
  const slack = 10 * 60_000;
  const from = now - video.endedAgo.max * 1000 - length - slack;
  const to = now - video.endedAgo.min * 1000 - length + slack;
  let list = occurrences(from, to, rules).filter((o) => o.start <= to && from < o.end);
  const [, y, m, d] = /(\d\d)\.\s*(\d{1,2})\.\s*(\d{1,2})/.exec(video.title) ?? [];
  const written = y && `20${y}-${m.padStart(2, "0")}-${d.padStart(2, "0")}`;
  const weekday = "일월화수목금토".indexOf(/\((?:주)?([일월화수목금토])\)/.exec(video.title)?.[1] ?? "?");
  // 시각만으로 확실하면 제목이 달라도 믿고, 아니면 제목의 예배 종류가 맞아야 합니다.
  const certain = list.length === 1 && list[0].start <= from && to < list[0].end;
  if (!certain) list = list.filter((o) => o.title.test(video.title));
  // 제목의 날짜는 틀릴 수 있어, 후보를 모두 없애면 무시합니다.
  for (const hint of [(o) => o.date === written, (o) => o.day === weekday]) {
    if (list.length < 2) break;
    const kept = list.filter(hint);
    if (kept.length) list = kept;
  }
  return list.length === 1 ? list[0] : null;
}

/**
 * @param nas { published: string[], jobs: [{ id, state, attempts, code, startedAt }] }
 */
export function decide(videos, nas, now, rules = defaultRules) {
  const published = new Set(nas.published);
  const jobs = new Map(nas.jobs.map((j) => [j.id, j]));
  const oldest = kstDate(now - rules.lookbackDays * DAY);
  const decisions = [];
  const items = [];
  for (const video of videos) {
    const job = jobs.get(video.id);
    const service = video.endedAgo && matchService(video, now, rules, job?.startedAt);
    const result = !video.endedAgo
      ? "not_ended"
      : published.has(video.id)
        ? "published"
        : !service
          ? "no_service"
          : service.date < oldest
            ? "too_old"
            : job?.state === "queued" || job?.state === "working"
              ? "in_progress"
              : job?.attempts >= rules.maxAttempts
                ? "gave_up"
                : "requested";
    decisions.push({ id: video.id, title: video.title, result, kind: service?.kind, date: service?.date, ...(job?.code && { lastError: job.code }) });
    if (result === "requested")
      items.push({
        url: `https://www.youtube.com/watch?v=${video.id}`,
        serviceKind: service.kind,
        // 실제 시작 시각이 이 범위를 벗어나면 NAS는 게시하지 않고 그 시각을 알려 줍니다.
        startsBetween: [new Date(service.start).toISOString(), new Date(service.end).toISOString()],
        download: rules.download,
        tolerance: rules.tolerance,
      });
  }
  // 최근 예배부터 받습니다.
  items.sort((a, b) => b.startsBetween[0].localeCompare(a.startsBetween[0]));

  // 방금 끝났어야 할 예배가 어떻게 됐는지: 화면 상태와 누락 감지에 씁니다.
  const expected = occurrences(now - 4 * DAY, now, rules)
    .filter((o) => o.over <= now)
    .sort((a, b) => b.over - a.over)[0];
  const results = decisions.filter((d) => d.kind === expected.kind && d.date === expected.date).map((d) => d.result);
  const outcome = ["requested", "in_progress", "gave_up", "published"].find((r) => results.includes(r)) ?? "missing";
  const state = { requested: "waiting", in_progress: "waiting", gave_up: "failed", published: "ready", missing: "empty" }[outcome];
  return {
    expected: { serviceKind: expected.kind, serviceDate: expected.date, outcome },
    decisions,
    request: { status: { serviceDate: expected.date, state }, items },
  };
}
