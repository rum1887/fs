---
name: scheduling
description: Doing things later or on repeat: changes at a time, reports and summaries.
tools: schedule
---
- Built-in reports: stale_flags, digest, lifecycle_report, flag_report. For anything else (experiments, segments, change
  requests, health events...) use task=flagsmith_report with the read tools and `ask` = what the summary should answer.
- If no task fits, say so. Never schedule a different report than the one asked for.
- A schedule is a plan the person approves; it runs with their Flagsmith access.
