// The web app answers only to local host names. It has no login and listens on
// 127.0.0.1 only; this stops a page you visit from reaching it through DNS rebinding
// (its own domain re-pointed at 127.0.0.1), which would otherwise pass the same-origin
// checks that guard server actions.

export const DEFAULT_ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]"];

/** The host name without its port, lowercased: "LocalHost:3000" -> "localhost". */
export function hostName(host: string | null | undefined): string | null {
  if (!host) return null;
  const h = host.trim().toLowerCase();
  if (h.startsWith("[")) {
    const end = h.indexOf("]");
    return end > 0 ? h.slice(0, end + 1) : null;
  }
  const colon = h.indexOf(":");
  return colon >= 0 ? h.slice(0, colon) : h;
}

/** WEB_ALLOWED_HOSTS as a comma-separated list, or the local defaults. */
export function allowedHosts(env: string | undefined): string[] {
  const list = (env ?? "")
    .split(",")
    .map((h) => h.trim().toLowerCase())
    .filter(Boolean);
  return list.length ? list : DEFAULT_ALLOWED_HOSTS;
}

export function hostAllowed(host: string | null | undefined, allowed: string[]): boolean {
  const name = hostName(host);
  return name !== null && allowed.includes(name);
}
