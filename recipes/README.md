# Recipes: how people use fs watches

A recipe is a real use case: a problem someone had with feature flags, the watches they set up, and what they did
when those fired. There's no framework. Every recipe uses the same few things that `fs` already has:

- **watches** on anything in Flagsmith you're allowed to see (`fs watch "…"`): changes, as they happen, and things
  computed from Flagsmith's data, like stale flags or experiment winners
- **alerts** in your terminal, as Mac notifications and in VS Code, with who changed what and a diff
- **cards**: every change to Flagsmith waits for a person to approve it (`fs do`, `fs approve`)
- **pre-approved actions**: "…, turn it off, pre-approved until tonight" runs the agreed change when the watch fires,
  only inside that window
- **VS Code**: *Clean up this flag* (finds every use, writes a brief from Flagsmith's live state for your coding agent)
  and *Open PR*

| Recipe | The problem |
|---|---|
| [Delete stale flags in Flagsmith and in code](delete-stale-flags/) | Dead flags pile up; deleting them in Flagsmith first breaks running apps |
| [Retire the losing variant of an experiment](retire-losing-variant/) | The experiment finished weeks ago, but both code paths are still there |
| [Handle it overnight](handle-it-overnight/) | Agreed changes that need to happen at 2am shouldn't need someone awake at 2am |

## Add yours
Open a PR with a folder `recipes/<short-name>/` containing:
1. `README.md`: the problem in two sentences, the exact `fs watch` / `fs do` commands, what happened when they fired, and
   what you'd do differently. A screenshot or GIF helps.
2. `watches.txt`: your watches in plain words, one per line, so others can paste them into `fs watch`.

Keep it real: a use case you actually ran is worth more than a clever one you didn't.
