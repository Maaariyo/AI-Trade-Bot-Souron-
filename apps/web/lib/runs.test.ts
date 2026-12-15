import { describe, expect, it } from "vitest";

import {
  capacityNote,
  duration,
  idParam,
  parseCap,
  shortHash,
  statusText,
  statusTone,
  tokens,
  usd,
} from "./runs";

describe("usd", () => {
  it("shows cents, and four decimals below a cent", () => {
    expect(usd("1.234")).toBe("$1.23");
    expect(usd("0.0045")).toBe("$0.0045");
    expect(usd(0)).toBe("$0.00");
    expect(usd("1234567.5")).toBe("$12,34,567.50");
    expect(usd(-2)).toBe("-$2.00");
    expect(usd(null)).toBe("—");
    expect(usd("abc")).toBe("—");
  });
});

describe("tokens", () => {
  it("uses Indian grouping", () => {
    expect(tokens(123456)).toBe("1,23,456");
  });
});

describe("status", () => {
  it("pairs colour with an arrow", () => {
    expect(statusTone("done")).toBe("up");
    expect(statusTone("BUDGET")).toBe("down");
    expect(statusTone("queued")).toBe("muted");
    expect(statusTone(null)).toBe("muted");
    expect(statusText("completed")).toBe("▲ completed");
    expect(statusText("aborted")).toBe("▼ aborted");
    expect(statusText("running")).toBe("running");
    expect(statusText(undefined)).toBe("—");
  });
});

describe("shortHash and duration", () => {
  it("shortens hashes", () => {
    expect(shortHash("a".repeat(64))).toBe(`${"a".repeat(12)}…`);
    expect(shortHash("abc")).toBe("abc");
  });
  it("reads elapsed time", () => {
    const t = "2026-11-18T17:45:00Z";
    expect(duration(t, "2026-11-18T17:45:42Z")).toBe("42s");
    expect(duration(t, "2026-11-18T17:49:12Z")).toBe("4m 12s");
    expect(duration(t, "2026-11-18T20:05:00Z")).toBe("2h 20m");
    expect(duration(t, null)).toBe("running");
    expect(duration(null, null)).toBe("—");
  });
});

describe("idParam", () => {
  it("accepts positive integers only", () => {
    expect(idParam("42")).toBe(42);
    expect(idParam(["7", "8"])).toBe(7);
    expect(idParam("0")).toBeNull();
    expect(idParam("-1")).toBeNull();
    expect(idParam("1e3")).toBeNull();
    expect(idParam(undefined)).toBeNull();
  });
});

describe("capacityNote", () => {
  const base = {
    enabled: true,
    run_at: "23:15",
    deadline: "06:00",
    top_n: 50,
    max_stocks: 70,
    per_stock_usd: "0.6",
    measured: false,
    room_usd: "22.5",
  };
  it("warns when the daily cap can't cover the list", () => {
    const note = capacityNote({ ...base, capacity: 37 });
    expect(note.ok).toBe(false);
    expect(note.text).toContain("only 37 stocks at $0.60");
    expect(note.text).toContain("pre-launch estimate");
  });
  it("is fine when it can", () => {
    const note = capacityNote({ ...base, capacity: 90, measured: true });
    expect(note.ok).toBe(true);
    expect(note.text).toContain("measured mean");
  });
});

describe("parseCap", () => {
  it("clears on empty and refuses junk", () => {
    expect(parseCap("")).toBeNull();
    expect(parseCap(null)).toBeNull();
    expect(parseCap("12.5")).toBe(12.5);
    expect(parseCap("0")).toBe("invalid");
    expect(parseCap("1.234")).toBe("invalid");
    expect(parseCap("-3")).toBe("invalid");
    expect(parseCap("ten")).toBe("invalid");
  });
});
