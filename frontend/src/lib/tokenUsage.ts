/** Token counts as the backend records them (issue #94). `input_tokens` is the
 * uncached input; prompt-cache reads and writes are counted apart from it. */
export interface TokenCounts {
  input_tokens?: number | null;
  output_tokens?: number | null;
  cache_read_input_tokens?: number | null;
  cache_write_input_tokens?: number | null;
}

/** Every token the model processed: uncached input, output, and cache reads and writes. */
export function totalTokens(usage: TokenCounts | null | undefined): number {
  if (!usage) return 0;
  return (
    (usage.input_tokens ?? 0) +
    (usage.output_tokens ?? 0) +
    (usage.cache_read_input_tokens ?? 0) +
    (usage.cache_write_input_tokens ?? 0)
  );
}

/** "1200 in · 40 out", plus the cache counts when there are any. */
export function tokenBreakdown(usage: TokenCounts): string {
  const parts = [`${usage.input_tokens ?? 0} in`, `${usage.output_tokens ?? 0} out`];
  if (usage.cache_read_input_tokens) parts.push(`${usage.cache_read_input_tokens} cache read`);
  if (usage.cache_write_input_tokens) parts.push(`${usage.cache_write_input_tokens} cache write`);
  return parts.join(" · ");
}

/** Short label for where an invocation's token counts came from. */
export function usageSourceLabel(source: string | null | undefined): string {
  switch (source) {
    case "agent_reported":
    case "harness_reported":
      return "MEASURED";
    case "partially_estimated":
      return "PARTLY ESTIMATED";
    default:
      return "ESTIMATED";
  }
}

export interface UsageTotals {
  input_tokens: number;
  output_tokens: number;
  cache_read_input_tokens: number;
  cache_write_input_tokens: number;
  model_calls: number;
}

/** Sums the token counts (and model calls) of several invocations. */
export function sumUsage(
  items: ReadonlyArray<(TokenCounts & { model_calls?: number | null }) | null | undefined>,
): UsageTotals {
  const totals: UsageTotals = {
    input_tokens: 0,
    output_tokens: 0,
    cache_read_input_tokens: 0,
    cache_write_input_tokens: 0,
    model_calls: 0,
  };
  for (const item of items) {
    if (!item) continue;
    totals.input_tokens += item.input_tokens ?? 0;
    totals.output_tokens += item.output_tokens ?? 0;
    totals.cache_read_input_tokens += item.cache_read_input_tokens ?? 0;
    totals.cache_write_input_tokens += item.cache_write_input_tokens ?? 0;
    totals.model_calls += item.model_calls ?? 0;
  }
  return totals;
}

/** Multi-line breakdown for a tooltip: every count plus where they came from. */
export function usageTooltip(
  usage: TokenCounts & { model_calls?: number | null; usage_source?: string | null },
): string {
  const lines = [
    `Input (uncached): ${usage.input_tokens ?? 0}`,
    `Output: ${usage.output_tokens ?? 0}`,
    `Cache read: ${usage.cache_read_input_tokens ?? 0}`,
    `Cache write: ${usage.cache_write_input_tokens ?? 0}`,
  ];
  if (usage.model_calls) lines.push(`Model calls: ${usage.model_calls}`);
  if (usage.usage_source !== undefined) lines.push(`Source: ${usageSourceLabel(usage.usage_source).toLowerCase()}`);
  return lines.join("\n");
}

/** Label for an invocation's cost card: tokens and runtime come from different
 * places. Token counts are measured by the agent or harness (or estimated);
 * runtime cost is estimated from duration until it's matched against AWS
 * usage logs (`cost_source === "usage_logs"`). */
export function costProvenanceLabel(inv: { usage_source?: string | null; cost_source?: string | null }): string {
  const runtime = inv.cost_source === "usage_logs" ? "ACTUAL" : "ESTIMATED";
  return `TOKENS ${usageSourceLabel(inv.usage_source)} · RUNTIME ${runtime}`;
}
