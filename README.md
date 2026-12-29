# Profile MoA

Mixture-of-Agents over **Hermes agent profiles** instead of models. Each advisor is
run as a one-shot Hermes session in its own profile home, so it brings that profile's
SOUL, skills, memory, model choice and tool posture. An aggregator profile then
synthesizes the independent answers.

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
- `analysis_only` — default true: advisor runs get only the harmless `todo` toolset;
  no terminal, file edits, web, browser, memory or delegation.
- `max_turns` — bounded agent iterations per profile run.
- `degraded_reference_policy` — `loud` tells the aggregator when advisor profiles fail;
  `silent` hides failed seats from the aggregator prompt.
- `privacy_filter` — `display` redacts secrets, emails and phones in returned advisor
  outputs; `full` also redacts them in the reference context sent to the aggregator.

## Disclosure

Each `/profile-moa` call or tool call starts one Hermes CLI subprocess per selected
advisor plus one for the aggregator. Every profile uses its own configured provider
and credentials, so it can spend money and take as long as that model does. Sessions
are tagged `--source tool`. Recursive calls from inside a panel run are refused.
