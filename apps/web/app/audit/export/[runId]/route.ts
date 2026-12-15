// Streams one run's full audit export from the API as a JSON download. The API is
// internal (API_URL), so the browser downloads through this route.

import { API_URL } from "@/lib/api";

export async function GET(_req: Request, ctx: RouteContext<"/audit/export/[runId]">) {
  const { runId } = await ctx.params;
  if (!/^\d{1,12}$/.test(runId)) return new Response("Bad run id", { status: 400 });
  let res: Response;
  try {
    res = await fetch(`${API_URL}/audit/runs/${runId}/export`, {
      cache: "no-store",
      signal: AbortSignal.timeout(30000),
    });
  } catch {
    return new Response("The API is unreachable", { status: 502 });
  }
  if (!res.ok) return new Response(await res.text(), { status: res.status });
  return new Response(res.body, {
    headers: {
      "content-type": "application/json",
      "content-disposition": `attachment; filename="council-run-${runId}.json"`,
    },
  });
}
