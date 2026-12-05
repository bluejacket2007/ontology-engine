"""Alert rules: Foundry Automate's "objects added to an object set" condition, with alerts as its effect.

A rule watches an object set (objectsets.py), such as "bank customers within
two links of a listed entity", optionally keeping only objects whose
risk_score reaches a minimum. Each run compares who is in the set now with
the last run. Each object that has newly entered gets an Alert object, raised
through the `raise-alert` action. So every alert is in the audit log, carries
the markings of its object, and can be dismissed, escalated to a case or
reverted like any other action. An object that leaves the set and comes back
raises a new alert.

A rule runs as its owner, an analyst or above: it sees what the owner's
markings let them see, and its alerts are theirs in the audit log. If the
owner loses a marking, the rule stops seeing that data. Its alerts carry
every marking of the data the owner sees, since an object's membership and
risk score can rest on any of it: a supervisor's rule whose alert exists
because of an STR must not show that alert to an analyst without `fiu`. To
alert analysts who hold fewer markings, let one of them own the rule.

Rules run:
- after every load (ingest-ofac, ingest-un, ingest-opensanctions, ingest-csv),
  since new data is what brings objects into a set,
- with `rules run`, which a scheduler such as Windows Task Scheduler can call,
- from the web app's Alerts page.

A new rule can start "from now" (`--from-now`): its first run records who is
already in the set without raising alerts, so only later arrivals do. At most
`max_alerts` alerts are raised per run, highest risk first; the rest wait for
the next run. Alerts never enter a rule's set themselves.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from . import actions, functions, objectsets, security
from .store import Store, now

NAME = re.compile(r"^[\w .,'()-]{1,80}$")
SEVERITIES = ("low", "medium", "elevated", "high")
MIN_ROLE = "analyst"
MANAGER = "supervisor"  # may change and run anyone's rules
DEFAULT_MAX_ALERTS = 50


class RuleError(ValueError):
    """A rule that cannot be saved, changed or run."""


@dataclass
class Rule:
    name: str
    description: str
    owner: str
    definition: dict
    min_risk: int | None
    severity: str
    max_alerts: int
    enabled: bool
    created_at: str
    updated_at: str
    last_run: str | None
    last_report: dict | None

    @classmethod
    def from_row(cls, row) -> Rule:
        return cls(row["name"], row["description"] or "", row["owner"], json.loads(row["definition"]),
                   row["min_risk"], row["severity"], row["max_alerts"], bool(row["enabled"]), row["created_at"],
                   row["updated_at"], row["last_run"], json.loads(row["last_report"]) if row["last_report"] else None)

    def describe(self) -> dict:
        return dict(self.__dict__)


# --- Definitions ----------------------------------------------------------------------

def _resolve(store: Store, definition: dict) -> dict:
    """A rule's object set definition, with a saved set (`set`) expanded and Alert objects refused."""
    definition = dict(definition)
    saved_name = definition.pop("set", None)
    if saved_name:
        saved = objectsets.get(store, saved_name)
        if saved is None:
            raise RuleError(f"no saved object set {saved_name!r}")
        definition = {**saved["definition"], **definition}
    try:
        definition = objectsets.check(definition)
    except ValueError as exc:
        raise RuleError(str(exc)) from None
    type_name = definition.get("type")
    if type_name:
        if type_name not in store.ontology.entities:
            raise RuleError(f"unknown type {type_name!r}")
        if store.ontology.is_a(type_name, "Alert"):
            raise RuleError("a rule cannot watch alerts: each run would raise alerts about the last run's alerts")
    if not definition:
        raise RuleError("a rule needs at least one filter, e.g. type=Person exposed=2")
    return definition


def _role(store: Store, user: str) -> str | None:
    return actions.role_of(store, user)


def _may_manage(store: Store, defined: actions.Actions, user: str, rule: Rule) -> None:
    if user != rule.owner and defined.rank(_role(store, user)) < defined.rank(MANAGER):
        raise RuleError(f"only {rule.owner}, who owns the rule, or a {MANAGER} may change or run it")


def get(store: Store, name: str) -> Rule | None:
    row = store.db.execute("SELECT * FROM rules WHERE name = ?", (name,)).fetchone()
    return Rule.from_row(row) if row else None


def all_rules(store: Store) -> list[Rule]:
    return [Rule.from_row(r) for r in store.db.execute("SELECT * FROM rules ORDER BY name")]


def save(store: Store, defined: actions.Actions, user: str, name: str, definition: dict, description: str = "",
         min_risk: int | None = None, severity: str = "auto", max_alerts: int = DEFAULT_MAX_ALERTS,
         from_now: bool = False) -> dict | None:
    """Create a rule owned by `user`, or change one. Returns the baseline run's report with `from_now`."""
    name = name.strip()
    if not NAME.match(name):
        raise RuleError("name the rule with up to 80 letters, digits, spaces and . , ' ( ) -")
    if defined.rank(_role(store, user)) < defined.rank(MIN_ROLE):
        raise RuleError(f"alert rules need the {MIN_ROLE} role or above; {user} is {_role(store, user) or 'not a user'}")
    _resolve(store, definition)
    if severity not in ("auto", *SEVERITIES):
        raise RuleError(f"severity is auto (from the risk score) or one of {', '.join(SEVERITIES)}")
    if min_risk is not None and not 0 <= int(min_risk) <= 100:
        raise RuleError("min_risk is a risk score from 0 to 100")
    if not 1 <= int(max_alerts) <= 1000:
        raise RuleError("max_alerts is from 1 to 1000")
    existing = get(store, name)
    stamp = now()
    with store.transaction():
        if existing:
            _may_manage(store, defined, user, existing)
            store.db.execute(
                "UPDATE rules SET description = ?, definition = ?, min_risk = ?, severity = ?, max_alerts = ?, "
                "updated_at = ? WHERE name = ?",
                (description, json.dumps(definition), min_risk, severity, int(max_alerts), stamp, name))
        else:
            store.db.execute(
                "INSERT INTO rules (name, description, owner, definition, min_risk, severity, max_alerts, enabled, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (name, description, user, json.dumps(definition), min_risk, severity, int(max_alerts), stamp, stamp))
        security.log(store, user, "rule changed" if existing else "rule created", name,
                     json.dumps({"definition": definition, "min_risk": min_risk, "severity": severity}))
    return run(store, defined, name, baseline=True) if from_now else None


def set_enabled(store: Store, defined: actions.Actions, user: str, name: str, enabled: bool) -> None:
    rule = get(store, name)
    if rule is None:
        raise RuleError(f"no rule {name!r}")
    _may_manage(store, defined, user, rule)
    with store.transaction():
        store.db.execute("UPDATE rules SET enabled = ?, updated_at = ? WHERE name = ?", (int(enabled), now(), name))
        security.log(store, user, "rule enabled" if enabled else "rule disabled", name)


def delete(store: Store, defined: actions.Actions, user: str, name: str) -> None:
    """Delete a rule and what it remembers. Its alerts stay."""
    rule = get(store, name)
    if rule is None:
        raise RuleError(f"no rule {name!r}")
    _may_manage(store, defined, user, rule)
    with store.transaction():
        store.db.execute("DELETE FROM rule_members WHERE rule = ?", (name,))
        store.db.execute("DELETE FROM rules WHERE name = ?", (name,))
        security.log(store, user, "rule deleted", name)


# --- Running ------------------------------------------------------------------------------

def _score(ctx: functions.Context, members: dict[str, dict], nodes) -> None:
    """Fill in the risk score of these members, where it is not known yet."""
    for node in nodes:
        member = members[node]
        if member["risk"] is None:
            try:
                member["risk"] = functions.call(ctx, "risk_score", node)
            except functions.FunctionError:
                member["risk"] = False


def _members(ctx: functions.Context, rule: Rule, definition: dict) -> dict[str, dict]:
    """Objects in the rule's set now: id -> {caption, schema, risk}.

    Risk scores are worked out here only when the rule filters on them;
    otherwise only for the objects that will raise alerts.
    """
    found = objectsets.evaluate(ctx, definition, None)["items"]
    ontology = ctx.store.ontology
    members = {}
    for item in found:
        if ontology.is_a(item["schema"], "Alert"):
            continue
        members[item["id"]] = {"caption": item["caption"], "schema": item["schema"], "risk": None}
    if rule.min_risk is not None:
        _score(ctx, members, list(members))
        members = {n: m for n, m in members.items() if m["risk"] and m["risk"]["score"] >= rule.min_risk}
    return members


def _reason(rule: Rule, member: dict) -> tuple[str, str, int | None]:
    """(severity, reason lines, risk score) for an alert."""
    risk = member["risk"]
    lines = [f"Entered the set of rule {rule.name!r}."]
    score = None
    if risk:
        score = risk["score"]
        lines.append(f"Risk score {score} ({risk['band']}).")
        lines += risk["reasons"]
    if rule.severity != "auto":
        severity = rule.severity
    else:
        severity = risk["band"] if risk else "medium"
    return severity, "\n".join(lines), score


def run(store: Store, defined: actions.Actions, name: str, dry_run: bool = False, baseline: bool = False,
        contexts: dict | None = None) -> dict:
    """Run one rule as its owner. Returns a report; `dry_run` writes nothing, `baseline` raises no alerts.

    `contexts` shares graphs between rules that run with the same visible datasets.
    """
    rule = get(store, name)
    if rule is None:
        raise RuleError(f"no rule {name!r}")
    started = now()
    report = {"rule": name, "owner": rule.owner, "ran_at": started, "status": "ok", "dry_run": dry_run,
              "baseline": baseline, "members": 0, "entered": 0, "left": 0, "alerts": [], "held_back": 0,
              "errors": []}
    if defined.rank(_role(store, rule.owner)) < defined.rank(MIN_ROLE):
        report.update(status="skipped", reason=f"its owner {rule.owner} is no longer an {MIN_ROLE} or above")
        return _record(store, rule, report, dry_run)
    try:
        definition = _resolve(store, rule.definition)
    except RuleError as exc:
        report.update(status="failed", reason=str(exc))
        return _record(store, rule, report, dry_run)

    view = security.view(store, rule.owner)
    contexts = contexts if contexts is not None else {}
    if view.visible not in contexts:
        contexts[view.visible] = functions.Context(view)
    ctx = contexts[view.visible]
    ctx.store = view
    members = _members(ctx, rule, definition)

    previous = {r["object_id"]: dict(r) for r in store.db.execute(
        "SELECT * FROM rule_members WHERE rule = ?", (name,))}
    inside = {i for i, r in previous.items() if r["left_at"] is None}
    entered = [i for i in members if i not in inside]
    left = sorted(inside - set(members))
    if not baseline and rule.severity == "auto" and len(entered) <= 5 * rule.max_alerts:
        _score(ctx, members, entered)  # to raise the riskiest first, with their reasons
    entered.sort(key=lambda i: (-((members[i]["risk"] or {}).get("score") or 0), members[i]["caption"] or ""))
    report.update(members=len(members), entered=len(entered), left=len(left))

    to_alert = [] if baseline else entered[:rule.max_alerts]
    held = [] if baseline else entered[rule.max_alerts:]
    if rule.severity == "auto":
        _score(ctx, members, to_alert)
    report["held_back"] = len(held)
    if dry_run:
        report["would_alert"] = [{"id": i, "caption": members[i]["caption"], "schema": members[i]["schema"],
                                  "severity": _reason(rule, members[i])[0],
                                  "risk": (members[i]["risk"] or {}).get("score")} for i in to_alert]
        return report

    # A rule's evidence (who is in its set, the risk score and its reasons) can draw on any
    # data its owner sees, so its alerts carry every marking of that data, not just their
    # subject's. Otherwise an alert raised because of an STR would tell a kyc-only analyst
    # that the STR exists.
    marked = security.dataset_markings(store)
    alert_markings = sorted(set().union(*(marked.get(d, set()) for d in view.visible or ())))
    report["markings"] = alert_markings
    alerts: dict[str, str] = {}
    for node in to_alert:
        severity, reason, score = _reason(rule, members[node])
        params = {"subject": node, "rule": name, "severity": severity, "reason": reason}
        if score is not None:
            params["risk_score"] = score
        try:
            result = actions.run(store, defined, "raise-alert", params, rule.owner, markings=alert_markings)
        except actions.ActionError as exc:
            report["errors"].append(f"{node}: {exc}")
            continue
        alerts[node] = result["created"][0]
        report["alerts"].append({"alert": result["created"][0], "subject": node, "severity": severity})

    stamp = now()
    with store.transaction():
        for node in entered:
            if node in held or (not baseline and node not in alerts):
                continue  # raised next time
            store.db.execute(
                "INSERT INTO rule_members (rule, object_id, entered_at, left_at, alert_id) VALUES (?, ?, ?, NULL, ?) "
                "ON CONFLICT (rule, object_id) DO UPDATE SET entered_at = excluded.entered_at, left_at = NULL, "
                "alert_id = excluded.alert_id", (name, node, stamp, alerts.get(node)))
        store.db.executemany("UPDATE rule_members SET left_at = ? WHERE rule = ? AND object_id = ?",
                             [(stamp, name, node) for node in left])
    return _record(store, rule, report, dry_run)


def _record(store: Store, rule: Rule, report: dict, dry_run: bool) -> dict:
    if not dry_run:
        summary = {k: v for k, v in report.items() if k != "alerts"}
        summary["alerts"] = len(report["alerts"])
        with store.transaction():
            store.db.execute("UPDATE rules SET last_run = ?, last_report = ? WHERE name = ?",
                             (report["ran_at"], json.dumps(summary), rule.name))
    return report


def run_all(store: Store, defined: actions.Actions | None = None, dry_run: bool = False) -> list[dict]:
    """Run every enabled rule. Rules that see the same datasets share one graph."""
    defined = defined or actions.Actions.load(store.ontology)
    contexts: dict = {}
    reports = []
    for rule in all_rules(store):
        if rule.enabled:
            reports.append(run(store, defined, rule.name, dry_run=dry_run, contexts=contexts))
    return reports


def summary(reports: list[dict]) -> str:
    """One line for the end of a load: how many rules ran and what they raised."""
    if not reports:
        return ""
    raised = sum(len(r["alerts"]) for r in reports)
    held = sum(r["held_back"] for r in reports)
    problems = [r for r in reports if r["status"] != "ok" or r["errors"]]
    text = f"Alert rules: {len(reports)} run, {raised} new alert(s)"
    if held:
        text += f", {held} held back for the next run"
    if problems:
        text += f"; {len(problems)} with problems (see `rules`)"
    return text + "."
