/** Helpers for the cost breakdown (issue #21): query building, filters, CSV. */
import type { CostBreakdownDimension, CostBreakdownFacets, CostBreakdownRow } from "@/api/types";

export const DIMENSION_LABELS: Record<CostBreakdownDimension, string> = {
  agent: "Agent",
  user: "User",
  idp_group: "IdP group",
  agent_group: "Agent group",
  day: "Day",
};

/** Dimensions a caller without costs:read can use (their own usage only). */
export const SELF_DIMENSIONS: CostBreakdownDimension[] = ["agent", "day"];

/** The "Unattributed" choice in the user filter; the API reads "" as no user. */
export const UNATTRIBUTED_USER = "Unattributed";

export interface BreakdownFilters {
  agentIds: number[];
  users: string[];
  idpGroups: string[];
  agentGroups: string[];
}

export const EMPTY_FILTERS: BreakdownFilters = { agentIds: [], users: [], idpGroups: [], agentGroups: [] };

export interface BreakdownRequest {
  dimension: CostBreakdownDimension;
  days: number;
  agentIds?: number[];
  users?: string[];
  idpGroups?: string[];
  agentGroups?: string[];
}

/** Query string for GET /api/dashboard/costs/breakdown. */
export function breakdownQuery(request: BreakdownRequest): string {
  const params = new URLSearchParams({ dimension: request.dimension, days: String(request.days) });
  for (const id of request.agentIds ?? []) params.append("agent_id", String(id));
  for (const u of request.users ?? []) params.append("user_id", u === UNATTRIBUTED_USER ? "" : u);
  for (const g of request.idpGroups ?? []) params.append("idp_group", g);
  for (const g of request.agentGroups ?? []) params.append("agent_group", g);
  return params.toString();
}

export function buildBreakdownRequest(
  dimension: CostBreakdownDimension,
  days: number,
  filters: BreakdownFilters,
): BreakdownRequest {
  return {
    dimension,
    days,
    agentIds: filters.agentIds,
    users: filters.users,
    idpGroups: filters.idpGroups,
    agentGroups: filters.agentGroups,
  };
}

/**
 * Drop selections that are no longer offered (a deleted agent, a user with
 * no usage left in range), so a filter can't stay active while invisible.
 * Returns the same object when nothing changed.
 */
export function pruneFilters(filters: BreakdownFilters, facets: CostBreakdownFacets): BreakdownFilters {
  const agents = new Set(facets.agents.map((a) => a.id));
  const users = new Set([...(facets.users ?? []), UNATTRIBUTED_USER]);
  const idp = new Set(facets.idp_groups ?? []);
  const agentGroups = new Set(facets.agent_groups ?? []);
  const next: BreakdownFilters = {
    agentIds: filters.agentIds.filter((id) => agents.has(id)),
    users: filters.users.filter((u) => users.has(u)),
    idpGroups: filters.idpGroups.filter((g) => idp.has(g)),
    agentGroups: filters.agentGroups.filter((g) => agentGroups.has(g)),
  };
  const same = (Object.keys(next) as (keyof BreakdownFilters)[]).every((k) => next[k].length === filters[k].length);
  return same ? filters : next;
}

export function hasFilters(filters: BreakdownFilters): boolean {
  return filters.agentIds.length + filters.users.length + filters.idpGroups.length + filters.agentGroups.length > 0;
}

/** Read saved filters, ignoring anything malformed. */
export function parseSavedFilters(raw: string | null): BreakdownFilters {
  if (!raw) return EMPTY_FILTERS;
  try {
    const parsed = JSON.parse(raw) as Partial<Record<keyof BreakdownFilters, unknown>>;
    const list = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);
    const ids = Array.isArray(parsed.agentIds)
      ? parsed.agentIds.filter((x): x is number => Number.isInteger(x))
      : [];
    return {
      agentIds: ids,
      users: list(parsed.users),
      idpGroups: list(parsed.idpGroups),
      agentGroups: list(parsed.agentGroups),
    };
  } catch {
    return EMPTY_FILTERS;
  }
}

const CSV_COLUMNS: [string, (r: CostBreakdownRow) => string | number][] = [
  ["invocations", (r) => r.total_invocations],
  ["input_tokens", (r) => r.total_input_tokens],
  ["output_tokens", (r) => r.total_output_tokens],
  ["cache_read_tokens", (r) => r.total_cache_read_input_tokens],
  ["cache_write_tokens", (r) => r.total_cache_write_input_tokens],
  ["model_cost", (r) => r.model_cost],
  ["runtime_cost", (r) => r.runtime_cost],
  ["memory_cost", (r) => r.memory_cost],
  ["total_cost", (r) => r.total_cost],
  ["cost_per_invocation", (r) => r.avg_cost_per_invocation],
];

/** Quote a CSV field, and defuse values a spreadsheet would run as a formula. */
export function csvField(value: string | number): string {
  let text = String(value);
  if (typeof value === "string" && /^[=+\-@\t\r]/.test(text)) text = `'${text}`;
  return /[",\n\r]/.test(text) || text !== String(value) ? `"${text.replace(/"/g, '""')}"` : text;
}

export function formatCost(cost: number): string {
  if (cost === 0) return "$0.00";
  if (cost < 0.01) return `$${cost.toFixed(6)}`;
  if (cost < 1) return `$${cost.toFixed(4)}`;
  return `$${cost.toFixed(2)}`;
}

export function formatTokens(count: number): string {
  if (count === 0) return "0";
  if (count >= 1_000_000) return `${(count / 1_000_000).toFixed(1)}M`;
  if (count >= 10_000) return `${(count / 1_000).toFixed(1)}K`;
  return count.toLocaleString();
}

/** The breakdown as CSV, one row per table row, costs in US dollars. */
export function breakdownCsv(dimension: CostBreakdownDimension, rows: CostBreakdownRow[]): string {
  const header = [DIMENSION_LABELS[dimension].toLowerCase().replace(/ /g, "_"), ...CSV_COLUMNS.map(([name]) => name)];
  const lines = rows.map((r) => [csvField(r.label), ...CSV_COLUMNS.map(([, get]) => csvField(get(r)))].join(","));
  return [header.join(","), ...lines].join("\n") + "\n";
}
