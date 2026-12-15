"use server";

import { refresh } from "next/cache";

import { apiSend } from "@/lib/api";
import { isValidIsin } from "@/lib/isin";

export type ActionState = { error: string | null; note: string | null };

/** Queue a council run for one stock (POST /runs/queue). The worker runs it on the
 * standard API within a minute; with the kill switch on it waits in the queue. */
export async function rerunAction(_prev: ActionState, formData: FormData): Promise<ActionState> {
  const isin = String(formData.get("isin") ?? "")
    .trim()
    .toUpperCase();
  if (!isValidIsin(isin)) return { error: `${isin || "That"} is not a valid ISIN.`, note: null };
  const reason = String(formData.get("reason") ?? "").trim().slice(0, 200) || null;
  const res = await apiSend<{ note: string }>("POST", "/runs/queue", { isin, reason });
  if (!res.ok) return { error: res.detail, note: null };
  refresh();
  return { error: null, note: res.data.note };
}

/** Add a stock to the watchlist, or take it off (PUT or DELETE /watchlist/{isin}). */
export async function watchlistAction(_prev: ActionState, formData: FormData): Promise<ActionState> {
  const isin = String(formData.get("isin") ?? "")
    .trim()
    .toUpperCase();
  if (!isValidIsin(isin)) return { error: "Not a valid ISIN.", note: null };
  const remove = formData.get("op") === "remove";
  const res = remove
    ? await apiSend<null>("DELETE", `/watchlist/${isin}`)
    : await apiSend<unknown>("PUT", `/watchlist/${isin}`, {});
  if (!res.ok) return { error: res.detail, note: null };
  refresh();
  return {
    error: null,
    note: remove ? "Off the watchlist." : "On the watchlist: it goes to the council every night.",
  };
}
