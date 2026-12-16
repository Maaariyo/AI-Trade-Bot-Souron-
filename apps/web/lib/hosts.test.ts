import { describe, expect, it } from "vitest";

import { DEFAULT_ALLOWED_HOSTS, allowedHosts, hostAllowed, hostName } from "./hosts";

describe("host allowlist", () => {
  it("strips the port and lowercases", () => {
    expect(hostName("LocalHost:3000")).toBe("localhost");
    expect(hostName("127.0.0.1")).toBe("127.0.0.1");
    expect(hostName("[::1]:3000")).toBe("[::1]");
    expect(hostName("[::1")).toBeNull();
    expect(hostName("")).toBeNull();
    expect(hostName(null)).toBeNull();
  });

  it("allows local names and refuses a rebinding page's domain", () => {
    const allowed = allowedHosts(undefined);
    expect(allowed).toEqual(DEFAULT_ALLOWED_HOSTS);
    expect(hostAllowed("localhost:3000", allowed)).toBe(true);
    expect(hostAllowed("[::1]:3000", allowed)).toBe(true);
    expect(hostAllowed("evil.example", allowed)).toBe(false);
    expect(hostAllowed("localhost.evil.example", allowed)).toBe(false);
    expect(hostAllowed(null, allowed)).toBe(false);
  });

  it("reads WEB_ALLOWED_HOSTS", () => {
    expect(allowedHosts(" box.lan , LOCALHOST,")).toEqual(["box.lan", "localhost"]);
    expect(allowedHosts(" , ")).toEqual(DEFAULT_ALLOWED_HOSTS);
    expect(hostAllowed("box.lan:3000", allowedHosts("box.lan"))).toBe(true);
  });
});
