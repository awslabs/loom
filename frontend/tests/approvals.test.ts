// Run with `npm test` (node:test + Node's built-in TypeScript type stripping).
import { test } from "node:test";
import assert from "node:assert/strict";

import { canApprove, formatInputSize, truncationNotice } from "../src/lib/approvals.ts";

test("formatInputSize uses bytes below 1 KB and KB above", () => {
  assert.equal(formatInputSize(1), "1 byte");
  assert.equal(formatInputSize(812), "812 bytes");
  assert.equal(formatInputSize(41165), "40.2 KB");
});

test("a complete input can be approved and has no notice", () => {
  const data = { tool_input_size: 678, tool_input_truncated: false };
  assert.equal(canApprove(data), true);
  assert.equal(truncationNotice(data), null);
});

test("a request without the new fields can be approved", () => {
  assert.equal(canApprove({}), true);
  assert.equal(truncationNotice({}), null);
});

test("an input over the limit can't be approved and says how large it is", () => {
  const data = { tool_input_size: 41165, tool_input_truncated: true };
  assert.equal(canApprove(data), false);
  assert.match(truncationNotice(data) ?? "", /40\.2 KB, over the 32 KB/);
});

test("an agent that predates size reporting is told to redeploy", () => {
  const data = { tool_input_size: null, tool_input_truncated: true };
  assert.equal(canApprove(data), false);
  assert.match(truncationNotice(data) ?? "", /Redeploy the agent/);
});
