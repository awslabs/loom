// Run with `npm test` (node:test + Node's built-in TypeScript type stripping).
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  EMPTY_FILTERS,
  UNATTRIBUTED_USER,
  breakdownCsv,
  breakdownQuery,
  buildBreakdownRequest,
  csvField,
  hasFilters,
  parseSavedFilters,
  pruneFilters,
} from "../src/lib/costBreakdown.ts";
import type { CostBreakdownRow } from "../src/api/types.ts";

const FACETS = { agents: [{ id: 1, name: "alpha" }, { id: 2, name: "beta" }] };

test("breakdownQuery repeats filter params and maps Unattributed to an empty user", () => {
  const query = new URLSearchParams(breakdownQuery({
    dimension: "user", days: 7, agentIds: [1, 2], users: ["alice", UNATTRIBUTED_USER],
    idpGroups: ["g-users-demo"], agentGroups: ["demo"],
  }));
  assert.equal(query.get("dimension"), "user");
  assert.equal(query.get("days"), "7");
  assert.deepEqual(query.getAll("agent_id"), ["1", "2"]);
  assert.deepEqual(query.getAll("user_id"), ["alice", ""]);
  assert.deepEqual(query.getAll("idp_group"), ["g-users-demo"]);
  assert.deepEqual(query.getAll("agent_group"), ["demo"]);
});

test("buildBreakdownRequest passes the filters through", () => {
  const request = buildBreakdownRequest("agent", 30, { ...EMPTY_FILTERS, agentIds: [2], users: ["bob"] });
  assert.deepEqual(request.agentIds, [2]);
  assert.deepEqual(request.users, ["bob"]);
});

test("pruneFilters drops choices that are no longer offered", () => {
  const filters = { agentIds: [1, 9], users: ["alice", UNATTRIBUTED_USER, "gone"], idpGroups: ["g-x"], agentGroups: [] };
  const pruned = pruneFilters(filters, { ...FACETS, users: ["alice"], idp_groups: [], agent_groups: [] });
  assert.deepEqual(pruned, { agentIds: [1], users: ["alice", UNATTRIBUTED_USER], idpGroups: [], agentGroups: [] });
  const kept = { ...EMPTY_FILTERS, agentIds: [1] };
  assert.equal(pruneFilters(kept, FACETS), kept);
});

test("hasFilters", () => {
  assert.equal(hasFilters(EMPTY_FILTERS), false);
  assert.equal(hasFilters({ ...EMPTY_FILTERS, idpGroups: ["g"] }), true);
});

test("parseSavedFilters tolerates junk", () => {
  assert.deepEqual(parseSavedFilters(null), EMPTY_FILTERS);
  assert.deepEqual(parseSavedFilters("{not json"), EMPTY_FILTERS);
  assert.deepEqual(parseSavedFilters('{"agentIds": [3, "a", 1.5], "users": "x", "idpGroups": ["g", 2]}'),
    { ...EMPTY_FILTERS, agentIds: [3], idpGroups: ["g"] });
});

test("csvField quotes and defuses formulas", () => {
  assert.equal(csvField("plain"), "plain");
  assert.equal(csvField(1.5), "1.5");
  assert.equal(csvField('say "hi", ok'), '"say ""hi"", ok"');
  assert.equal(csvField("=SUM(A1)"), `"'=SUM(A1)"`);
  assert.equal(csvField("-1"), `"'-1"`);
  assert.equal(csvField(-1), "-1");
});

test("breakdownCsv writes a header and one line per row", () => {
  const row = {
    key: "alice", label: "alice", total_invocations: 2, total_input_tokens: 10, total_output_tokens: 5,
    total_cache_read_input_tokens: 1, total_cache_write_input_tokens: 0, total_estimated_cost: 0.5,
    total_compute_cpu_cost: 0, total_compute_memory_cost: 0, total_idle_cpu_cost: 0, total_idle_memory_cost: 0,
    total_stm_cost: 0, total_ltm_cost: 0, model_cost: 0.5, runtime_cost: 0.25, memory_cost: 0, total_cost: 0.75,
    avg_cost_per_invocation: 0.375,
  } satisfies CostBreakdownRow;
  const lines = breakdownCsv("idp_group", [row]).trimEnd().split("\n");
  assert.equal(lines[0].split(",")[0], "idp_group");
  assert.equal(lines.length, 2);
  assert.equal(lines[1], "alice,2,10,5,1,0,0.5,0.25,0,0.75,0.375");
});
