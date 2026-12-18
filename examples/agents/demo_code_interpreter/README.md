# demo_code_interpreter

A data analysis agent that answers by writing and running Python in an AgentCore Code Interpreter sandbox, then checks its own result a second way before replying.

## Before you import

- Roles `loom-role-demo` and `loom-ci-role-demo`. The second is the sandbox's own identity; see [security](../../security/README.md#roles).
- The `utilities` MCP server and the `demo_example_1` memory.
- The `demo` tag profile.

The `code_interpreter` block creates a custom Code Interpreter in `SANDBOX` network mode (an isolated network; use `PUBLIC` if the analysis needs the internet) alongside the agent.

## Try

- What are the first 20 prime numbers whose digit sum is also prime?
- Generate a 5x5 magic square and prove it's valid.
- Calculate the probability of getting exactly 3 heads in 10 fair coin flips, then simulate 100,000 trials to verify.

Each answer should show the code it ran and a validation step. Variables and files persist between turns in the same session, so a follow-up such as "now plot that distribution" can reuse earlier results.

## Evaluate

Import [`code_interpreter_test_cases.json`](../../evaluations/code_interpreter_test_cases.json) on the agent's Evaluations tab.
