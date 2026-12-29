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
2. In OmniQA, create an API key with only these permissions: `projects:read`, `scenarios:write`, `runs:execute`.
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

Then ask, for example: *Use OmniQA to test the project Shop like a senior tester. Find what the existing scenarios miss.*

While a run works, the agent can look at its screen (`see_live_browser`) and act in it (`use_live_browser`).

## Limits

- The agent cannot approve a run, confirm or reject a rule, or dismiss a finding. It has no tool for these.
- What it expects counts as an assumption. A failed test of an agent is a potential bug. Only a server error counts as wrong by itself.
- Data is deleted only where the environment allows it.
- What the agent reads, including parts of the application and its source, goes to the provider of its model.
- A Claude subscription is for a person's own use. A service that calls Claude for its customers needs an API key
  (`OMNIQA_LLM_PROVIDER=anthropic`), see <https://code.claude.com/docs/en/legal-and-compliance>.

Not tried yet with a live agent, and not measured in the benchmark.
