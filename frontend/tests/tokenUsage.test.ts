// Run with `npm test` (node:test + Node's built-in TypeScript type stripping).
import { test } from "node:test";
import assert from "node:assert/strict";

import { costProvenanceLabel, sumUsage, tokenBreakdown, totalTokens, usageSourceLabel, usageTooltip } from "../src/lib/tokenUsage.ts";

test("totalTokens counts cache reads and writes", () => {
  assert.equal(
    totalTokens({ input_tokens: 20, output_tokens: 10, cache_read_input_tokens: 1000, cache_write_input_tokens: 500 }),
    1530,
  );
  assert.equal(totalTokens({ input_tokens: 5, output_tokens: null }), 5);
  assert.equal(totalTokens(null), 0);
});

test("tokenBreakdown shows cache counts only when present", () => {
  assert.equal(tokenBreakdown({ input_tokens: 1200, output_tokens: 40 }), "1200 in · 40 out");
  assert.equal(
    tokenBreakdown({ input_tokens: 20, output_tokens: 10, cache_read_input_tokens: 1000, cache_write_input_tokens: 0 }),
    "20 in · 10 out · 1000 cache read",
  );
});

test("usageSourceLabel", () => {
  assert.equal(usageSourceLabel("agent_reported"), "MEASURED");
  assert.equal(usageSourceLabel("harness_reported"), "MEASURED");
  assert.equal(usageSourceLabel("partially_estimated"), "PARTLY ESTIMATED");
  assert.equal(usageSourceLabel("estimated"), "ESTIMATED");
  assert.equal(usageSourceLabel(null), "ESTIMATED");
});

test("sumUsage adds every count and skips missing items", () => {
  assert.deepEqual(
    sumUsage([
      { input_tokens: 10, output_tokens: 2, cache_read_input_tokens: 100, model_calls: 2 },
      null,
      { input_tokens: 5, output_tokens: null, cache_write_input_tokens: 50 },
    ]),
    { input_tokens: 15, output_tokens: 2, cache_read_input_tokens: 100, cache_write_input_tokens: 50, model_calls: 2 },
  );
});

test("usageTooltip lists every count and the source", () => {
  assert.equal(
    usageTooltip({ input_tokens: 4, output_tokens: 70, cache_read_input_tokens: 6183, cache_write_input_tokens: 6254, model_calls: 2, usage_source: "agent_reported" }),
    "Input (uncached): 4\nOutput: 70\nCache read: 6183\nCache write: 6254\nModel calls: 2\nSource: measured",
  );
  assert.equal(usageTooltip({ input_tokens: 1, output_tokens: 1 }), "Input (uncached): 1\nOutput: 1\nCache read: 0\nCache write: 0");
});

test("costProvenanceLabel labels tokens and runtime separately", () => {
  assert.equal(costProvenanceLabel({ usage_source: "agent_reported", cost_source: "estimated" }), "TOKENS MEASURED · RUNTIME ESTIMATED");
  assert.equal(costProvenanceLabel({ usage_source: "agent_reported", cost_source: "usage_logs" }), "TOKENS MEASURED · RUNTIME ACTUAL");
  assert.equal(costProvenanceLabel({ usage_source: "partially_estimated", cost_source: "harness" }), "TOKENS PARTLY ESTIMATED · RUNTIME ESTIMATED");
  assert.equal(costProvenanceLabel({ usage_source: null, cost_source: null }), "TOKENS ESTIMATED · RUNTIME ESTIMATED");
});
