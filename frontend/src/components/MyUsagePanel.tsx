import { useCallback, useEffect, useState } from "react";
import { fetchCostBreakdown } from "@/api/costs";
import type { CostBreakdownDimension, CostBreakdownResponse } from "@/api/types";
import { DIMENSION_LABELS, SELF_DIMENSIONS, formatCost, formatTokens } from "@/lib/costBreakdown";
import { BarChart3, RefreshCw, X } from "lucide-react";

const RANGES = [7, 30, 90] as const;

/**
 * The signed-in user's own usage and estimated cost, by agent or by day (issue #21).
 * ``asUser`` is set when an admin views the app as another user: an admin's
 * costs:read would otherwise return everyone's usage, so filter to that user.
 */
export function MyUsagePanel({ onClose, asUser }: { onClose: () => void; asUser?: string | null }) {
  const [days, setDays] = useState<number>(30);
  const [dimension, setDimension] = useState<CostBreakdownDimension>("agent");
  const [data, setData] = useState<CostBreakdownResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setData(await fetchCostBreakdown({ dimension, days, users: asUser ? [asUser] : [] }));
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load your usage");
    } finally {
      setLoading(false);
    }
  }, [dimension, days, asUser]);

  useEffect(() => { void load(); }, [load]);

  const totals = data?.totals;
  return (
    <div className="w-80 border-l bg-card flex flex-col h-full shrink-0">
      <div className="p-4 border-b flex items-center justify-between shrink-0">
        <div className="flex items-center gap-2">
          <BarChart3 className="h-4 w-4" />
          <span className="font-medium text-sm">{asUser ? `Usage · ${asUser}` : "My usage"}</span>
        </div>
        <div className="flex items-center gap-1">
          <button
            onClick={() => void load()}
            disabled={loading}
            className="text-muted-foreground hover:text-foreground transition-colors disabled:opacity-50"
            title="Refresh usage"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
          </button>
          <button onClick={onClose} className="text-muted-foreground hover:text-foreground transition-colors" title="Close">
            <X className="h-4 w-4" />
          </button>
        </div>
      </div>

      <div className="flex items-center justify-between gap-2 border-b px-4 py-2.5 shrink-0">
        <div className="flex rounded-md border bg-muted p-0.5">
          {RANGES.map((r) => (
            <button
              key={r}
              type="button"
              onClick={() => setDays(r)}
              className={`rounded px-2 py-0.5 text-[11px] ${days === r ? "bg-background font-medium shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
            >
              {r}d
            </button>
          ))}
        </div>
        <div className="flex rounded-md border bg-muted p-0.5">
          {SELF_DIMENSIONS.map((d) => (
            <button
              key={d}
              type="button"
              onClick={() => setDimension(d)}
              className={`rounded px-2 py-0.5 text-[11px] ${dimension === d ? "bg-background font-medium shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
            >
              {DIMENSION_LABELS[d]}
            </button>
          ))}
        </div>
      </div>

      <div className="flex-1 overflow-y-auto p-4 space-y-4">
        {error && <p className="text-xs text-destructive">{error}</p>}
        {totals && (
          <div className="space-y-1">
            <span className="font-mono text-[9.5px] tracking-wide text-muted-foreground uppercase">Estimated spend · last {days} days</span>
            <div className="font-mono text-2xl font-semibold tabular-nums">{formatCost(totals.total_cost)}</div>
            <div className="text-[11.5px] text-muted-foreground">
              {totals.total_invocations} invocation{totals.total_invocations === 1 ? "" : "s"} ·{" "}
              {formatTokens(totals.total_input_tokens + totals.total_output_tokens + totals.total_cache_read_input_tokens + totals.total_cache_write_input_tokens)} tokens
            </div>
          </div>
        )}
        {data && data.rows.length === 0 && <p className="text-xs text-muted-foreground">No usage in this period.</p>}
        {data && data.rows.length > 0 && (
          <ul className="divide-y rounded-md border">
            {data.rows.map((r) => (
              <li key={r.key} className="flex items-center justify-between gap-2 px-3 py-2">
                <div className="min-w-0">
                  <div className="truncate font-mono text-[12px]">{r.label}</div>
                  <div className="text-[10.5px] text-muted-foreground">{r.total_invocations} invocation{r.total_invocations === 1 ? "" : "s"}</div>
                </div>
                <span className="shrink-0 font-mono text-[12px] font-semibold tabular-nums">{formatCost(r.total_cost)}</span>
              </li>
            ))}
          </ul>
        )}
        <p className="text-[10.5px] text-muted-foreground">
          Estimates: model tokens at list price, plus runtime and memory time. They aren't a bill.
        </p>
      </div>
    </div>
  );
}
