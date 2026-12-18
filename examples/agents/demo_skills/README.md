# demo_skills

A PDF processing agent. Its own system prompt covers tool selection and hard rules, and the attached `pdf` skill adds the detailed how-to. Loom folds an approved skill's SKILL.md into the system prompt when the agent is deployed.

## Before you import

- A skill named `pdf`, created on the **Skills** page and approved. Write your own SKILL.md, or adapt one from a public collection such as [anthropics/skills](https://github.com/anthropics/skills) (check its license first). The import resolves `skills` only for approved skills you can read.
- The `loom-authorizer-okta` authorizer, the `utilities` MCP server and the `demo_example_1` memory.
- The `loom-role-demo` role and the `demo` tag profile.

## Try

- Summarize the findings in this white paper: https://arxiv.org/pdf/1706.03762

The agent fetches the PDF, extracts its text, and summarizes it. Its reply should name the library it used.

## Evaluate

Import [`pdf_skill_test_cases.json`](../../evaluations/pdf_skill_test_cases.json). These cases check that answers follow the skill's guidance: the right pypdf calls, `pdfimages -j` for images, and `<super>` markup instead of Unicode superscripts in reportlab.
