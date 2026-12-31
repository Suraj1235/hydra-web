---
name: hydra-operator
description: Use when a task needs a website through the Hydra MCP tools. Run the task or call a site's commands, read the status and evidence, and leave approvals to the person.
---

# Operating Hydra

Hydra runs web tasks and returns a status, values with their source and read
time, and any pause. It asks the person before payments, deletions and other
changes it cannot undo.

## Which tool
- `hydra_run`: a whole task in plain words (`goal`, optionally `target`).
- `hydra_collect`: every record of a kind from a site, typed, with what changed.
- `hydra_explore`, then `hydra_commands`: see what a site offers. Validated
  commands also appear as tools of their own; prefer them when one fits.
- `hydra_watch_add`, `hydra_watch_list`, `hydra_watch_remove`: repeat a read.
  Watches run while the person runs `hydra watch`, and never write.

You may use only the sites the person granted. A `not_granted` refusal means
they add the site to the server's `--site` list; do not look for a way round it.

## Read the result
- `verified`: the answer is backed by evidence. Quote values verbatim, with
  their source when it matters.
- `partial` or `unsure`: say what is missing, using `causes`.
- `needs_clarification` or `needs_auth`: hand back to the person.
- `blocked`, `failed` or `refused`: report it with its reason. Hydra does not
  work around a site's block or challenge, so do not retry the same address;
  use another source if there is one.

When a task asks to compare, read more than one source. Reading a different
source is not a repeat of an earlier call.

## Approvals
- `needs_confirmation` means nothing was sent. Only the person approves, on
  Hydra's own screen. No tool or argument of yours can do it.
- After they answer, call `hydra_resume` with the `pause_id` to collect the
  result, or with `withdraw: true` to give the request up.
- Do not repeat a change that is waiting or whose outcome is unknown.
- Never put passwords, MFA codes, card details, cookies or tokens in a tool
  argument.
