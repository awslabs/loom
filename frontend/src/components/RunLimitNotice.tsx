import { Gauge } from "lucide-react";
import type { RunLimits, SSELimitReached } from "@/api/types";
import { limitReachedMessage } from "@/lib/runLimits";

/** Inline chat notice: a run limit ended the agent's loop (issue #97). */
export function LimitReachedNotice({ event, limits }: { event: SSELimitReached; limits?: RunLimits }) {
  return (
    <div
      className="my-1 flex items-center gap-1.5 rounded-md border border-warning/40 bg-warning-bg px-2 py-1 text-[11.5px] text-warning"
      title={event.stop_reason}
    >
      <Gauge className="h-3.5 w-3.5 shrink-0" />
      <span className="font-medium">{limitReachedMessage(event.limit, limits)}</span>
    </div>
  );
}
