"""Every event Flagsmith can emit, as structured data.

Flagsmith records every change in its audit log and pushes each record to organisation webhooks
(AUDIT_LOG_CREATED), on every plan including the free open-source build. A record carries the object type,
ids, environment, project and author, plus a human message built from a fixed template. The templates below
are copied from Flagsmith's own code (api/audit/constants.py, features/feature_health/constants.py,
features/multivariate/models.py, experimentation/services.py), so parsing a message gives exact fields:
which flag, which segment, which identity, which change request, which stage...

    classify(audit_record) -> {"kind", "action", "feature", "segment", "identity", "environment", ...}
"""
from __future__ import annotations

import re

# (kind, action, template, field names for the %s placeholders in order)
TEMPLATES: list[tuple[str, str, str, tuple[str, ...]]] = [
    # flags (project level)
    ("flag", "created", "New Flag / Remote Config created: %s", ("feature",)),
    ("flag", "deleted", "Flag / Remote Config Deleted: %s", ("feature",)),
    ("flag", "updated", "Flag / Remote Config updated: %s", ("feature",)),
    # flag state in an environment
    ("flag_state", "scheduled", "Flag state / Remote Config value update scheduled for %s for feature: %s", ("when", "feature")),
    ("flag_state", "scheduled", "Flag state for feature '%s' scheduled for update by Change Request '%s' at %s.", ("feature", "change_request", "when")),
    ("flag_state", "updated", "Flag state / Remote config updated for feature: %s by Change Request: %s", ("feature", "change_request")),
    ("flag_state", "went_live", "Scheduled change to Flag state / Remote config value went live for feature: %s by Change Request: %s", ("feature", "change_request")),
    ("flag_state", "updated", "Flag state / Remote config updated for feature: %s by Release pipeline: %s (stage: %s)", ("feature", "pipeline", "stage")),
    ("flag_state", "updated", "Flag state updated for feature: %s", ("feature",)),
    ("flag_state", "value_updated", "Remote config value updated for feature: %s", ("feature",)),
    # segment overrides
    ("segment_override", "scheduled", "Segment override scheduled for %s for feature '%s' and segment '%s'", ("when", "feature", "segment")),
    ("segment_override", "created", "Segment override created for feature '%s' and segment '%s'", ("feature", "segment")),
    ("segment_override", "updated", "Flag state / Remote config value updated for feature '%s' and segment '%s'", ("feature", "segment")),
    ("segment_override", "value_updated", "Remote config updated for segment override on feature '%s' and segment '%s'.", ("feature", "segment")),
    ("segment_override", "deleted", "Flag state / Remote config value deleted for feature '%s' and segment '%s'", ("feature", "segment")),
    ("segment_override", "rules_updated", "Segment rules updated for flag: %s in environment: %s", ("feature", "environment_name")),
    # identity overrides
    ("identity_override", "scheduled", "Identity override scheduled for %s for feature '%s' and identity '%s'", ("when", "feature", "identity")),
    ("identity_override", "created", "Identity override created for feature '%s' and identity '%s'", ("feature", "identity")),
    ("identity_override", "updated", "Flag state / Remote config value updated for feature '%s' and identity '%s'", ("feature", "identity")),
    ("identity_override", "value_updated", "Remote config value updated for identity override on feature '%s' and identity '%s'.", ("feature", "identity")),
    ("identity_override", "deleted", "Flag state / Remote config value deleted for feature '%s' and identity '%s'", ("feature", "identity")),
    # variations (multivariate)
    ("variation", "added", "Multivariate option added to feature '%s'.", ("feature",)),
    ("variation", "split_changed", "Multivariate value changed for feature '%s' and identity '%s'.", ("feature", "identity")),
    ("variation", "split_changed", "Multivariate value changed for feature '%s' and segment '%s'.", ("feature", "segment")),
    ("variation", "split_changed", "Multivariate value changed for feature '%s'.", ("feature",)),
    # segments
    ("segment", "created", "New Segment created: %s", ("segment",)),
    ("segment", "updated", "Segment updated: %s", ("segment",)),
    ("segment", "deleted", "Segment deleted: %s", ("segment",)),
    # environments
    ("environment", "created", "New Environment created: %s", ("environment_name",)),
    ("environment", "updated", "Environment updated: %s", ("environment_name",)),
    # change requests (paid plans) and versions
    ("change_request", "created", "Change Request: %s created", ("change_request",)),
    ("change_request", "approved", "Change Request: %s approved", ("change_request",)),
    ("change_request", "committed", "Change Request: %s committed", ("change_request",)),
    ("change_request", "deleted", "Change Request: %s deleted", ("change_request",)),
    ("version", "published", "New version published for feature: %s", ("feature",)),
    # release pipelines and phased rollouts
    ("release_pipeline", "created", "Release Pipeline: %s created", ("pipeline",)),
    ("release_pipeline", "cloned", "Release Pipeline: %s cloned", ("pipeline",)),
    ("release_pipeline", "updated", "Release Pipeline: %s updated", ("pipeline",)),
    ("release_pipeline", "published", "Release Pipeline: %s published", ("pipeline",)),
    ("release_pipeline", "unpublished", "Release Pipeline: %s Converted to Draft", ("pipeline",)),
    ("release_pipeline", "deleted", "Release Pipeline: %s deleted", ("pipeline",)),
    ("release_pipeline", "feature_added", "Feature: %s added to Release Pipeline: %s", ("feature", "pipeline")),
    ("release_pipeline", "feature_removed", "Feature: %s removed from Release Pipeline: %s", ("feature", "pipeline")),
    ("phased_rollout", "created", "Phased rollout created for feature: %s by release pipeline: %s (stage: %s)", ("feature", "pipeline", "stage")),
    ("phased_rollout", "split_changed", "Phased rollout split changed from '%s%%' to '%s%%' for feature '%s' by release pipeline '%s' (stage: '%s')",
     ("from_percent", "to_percent", "feature", "pipeline", "stage")),
    # experiments, metrics, warehouses
    ("experiment", "rollout_applied", "Experiment '%s' rollout set to %s%% of %s", ("experiment", "percent", "variant")),
    ("experiment", "*", "Experiment '%s' %s for environment %s", ("experiment", "action", "environment_name")),
    ("metric", "*", "Metric '%s' %s", ("metric", "action")),
    ("warehouse", "*", "Warehouse connection %s for environment %s", ("action", "environment_name")),
    # dependencies
    ("dependency", "added", "Feature '%s' added as a dependency for feature '%s'.", ("depends_on", "feature")),
    ("dependency", "removed", "Feature '%s' removed as a dependency for feature '%s'.", ("depends_on", "feature")),
    # Feature Health
    ("health", "status_changed", "Health status changed to %s for feature %s in environment %s.", ("status", "feature", "environment_name")),
    ("health", "status_changed", "Health status changed to %s for feature %s.", ("status", "feature")),
    ("health", "provider_added", "Health provider %s set up for project %s.", ("provider", "project_name")),
    ("health", "provider_removed", "Health provider %s removed from project %s.", ("provider", "project_name")),
    # people signing in (organisation level)
    ("auth", "logged_in", "User `%s` logged in without 2FA.", ("user",)),
    ("auth", "logged_in", "User `%s` logged in with 2FA.", ("user",)),
    ("auth", "logged_in", "User `%s` logged in to %s.", ("user", "application")),
    ("auth", "logged_out", "User `%s` logged out of %s.", ("user", "application")),
    ("auth", "logged_in", "User `%s` logged in with %s.", ("user", "method")),
    ("auth", "needs_2fa", "User `%s` has entered their password but needs 2FA.", ("user",)),
    ("auth", "login_failed", "User `%s` failed to log in: incorrect password.", ("user",)),
    ("auth", "login_failed", "User `%s` failed to log in: incorrect 2FA code.", ("user",)),
    ("auth", "locked_out", "User `%s` was locked out after too many failed logins.", ("user",)),
    ("auth", "login_failed", "User `%s` failed to log in: locked out.", ("user",)),
    ("auth", "logged_out", "User `%s` logged out.", ("user",)),
    ("auth", "2fa_enabled", "User `%s` enabled 2FA.", ("user",)),
    ("auth", "2fa_disabled", "User `%s` disabled 2FA.", ("user",)),
    ("auth", "password_changed", "User `%s` changed their password.", ("user",)),
]

KINDS = {
    "flag": "a flag is created, edited or deleted (project-wide)",
    "flag_state": "a flag is switched on/off or its value changes in an environment",
    "segment_override": "a flag's override for a segment is added, changed or removed",
    "identity_override": "a flag's override for one user (identity) is added, changed or removed",
    "variation": "a multivariate flag's variations or % split change",
    "segment": "a segment (audience) is created, its rules edited, or deleted",
    "environment": "an environment is created or its settings change",
    "change_request": "a change request is created, approved, committed or deleted",
    "version": "a new version of a flag is published",
    "release_pipeline": "a release pipeline is created, edited, published, or flags added/removed",
    "phased_rollout": "a phased rollout starts or its % changes",
    "experiment": "an experiment is created, started, paused, completed or rolled out",
    "metric": "an experiment metric is created, edited or deleted",
    "warehouse": "an environment's experiment data warehouse is connected or changed",
    "dependency": "a flag starts or stops depending on another flag",
    "health": "Feature Health says a flag became healthy/unhealthy, or a health provider is added/removed",
    "auth": "someone signs in, fails to sign in, gets locked out, or changes their password/2FA",
}
ACTIONS = sorted({a for _k, a, _t, _f in TEMPLATES if a != "*"} | {"started", "paused", "completed", "deleted", "updated", "created"})


def _compile(t: str, fields: tuple[str, ...]) -> re.Pattern:
    parts = re.split(r"(%s)", t.replace("%%", "%"))
    out, i = "", 0
    for p in parts:
        if p == "%s":
            out += f"(?P<{fields[i]}>.+?)"
            i += 1
        else:
            out += re.escape(p)
    return re.compile("^" + out + "$", re.S)


_PATTERNS = [(k, a, _compile(t, f)) for k, a, t, f in TEMPLATES]
_TYPE_KIND = {"FEATURE": "flag", "FEATURE_STATE": "flag_state", "SEGMENT": "segment", "ENVIRONMENT": "environment",
              "CHANGE_REQUEST": "change_request", "EF_VERSION": "version", "FEATURE_HEALTH": "health",
              "RELEASE_PIPELINE": "release_pipeline", "WAREHOUSE_CONNECTION": "warehouse", "EXPERIMENT": "experiment",
              "METRIC": "metric", "EDGE_IDENTITY": "identity_override", "IMPORT_REQUEST": "import"}


def classify(rec: dict) -> dict:
    """An audit record (as Flagsmith's webhook sends it) -> one structured event."""
    log = (rec.get("log") or "").strip()
    head = log.split("\n\n", 1)[0]           # health events append "Provided by ..." / "Reason: ..."
    ev = {"id": rec.get("id"), "ts": rec.get("created_date"), "log": log, "kind": None, "action": None,
          "type": rec.get("related_object_type"), "object_id": rec.get("related_object_id"),
          "object_uuid": rec.get("related_object_uuid"), "system": bool(rec.get("is_system_event"))}
    env, proj, author = rec.get("environment") or {}, rec.get("project") or {}, rec.get("author") or {}
    ev["environment"] = env.get("name") if isinstance(env, dict) else None
    ev["environment_key"] = env.get("api_key") if isinstance(env, dict) else None
    ev["project_id"] = proj.get("id") if isinstance(proj, dict) else None
    ev["project"] = proj.get("name") if isinstance(proj, dict) else None
    ev["org_id"] = (rec.get("organisation") or {}).get("id") if isinstance(rec.get("organisation"), dict) else None
    ev["author_email"] = author.get("email") if isinstance(author, dict) else None
    ev["author"] = " ".join(x for x in (author.get("first_name"), author.get("last_name")) if x) if isinstance(author, dict) else None
    for kind, action, pat in _PATTERNS:
        m = pat.match(head)
        if m:
            ev["kind"], ev["action"] = kind, action
            for k, v in m.groupdict().items():
                ev[k] = v
            break
    if not ev["kind"]:                          # a message Flagsmith added later: keep the type, still watchable
        ev["kind"] = _TYPE_KIND.get(str(ev["type"] or ""), "other")
        ev["action"] = next((w for w in ("created", "deleted", "updated", "started", "paused", "completed") if w in head.lower()), "changed")
    if ev.get("environment_name") and not ev["environment"]:
        ev["environment"] = ev["environment_name"]
    if ev["kind"] == "health":
        ev["status"] = (ev.get("status") or "").lower() or None
        m = re.search(r"Reason:\n(.+)", log, re.S)
        ev["reason"] = m.group(1).strip()[:500] if m else None
        m = re.search(r"Provided by (.+)", log)
        ev["provider"] = ev.get("provider") or (m.group(1).strip() if m else None)
    return ev


def describe(ev: dict) -> str:
    """One plain line for an event."""
    who = ev.get("author") or ev.get("author_email") or ("Flagsmith" if ev.get("system") else "someone")
    where = f" in {ev['environment']}" if ev.get("environment") else ""
    k, a = ev["kind"], (ev.get("action") or "changed").replace("_", " ")
    obj = {"flag": ev.get("feature"), "flag_state": ev.get("feature"), "version": ev.get("feature"),
           "segment_override": f"{ev.get('feature')} for {ev.get('segment')}", "identity_override": f"{ev.get('feature')} for user {ev.get('identity')}",
           "variation": ev.get("feature"), "segment": f"segment {ev.get('segment')}", "environment": f"environment {ev.get('environment_name')}",
           "change_request": f"change request {ev.get('change_request')}", "release_pipeline": f"release pipeline {ev.get('pipeline')}",
           "phased_rollout": f"phased rollout of {ev.get('feature')}", "experiment": f"experiment {ev.get('experiment')}",
           "metric": f"metric {ev.get('metric')}", "warehouse": "the experiment warehouse",
           "dependency": f"{ev.get('feature')} → depends on {ev.get('depends_on')}", "health": ev.get("feature") or ev.get("provider"),
           "auth": ev.get("user")}.get(k) or ev.get("log", "")[:80]
    if k == "health" and a == "status changed":
        return f"{obj} is {ev.get('status')}{where}" + (f": {ev['reason'][:120]}" if ev.get("reason") else "")
    if k == "auth":
        return f"{obj} {a}"
    if k == "phased_rollout" and ev.get("to_percent"):
        return f"{obj}{where}: {ev['from_percent']}% → {ev['to_percent']}% (pipeline {ev.get('pipeline')}, stage {ev.get('stage')})"
    return f"{obj} {a}{where} by {who}"
