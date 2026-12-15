"use client";

import { type ReactNode, useActionState } from "react";

export type FormState = { error: string | null; note: string | null };

/** A form bound to a server action, with its error or note shown underneath. */
export function ActionForm({
  action,
  children,
  className,
  label,
}: {
  action: (prev: FormState, formData: FormData) => Promise<FormState>;
  children: ReactNode;
  className?: string;
  label?: string;
}) {
  const [state, formAction, pending] = useActionState<FormState, FormData>(action, {
    error: null,
    note: null,
  });
  return (
    <form action={formAction} aria-label={label} className="space-y-1">
      <fieldset disabled={pending} className={className ?? "flex flex-wrap items-center gap-2"}>
        {children}
      </fieldset>
      {state.error && (
        <p role="alert" className="text-xs text-down">
          ▼ {state.error}
        </p>
      )}
      {state.note && (
        <p role="status" className="text-xs text-muted">
          {state.note}
        </p>
      )}
    </form>
  );
}
