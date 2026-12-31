// Vercel(apps/control)의 다운로드 요청을 공개 포트가 없는 NAS 수집기로 전달합니다. 토큰은 수집기가 검사합니다.
export const dynamic = "force-dynamic";
const LIMIT = 256 * 1024;
async function forward(request: Request) {
  const target = process.env.COLLECTOR_URL;
  const authorization = request.headers.get("authorization");
  if (!target) return new Response(null, { status: 404 });
  if (!authorization) return new Response(null, { status: 401 });
  if (Number(request.headers.get("content-length") ?? 0) > LIMIT)
    return new Response(null, { status: 413 });
  const body = request.method === "POST" ? await request.arrayBuffer() : undefined;
  if (body && body.byteLength > LIMIT) return new Response(null, { status: 413 });
  try {
    const reply = await fetch(target, {
      method: request.method,
      headers: { authorization, "content-type": "application/json" },
      body,
      cache: "no-store",
      signal: AbortSignal.timeout(12_000),
    });
    return new Response(await reply.arrayBuffer(), {
      status: reply.status,
      headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
    });
  } catch {
    return Response.json({ error: "collector_unavailable" }, { status: 503 });
  }
}
export { forward as GET, forward as POST };
