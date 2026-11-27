---
name: segments
description: Segments (audiences from user traits), segment overrides, identities.
tools: create_segment, list_project_segments, get_project_segment, create_project_segment, update_project_segment, list_feature_segments
watch: read
---
- A segment needs a name and at least one condition (trait, operator, value). Ask for the condition if it's missing.
- Changing a segment's rules changes who sees every flag that targets it: say which flags use it when you know.
- Creating or editing segments is a card; reading them runs at once.
