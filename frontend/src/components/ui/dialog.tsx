import * as D from "@radix-ui/react-dialog";
import { X } from "lucide-react";
import type { ReactNode } from "react";
import { Button } from "./button";

export function ConfirmDialog({
  open, onOpenChange, title, description, children, confirmLabel = "Confirm",
  onConfirm, busy, tone = "primary",
}: {
  open: boolean;
  onOpenChange: (o: boolean) => void;
  title: string;
  description?: ReactNode;
  children?: ReactNode;
  confirmLabel?: string;
  onConfirm: () => void;
  busy?: boolean;
  tone?: "primary" | "danger";
}) {
  return (
    <D.Root open={open} onOpenChange={onOpenChange}>
      <D.Portal>
        <D.Overlay className="fixed inset-0 z-40 bg-black/60" />
        <D.Content className="fixed left-1/2 top-1/2 z-50 w-[calc(100vw-2rem)] max-w-lg -translate-x-1/2 -translate-y-1/2 rounded-lg border border-line-strong bg-panel shadow-2xl focus:outline-none">
          <div className="flex items-start justify-between border-b border-line px-5 py-4">
            <div>
              <D.Title className="text-sm font-semibold text-ink">{title}</D.Title>
              {description ? (
                <D.Description className="mt-1 text-[13px] text-ink-2">{description}</D.Description>
              ) : (
                <D.Description className="sr-only">{title}</D.Description>
              )}
            </div>
            <D.Close asChild>
              <Button variant="ghost" size="icon" aria-label="Close">
                <X className="size-4" />
              </Button>
            </D.Close>
          </div>
          {children ? <div className="max-h-[60vh] overflow-y-auto px-5 py-4">{children}</div> : null}
          <div className="flex justify-end gap-2 border-t border-line px-5 py-3">
            <D.Close asChild>
              <Button variant="outline" size="sm" disabled={busy}>
                Cancel
              </Button>
            </D.Close>
            <Button variant={tone} size="sm" loading={busy} onClick={onConfirm}>
              {confirmLabel}
            </Button>
          </div>
        </D.Content>
      </D.Portal>
    </D.Root>
  );
}
