# Use an AI agent as the brain

Claude Code, opencode, Antigravity and other agents that speak MCP can work with OmniQA. The agent thinks: it reads the
application, looks for gaps and writes tests. OmniQA acts: it runs them, reproduces failures and keeps the evidence.
No model API key is needed in OmniQA. The agent uses its own sign-in, which OmniQA never sees.

## With the OmniQA app

In the app for Mac or Windows, open **This computer** and press **Connect Claude Code**. That makes a key, adds OmniQA to your
Claude Code, and **Ask Claude** then opens it with a question. See `docs/DESKTOP_APP.md`. The rest of this page is for other setups.

## Set up

1. OmniQA must be running somewhere, and the `omniqa` command must be installed where the agent runs. It is a small client:
   the tests run on the OmniQA server.
2. In OmniQA, create an API key with only these permissions: `projects:read`, `scenarios:write`, `runs:execute`, `reports:read`.
   The last one lets it see screenshots. A key made before that was needed must be replaced: connect again.
   To let the agent add applications as well: `projects:write`, `environments:manage`.
3. Put the key into the shell without showing it, then connect one of the agents:

```sh
read -rs OMNIQA_API_KEY && export OMNIQA_API_KEY
export OMNIQA_API_URL=https://omniqa.example.com

claude mcp add --env OMNIQA_API_KEY="$OMNIQA_API_KEY" --env OMNIQA_API_URL="$OMNIQA_API_URL" --transport stdio omniqa -- omniqa mcp
agy mcp add -e OMNIQA_API_KEY="$OMNIQA_API_KEY" -e OMNIQA_API_URL="$OMNIQA_API_URL" omniqa -- omniqa mcp
opencode mcp add omniqa -- omniqa mcp
```

`claude` and `agy` store the key in their own configuration on that computer. `omniqa mcp --read-only` lets the agent look
without adding tests or starting runs.

Then ask, for example: *Use OmniQA to test the project Shop like a senior tester.* In Claude Code there are also commands:
`/mcp__omniqa__test Shop`, `/mcp__omniqa__check find_123` and `/mcp__omniqa__review-change Shop`.

## How it tests

`testing_guide` gives the agent the working method of a senior tester, so a short question is enough. The texts are in
`apps/cli/omniqa_cli/playbooks.py`.

| Role | Work |
| --- | --- |
| lead | Reads what is known, writes down the rules, asks, plans by risk, starts the others |
| logic, access, security, design | Look for one kind of problem each |
| checker | Tries to prove a finding wrong, and follows a real one to the line of code |
| reporter | Steps, cause, code line, and what was not tested |

One agent can do all of it. Helper agents use up the person's plan faster, so the guide keeps them for the checker unless the
person asks for a deep test.

## What it leaves for people

These are on the page **Rules and questions** of a project and on each finding:

- **Rules it proposes** (`propose_rule`). OmniQA builds tests from them, but a broken one confirms no defect until a person confirms the rule.
- **Questions** (`ask_person`). Each is asked once. The answer is kept, and can be saved as a confirmed rule.
- **Notes** (`remember`) for its next test.
- **Its second look** at a finding (`review_finding`). It changes neither the state of the finding nor what counts.

`read_memory` gives all of this, and the reasons of dismissed findings, to the next session.

While a run works, the agent can look at its screen (`see_live_browser`) and act in it (`use_live_browser`).

## Limits

- The agent cannot approve a run, confirm or reject a rule, answer a question, or dismiss a finding. It has no tool for these.
- What it expects counts as an assumption. A failed test of an agent is a potential bug. Only a server error counts as wrong by itself.
- Data is deleted only where the environment allows it.
- What the agent reads, including parts of the application and its source, goes to the provider of its model.
- A Claude subscription is for a person's own use. A service that calls Claude for its customers needs an API key
  (`OMNIQA_LLM_PROVIDER=anthropic`), see <https://code.claude.com/docs/en/legal-and-compliance>.

The guide and the checker are not measured yet. `docs/architecture/BENCHMARK.md` says how to do it.
