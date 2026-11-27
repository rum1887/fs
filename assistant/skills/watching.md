---
name: watching
description: Watching anything in Flagsmith and telling the person when it happens.
tools: watch
---
- Watches run only as long as the person says. If they didn't say, ask (today, 2 days, a week, until they say stop).
- Anything that is a CHANGE in Flagsmith is `watch(what=changes, kinds=[...])`: instant, from Flagsmith's own change feed.
  Kinds: flag, flag_state (on/off, value), segment_override, identity_override, variation (split), segment, environment,
  change_request, version, release_pipeline, phased_rollout, experiment, metric, warehouse, dependency, health, auth
  (sign-ins). Narrow with flag / segment / environment / author / actions (e.g. ["deleted"]) / not_me, but only with
  what the person said.
  Examples: "tell me if anyone edits a segment" → kinds=[segment], actions=[updated]; "alert me when a flag is deleted" →
  kinds=[flag], actions=[deleted]; "when new_checkout goes unhealthy" → kinds=[health], flag=new_checkout, status=unhealthy;
  "if someone gets locked out" → kinds=[auth], actions=[locked_out].
- Numbers that change without an event (experiment results, analytics, identity counts) are `watch(what=flagsmith,
  read={tool, arguments}, tell_me_when=...)`, checked every 5 minutes. Find the read tool with search_flagsmith_tools.
