// Run with `npm test` (node:test + Node's built-in TypeScript type stripping).
import { test } from "node:test";
import assert from "node:assert/strict";

import { compactModelId } from "../src/lib/models.ts";

test("compactModelId drops the inference-profile prefix and provider", () => {
  assert.equal(compactModelId("us.anthropic.claude-sonnet-5-5"), "claude-sonnet-5-5");
  assert.equal(compactModelId("global.anthropic.claude-opus-5-5"), "claude-opus-5-5");
  assert.equal(compactModelId("anthropic.claude-3-haiku-20240307-v1:0"), "claude-3-haiku-20240307-v1:0");
  assert.equal(compactModelId("us.amazon.nova-pro-v1:0"), "nova-pro-v1:0");
  assert.equal(compactModelId("moonshotai.kimi-k2"), "kimi-k2");
});

test("compactModelId leaves non-Bedrock names alone", () => {
  assert.equal(compactModelId("gpt-4o"), "gpt-4o");
  assert.equal(compactModelId("gpt-4.1"), "gpt-4.1");
  assert.equal(compactModelId("openai/gpt-4.1-mini"), "openai/gpt-4.1-mini");
  assert.equal(compactModelId("claude-sonnet-5-5"), "claude-sonnet-5-5");
});
