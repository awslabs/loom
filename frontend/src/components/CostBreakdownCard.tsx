import { useCallback, useEffect, useMemo, useState } from "react";
import { Card } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { MultiSelect } from "@/components/ui/multi-select";
import { Table, TableBody, TableCell, TableHeader, TableRow } from "@/components/ui/table";
import { SortableTableHead, sortRows } from "@/components/SortableTableHead";
import type { SortDirection } from "@/components/SortableCardGrid";
import { fetchCostBreakdown } from "@/api/costs";
import type { CostBreakdownDimension, CostBreakdownResponse, CostBreakdownRow } from "@/api/types";
import {
  DIMENSION_LABELS,
  EMPTY_FILTERS,
  UNATTRIBUTED_USER,
  breakdownCsv,
  buildBreakdownRequest,
  formatCost,
  formatTokens,
  hasFilters,
  parseSavedFilters,
  pruneFilters,
  type BreakdownFilters,
} from "@/lib/costBreakdown";
import { Download, Loader2, X } from "lucide-react";

const STORAGE_KEY = "loom:costBreakdown";
const DIMENSIONS = Object.keys(DIMENSION_LABELS) as CostBreakdownDimension[];

const SORT_GETTERS: Record<string, (r: CostBreakdownRow) => string | number> = {
  label: (r) => r.label,
  invocations: (r) => r.total_invocations,
  tokens: (r) => r.total_input_tokens + r.total_output_tokens + r.total_cache_read_input_tokens + r.total_cache_write_input_tokens,
  model: (r) => r.model_cost,
  runtime: (r) => r.runtime_cost,
  memory: (r) => r.memory_cost,
  total: (r) => r.total_cost,
  avg: (r) => r.avg_cost_per_invocation,
};

function loadSaved(): { dimension: CostBreakdownDimension; filters: BreakdownFilters } {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    const parsed = raw ? (JSON.parse(raw) as { dimension?: unknown; filters?: unknown }) : {};
    const dimension = DIMENSIONS.includes(parsed.dimension as CostBreakdownDimension)
      ? (parsed.dimension as CostBreakdownDimension)
      : "user";
    return { dimension, filters: parseSavedFilters(parsed.filters ? JSON.stringify(parsed.filters) : null) };
  } catch {
    return { dimension: "user", filters: EMPTY_FILTERS };
  }
}

function downloadCsv(name: string, text: string): void {
  const url = URL.createObjectURL(new Blob([text], { type: "text/csv;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  link.click();
  URL.revokeObjectURL(url);
}

function tokenSummary(r: CostBreakdownRow): string {
  const cached = r.total_cache_read_input_tokens + r.total_cache_write_input_tokens;
  return `${formatTokens(r.total_input_tokens)} in · ${formatTokens(r.total_output_tokens)} out${cached ? ` · ${formatTokens(cached)} cached` : ""}`;
}

interface CostBreakdownCardProps {
  days: number;
  /**
   * Changes whenever the dashboard reloads. The dashboard refreshes idle
   * costs as it loads, so the breakdown waits for it and reloads after.
   */
  refreshKey: unknown;
  /** The dashboard's loom:group narrowing, if any: the breakdown is held to it too. */
  groupRestriction?: string;
}

/** Cost by agent, user, IdP group, agent group or day, with combinable filters (issue #21). */
export function CostBreakdownCard({ days, refreshKey, groupRestriction }: CostBreakdownCardProps) {
  const saved = useMemo(loadSaved, []);
  const [dimension, setDimension] = useState<CostBreakdownDimension>(saved.dimension);
  const [filters, setFilters] = useState<BreakdownFilters>(saved.filters);
  const [data, setData] = useState<CostBreakdownResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [sortCol, setSortCol] = useState<string | null>("total");
  const [sortDir, setSortDir] = useState<SortDirection>("desc");

  useEffect(() => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ dimension, filters }));
  }, [dimension, filters]);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const request = buildBreakdownRequest(dimension, days, filters);
      if (groupRestriction) request.agentGroups = [groupRestriction];
      const result = await fetchCostBreakdown(request);
      setData(result);
      setError(null);
      setFilters((current) => pruneFilters(current, result.facets));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load the cost breakdown");
    } finally {
      setLoading(false);
    }
  }, [dimension, days, filters, groupRestriction]);

  useEffect(() => { void load(); }, [load, refreshKey]);

  const handleSort = (col: string) => {
    if (sortCol === col) setSortDir((d) => (d === "asc" ? "desc" : "asc"));
    else { setSortCol(col); setSortDir(col === "label" ? "asc" : "desc"); }
  };

  const facets = data?.facets;
  const agentNames = new Map((facets?.agents ?? []).map((a) => [a.id, a.name]));
  const agentIdsByName = new Map((facets?.agents ?? []).map((a) => [a.name, a.id]));
  const rows = data ? sortRows(data.rows, sortCol, sortDir, SORT_GETTERS) : [];

  const allFilterControls: { label: string; values: string[]; options: string[]; onChange: (v: string[]) => void }[] = [
    {
      label: "Agents",
      values: filters.agentIds.map((id) => agentNames.get(id)).filter((n): n is string => n !== undefined),
      options: [...agentIdsByName.keys()].sort(),
      onChange: (names) => setFilters((f) => ({ ...f, agentIds: names.map((n) => agentIdsByName.get(n)).filter((id): id is number => id !== undefined) })),
    },
    {
      label: "Users",
      values: filters.users,
      options: [...(facets?.users ?? []), UNATTRIBUTED_USER],
      onChange: (users) => setFilters((f) => ({ ...f, users })),
    },
    {
      label: "IdP groups",
      values: filters.idpGroups,
      options: facets?.idp_groups ?? [],
      onChange: (idpGroups) => setFilters((f) => ({ ...f, idpGroups })),
    },
    {
      label: "Agent groups",
      values: filters.agentGroups,
      options: facets?.agent_groups ?? [],
      onChange: (agentGroups) => setFilters((f) => ({ ...f, agentGroups })),
    },
  ];
  const filterControls = groupRestriction ? allFilterControls.filter((c) => c.label !== "Agent groups") : allFilterControls;

  return (
    <Card className="gap-0 overflow-hidden py-0">
      <div className="flex flex-wrap items-center gap-2.5 border-b px-4 py-3">
        <span className="text-[13.5px] font-semibold">Spend by</span>
        <div className="flex rounded-md border bg-muted p-0.5">
          {DIMENSIONS.map((d) => (
            <button
              key={d}
              type="button"
              onClick={() => { setDimension(d); setSortCol(d === "day" ? "label" : "total"); setSortDir(d === "day" ? "asc" : "desc"); }}
              className={`rounded px-2 py-0.5 text-[11.5px] transition-colors ${dimension === d ? "bg-background font-medium text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
            >
              {DIMENSION_LABELS[d]}
            </button>
          ))}
        </div>
        {loading && <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />}
        <Button
          size="sm"
          variant="outline"
          className="ml-auto h-7 gap-1.5 text-xs"
          disabled={!data || data.rows.length === 0}
          onClick={() => data && downloadCsv(`loom-costs-by-${dimension}-${days === 0 ? "all" : `${days}d`}.csv`, breakdownCsv(dimension, rows))}
        >
          <Download className="h-3.5 w-3.5" />
          Export CSV
        </Button>
      </div>

      <div className="flex flex-wrap items-end gap-3 border-b bg-muted/40 px-4 py-2.5">
        {filterControls.map((c) => (
          <div key={c.label} className="flex flex-col gap-1">
            <span className="font-mono text-[9.5px] tracking-wide text-muted-foreground uppercase">{c.label}</span>
            <MultiSelect values={c.values} options={c.options} onChange={c.onChange} className="w-44" />
          </div>
        ))}
        {hasFilters(filters) && (
          <button
            type="button"
            onClick={() => setFilters(EMPTY_FILTERS)}
            className="mb-1.5 flex items-center gap-1 text-[11.5px] text-muted-foreground hover:text-foreground"
          >
            <X className="h-3 w-3" />
            Clear filters
          </button>
        )}
      </div>

      {data?.rows_overlap && (
        <p className="border-b px-4 py-2 text-[11.5px] text-muted-foreground">
          IdP groups are the user's groups when the session started. A session counts in each of its user's
          groups, so these rows can add up to more than the total.
        </p>
      )}

      {error ? (
        <p className="px-4 py-6 text-sm text-destructive">{error}</p>
      ) : !data ? (
        <p className="px-4 py-6 text-sm text-muted-foreground">Loading…</p>
      ) : data.rows.length === 0 ? (
        <p className="px-4 py-6 text-sm text-muted-foreground">No invocations match these filters in this period.</p>
      ) : (
        <Table>
          <TableHeader>
            <TableRow className="bg-muted hover:bg-muted">
              <SortableTableHead column="label" activeColumn={sortCol} direction={sortDir} onSort={handleSort}>{DIMENSION_LABELS[dimension]}</SortableTableHead>
              <SortableTableHead column="invocations" activeColumn={sortCol} direction={sortDir} onSort={handleSort} className="text-right">Invokes</SortableTableHead>
              <SortableTableHead column="tokens" activeColumn={sortCol} direction={sortDir} onSort={handleSort}>Tokens</SortableTableHead>
              <SortableTableHead column="model" activeColumn={sortCol} direction={sortDir} onSort={handleSort} className="text-right">Model</SortableTableHead>
              <SortableTableHead column="runtime" activeColumn={sortCol} direction={sortDir} onSort={handleSort} className="text-right">Runtime</SortableTableHead>
              <SortableTableHead column="memory" activeColumn={sortCol} direction={sortDir} onSort={handleSort} className="text-right">Memory</SortableTableHead>
              <SortableTableHead column="avg" activeColumn={sortCol} direction={sortDir} onSort={handleSort} className="text-right">Per invoke</SortableTableHead>
              <SortableTableHead column="total" activeColumn={sortCol} direction={sortDir} onSort={handleSort} className="text-right">Total</SortableTableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {rows.map((r) => (
              <TableRow key={`${dimension}:${r.key}`}>
                <TableCell className={`font-mono text-[12.5px] ${r.key === "" || r.key === "__other__" ? "italic text-muted-foreground" : ""}`}>{r.label}</TableCell>
                <TableCell className="text-right font-mono text-xs tabular-nums">{r.total_invocations}</TableCell>
                <TableCell className="font-mono text-[11.5px] text-muted-foreground">{tokenSummary(r)}</TableCell>
                <TableCell className="text-right font-mono text-[11.5px] tabular-nums">{formatCost(r.model_cost)}</TableCell>
                <TableCell className="text-right font-mono text-[11.5px] tabular-nums">{formatCost(r.runtime_cost)}</TableCell>
                <TableCell className="text-right font-mono text-[11.5px] tabular-nums">{formatCost(r.memory_cost)}</TableCell>
                <TableCell className="text-right font-mono text-[11.5px] text-muted-foreground tabular-nums">{formatCost(r.avg_cost_per_invocation)}</TableCell>
                <TableCell className="text-right font-mono text-[12.5px] font-semibold tabular-nums">{formatCost(r.total_cost)}</TableCell>
              </TableRow>
            ))}
            <TableRow className="bg-muted font-medium hover:bg-muted">
              <TableCell className="text-[12.5px] font-semibold">Total{hasFilters(filters) ? " (filtered)" : ""}</TableCell>
              <TableCell className="text-right font-mono text-xs tabular-nums">{data.totals.total_invocations}</TableCell>
              <TableCell className="font-mono text-[11.5px] text-muted-foreground">{tokenSummary({ ...data.totals, key: "", label: "" })}</TableCell>
              <TableCell className="text-right font-mono text-[11.5px] tabular-nums">{formatCost(data.totals.model_cost)}</TableCell>
              <TableCell className="text-right font-mono text-[11.5px] tabular-nums">{formatCost(data.totals.runtime_cost)}</TableCell>
              <TableCell className="text-right font-mono text-[11.5px] tabular-nums">{formatCost(data.totals.memory_cost)}</TableCell>
              <TableCell className="text-right font-mono text-[11.5px] text-muted-foreground tabular-nums">{formatCost(data.totals.avg_cost_per_invocation)}</TableCell>
              <TableCell className="text-right font-mono text-sm font-semibold tabular-nums">{formatCost(data.totals.total_cost)}</TableCell>
            </TableRow>
          </TableBody>
        </Table>
      )}
    </Card>
  );
}
