# Profile MoA

Mixture-of-Agents over **Hermes agents/profiles** instead of models. Each advisor is
run as a one-shot Hermes session in its own agent home (`hermes -p <name> chat`), so it
brings that agent's SOUL, skills, memory, model choice and tool posture. An aggregator
profile then synthesizes the independent answers.

> Hermes agents were called profiles; `hermes profile` is still the CLI.

## Install

Each Hermes agent has its own isolated plugin directory, so install this plugin in
each agent where you want the `/profile-moa` command and `profile_moa` tool:

```
# default agent
hermes plugins install Franzferdinan51/Profile-MoA-Hermes --enable

# a named agent (agents are isolated; repeat per agent that needs the command/tool)
hermes -p researcher plugins install Franzferdinan51/Profile-MoA-Hermes --enable
```

Manual alternative: place this repo at `~/.hermes/plugins/profile-moa` (or
`~/.hermes/profiles/<agent>/plugins/profile-moa`) and run `hermes plugins enable profile-moa`
(add `-p <agent>` for a named agent). Validate with `hermes plugins validate <dir>`.

## Use

Chat slash command:

```
/profile-moa What should we do about X?
/profile-moa @researcher @ops @software-engineer Compare the options for X
/profile-moa --profiles researcher,ops --aggregator default -- question
/profile-moa --show <question>
/profile-moa list
```

Agent tool: `profile_moa` with `query`, optional `profiles`, `aggregator`,
`include_worker_outputs`.

## Settings

Settings → Plugins → Profile MoA (stored in `plugins.entries.profile-moa.settings`):

- `profiles` — default advisor profiles.
- `aggregator` — synthesizer profile (empty = current profile).
- `timeout_seconds`, `aggregator_timeout_seconds` — per-profile limits.
- `max_parallel` — concurrent profiles (1-8).
- `max_prompt_chars`, `max_output_chars` — size guards.
- `analysis_only` — default true: every profile pass (advisors and aggregator) gets
  only the harmless `todo` toolset; no terminal, file edits, web, browser, memory or
  delegation. Runs start in the calling session's working directory.
- `max_turns` — bounded agent iterations per profile run.
- `degraded_reference_policy` — `loud` tells the aggregator when advisor profiles fail;
  `silent` hides failed seats from the aggregator prompt.
- `privacy_filter` — `display` redacts secrets, emails and phones in returned advisor
  outputs; `full` also redacts them in the reference context sent to the aggregator.

## How this relates to built-in MoA

Hermes' built-in MoA is a virtual model provider in the core agent loop: reference
models advise with no tools, and the aggregator is the acting model with tools. Profile
MoA takes the same fan-out → reference guidance → synthesis shape but each seat is a
Hermes agent (`hermes -p <name>`), so a seat brings its own SOUL, skills and memory.

Differences to keep in mind:
- Built-in MoA is selected as a model/provider and runs automatically each turn. This
  plugin is an explicit `profile_moa` tool or `/profile-moa` slash command.
- Here both advisors and the aggregator are one-shot agent runs, analysis-only by
  default. The calling agent remains the acting agent after it receives the synthesis.
- Advisors receive the question/handoff text you pass; they do not automatically get
  the full chat transcript.
- Agent discovery mirrors Hermes: `hermes` agents are directories under
  `~/.hermes/profiles/<name>` carrying an identity file (`config.yaml`, `.env`,
  `SOUL.md`, `profile.yaml`, `auth.json`, or `state.db`); deleted/tombstoned agents are
  ignored, and names must match Hermes' lowercase profile grammar.

## Disclosure

Each `/profile-moa` call or tool call starts one Hermes CLI subprocess per selected
advisor plus one for the aggregator. Every profile uses its own configured provider
and credentials, so it can spend money and take as long as that model does. Sessions
are tagged `--source tool`. Recursive calls from inside a panel run are refused.
