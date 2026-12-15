"use server";

import { refresh } from "next/cache";

import { apiSend } from "@/lib/api";
import { CAP_FIELDS, parseCap } from "@/lib/runs";

export type SettingsState = { error: string | null; note: string | null };

function reasonOf(formData: FormData): string | null {
  return String(formData.get("reason") ?? "").trim().slice(0, 200) || null;
}

export async function killSwitchAction(
  _prev: SettingsState,
  formData: FormData,
): Promise<SettingsState> {
  const on = formData.get("on") === "true";
  const res = await apiSend("PUT", "/settings/kill-switch", { on, reason: reasonOf(formData) });
  if (!res.ok) return { error: res.detail, note: null };
  refresh();
  return {
    error: null,
    note: on
      ? "Kill switch on. No new LLM call starts; runs in progress abort at their next call."
      : "Kill switch off.",
  };
}

export async function capsAction(_prev: SettingsState, formData: FormData): Promise<SettingsState> {
  const body: Record<string, number | string | null> = { reason: reasonOf(formData) };
  for (const [field, label] of CAP_FIELDS) {
    const value = parseCap(formData.get(field));
    if (value === "invalid") {
      return { error: `${label}: enter dollars, e.g. 12.50, or leave it empty.`, note: null };
    }
    body[field] = value;
  }
  const res = await apiSend("PUT", "/settings/caps", body);
  if (!res.ok) return { error: res.detail, note: null };
  refresh();
  return { error: null, note: "Caps saved. An empty box means the .env cap applies." };
}

export async function nightlyAction(
  _prev: SettingsState,
  formData: FormData,
): Promise<SettingsState> {
  const enabled = formData.get("enabled") === "true";
  const res = await apiSend("PUT", "/settings/nightly", { enabled, reason: reasonOf(formData) });
  if (!res.ok) return { error: res.detail, note: null };
  refresh();
  return { error: null, note: enabled ? "Nightly run on." : "Nightly run paused." };
}
