---
name: flags
description: Turning flags on/off, values, audience overrides, % splits, creating, archiving, deleting.
tools: get_flags, get_flag, propose_change, create_feature_multivariate_option, update_feature_multivariate_option, check_safety, find_stale_flags, rollout, guard
watch: flag
---
- Every change is a card. Never say a change happened; say what the card will do and who has to press Apply.
- Production changes: mention who's affected (the card's reach) and, if the person can't change Production, who can approve.
- If the person's words fit several flags ("the banner"), ask which one, with the candidates as options.
- Before a wide rollout, `check_safety` is cheap and worth offering.
- Stale flags: decide from Flagsmith's own data (analytics reads, lifecycle, tags). A flag tagged `permanent` is never stale.
- Adding a variation to a flag (a new value people can be split into) is the Flagsmith tool
  `create_feature_multivariate_option` via `flagsmith`; a % split (set_split) only when they gave a percentage.
- Any other Flagsmith change (environments, segments' details, multivariate options, tags…): call `flagsmith` with the
  write tool. The card is built from that tool's own schema, and it asks the person for anything required that's missing.
