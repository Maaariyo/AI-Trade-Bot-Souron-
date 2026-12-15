// Re-run and Watchlist on the verdict card (Phase 6). Both go through server actions:
// the browser never talks to the API directly.

import { ActionForm } from "@/components/action-form";

import { rerunAction, watchlistAction } from "../../runs/actions";

const button = "rounded border border-line px-3 py-1 text-sm disabled:opacity-50";

export function CouncilActions({ isin, watched }: { isin: string; watched: boolean }) {
  return (
    <div className="flex flex-wrap items-start gap-2">
      <ActionForm action={rerunAction} label="Re-run the council">
        <input type="hidden" name="isin" value={isin} />
        <input type="hidden" name="reason" value="re-run from the Stock Council page" />
        <button className={button} title="Queues a run on the standard API; the worker starts it within a minute">
          Re-run
        </button>
      </ActionForm>
      <ActionForm action={watchlistAction} label="Watchlist">
        <input type="hidden" name="isin" value={isin} />
        <input type="hidden" name="op" value={watched ? "remove" : "add"} />
        <button className={button} aria-pressed={watched}>
          {watched ? "★ On watchlist" : "☆ Watchlist"}
        </button>
      </ActionForm>
    </div>
  );
}
