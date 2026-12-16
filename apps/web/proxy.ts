import { type NextRequest, NextResponse } from "next/server";

import { allowedHosts, hostAllowed } from "@/lib/hosts";

/** Refuse any request whose Host is not a local name (lib/hosts.ts explains why). Runs
 * before every route, static files included. */
export function proxy(request: NextRequest) {
  if (hostAllowed(request.headers.get("host"), allowedHosts(process.env.WEB_ALLOWED_HOSTS))) {
    return NextResponse.next();
  }
  return new NextResponse("Host not allowed. Open the app at http://localhost:3000.", {
    status: 403,
    headers: { "content-type": "text/plain; charset=utf-8" },
  });
}
