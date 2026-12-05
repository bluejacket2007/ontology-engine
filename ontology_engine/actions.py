"""Action types: governed, audited changes to the ontology. Defined in actions.yaml.

Running an action:
1. checks the user's role against the action's `min_role`,
2. validates and converts its parameters (objects must exist and be of the
   right type; PANs, GSTINs, dates and enums must be valid),
3. runs its submission criteria (functions that can block it),
4. works out the markings of what it writes: the action type's own, any the
   user adds, and those of every object it touches. The user must hold them
   all,
5. applies its edits in one transaction, to the `analyst` dataset (or a
   marked one such as `analyst+fiu`), with the run id as the record id of
   every statement it writes,
6. writes the run to the audit log (`action_runs`), with its markings.

It runs on the store as the user may see it (security.view), so objects the
user cannot see are not objects at all to it.

A rejected submission is logged too, with the reason. A supervisor can
revert an applied run: its statements are removed and any values it replaced
are restored. Reverting is refused while a later run still builds on what
this one created.
"""

from __future__ import annotations

import getpass
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import yaml

from . import functions, india, resolve, security
from .ingest.builder import GraphBuilder
from .model import Dataset, Node, make_id
from .schema import Ontology, Property, SchemaError
from .store import Store, now

DEFAULT_PATH = Path(__file__).with_name("actions.yaml")
ANALYST = Dataset(
    id="analyst",
    title="Analyst actions",
    publisher="This deployment's analysts",
    reliability="B",
    snapshot=False,
)
BUILTINS = ("user", "role", "today", "now", "run")
MARKING_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def analyst_dataset(markings) -> Dataset:
    """The analyst dataset for writes with these markings: `analyst`, or e.g. `analyst+fiu+kyc`."""
    markings = sorted(set(markings))
    if not markings:
        return ANALYST
    return Dataset(id="+".join([ANALYST.id, *markings]), title=f"Analyst actions, marked {', '.join(markings)}",
                   publisher=ANALYST.publisher, reliability=ANALYST.reliability, snapshot=False)


def is_analyst(dataset: str) -> bool:
    return dataset == ANALYST.id or dataset.startswith(ANALYST.id + "+")
SPECIAL_TYPES = {"object", "relationship", "entity_type"}


class ActionError(ValueError):
    """An action that was not applied, with every reason why."""

    def __init__(self, message: str, problems: list[str] | None = None):
        super().__init__(message)
        self.problems = problems or []
        self.run_id: str | None = None

    def __str__(self) -> str:
        text = super().__str__()
        return f"{text}: {'; '.join(self.problems)}" if self.problems else text


@dataclass(frozen=True)
class Parameter:
    name: str
    type: str
    required: bool = False
    default: object = None
    values: tuple[str, ...] = ()
    object_type: tuple[str, ...] = ()
    description: str = ""
    redact: str = ""  # "aadhaar": log the value masked if it is an Aadhaar number

    def describe(self) -> dict:
        return {k: (list(v) if isinstance(v, tuple) else v) for k, v in self.__dict__.items()}


@dataclass(frozen=True)
class ActionType:
    name: str
    title: str
    description: str
    min_role: str
    parameters: dict[str, Parameter]
    criteria: tuple[dict, ...] = ()
    edits: tuple[dict, ...] = ()
    function: str | None = None
    revertible: bool = True
    markings: tuple[str, ...] = ()

    def describe(self) -> dict:
        return {
            "name": self.name, "title": self.title, "description": self.description,
            "min_role": self.min_role, "revertible": self.revertible, "markings": list(self.markings),
            "parameters": [p.describe() for p in self.parameters.values()],
        }


INTERPOLATE = re.compile(r"\$\{(\w+)(\|upper)?\}")


def _templates(value: object) -> list[str]:
    """Every $reference inside an edit or criterion, including ${name} inside text."""
    if isinstance(value, str):
        if value.startswith("$") and not value.startswith("${"):
            return [value[1:]]
        return [m.group(1) for m in INTERPOLATE.finditer(value)]
    if isinstance(value, dict):
        return [ref for v in value.values() for ref in _templates(v)]
    if isinstance(value, list):
        return [ref for v in value for ref in _templates(v)]
    return []


class Actions:
    """The action types and roles, checked against the ontology."""

    def __init__(self, data: dict, ontology: Ontology):
        self.version = str(data.get("version", ""))
        self.roles = [role["name"] for role in data["roles"]]
        self.role_descriptions = {role["name"]: role.get("description", "") for role in data["roles"]}
        self.markings: dict[str, str] = {m["name"]: m.get("description", "") for m in data.get("markings") or []}
        self.types: dict[str, ActionType] = {}
        for name, spec in data["actions"].items():
            params = {}
            for pname, pspec in (spec.get("parameters") or {}).items():
                pspec = dict(pspec)
                object_type = pspec.pop("object_type", ())
                pspec["object_type"] = (object_type,) if isinstance(object_type, str) else tuple(object_type)
                pspec["values"] = tuple(pspec.get("values", ()))
                params[pname] = Parameter(name=pname, **pspec)
            self.types[name] = ActionType(
                name=name,
                title=spec.get("title", name),
                description=spec.get("description", ""),
                min_role=spec["min_role"],
                parameters=params,
                criteria=tuple(spec.get("criteria") or ()),
                edits=tuple(spec.get("edits") or ()),
                function=spec.get("function"),
                revertible=bool(spec.get("revertible", True)),
                markings=tuple(spec.get("markings") or ()),
            )
        self._check(ontology)

    @classmethod
    def load(cls, ontology: Ontology, path: Path | str = DEFAULT_PATH) -> Actions:
        with open(path, encoding="utf-8") as fh:
            return cls(yaml.safe_load(fh), ontology)

    def _check(self, ontology: Ontology) -> None:
        from .schema import PROPERTY_TYPES

        for name in self.markings:
            if not MARKING_NAME.match(name):
                raise SchemaError(f"marking {name!r}: lower-case letters, digits and _, starting with a letter")
        for action in self.types.values():
            where = f"action {action.name}"
            for marking in action.markings:
                if marking not in self.markings:
                    raise SchemaError(f"{where}: unknown marking {marking}")
            if action.min_role not in self.roles:
                raise SchemaError(f"{where}: unknown role {action.min_role}")
            if bool(action.edits) == bool(action.function):
                raise SchemaError(f"{where}: needs either edits or a function")
            if action.function and action.function not in ACTION_FUNCTIONS:
                raise SchemaError(f"{where}: unknown function {action.function}")
            for p in action.parameters.values():
                if p.type not in PROPERTY_TYPES | SPECIAL_TYPES:
                    raise SchemaError(f"{where}.{p.name}: unknown type {p.type}")
                for type_name in p.object_type + (p.values if p.type == "entity_type" else ()):
                    ontology.entity_type(type_name)
                for rel in p.values if p.type == "relationship" else ():
                    ontology.relationship(rel)
            known = set(action.parameters) | set(BUILTINS)
            for edit in action.edits:
                if "as" in edit:
                    known.add(edit["as"])
            for item in (*action.edits, *action.criteria):
                for ref in _templates(item):
                    if ref not in known:
                        raise SchemaError(f"{where}: unknown reference ${ref}")
            for edit in action.edits:
                for key, check in (("create", ontology.entity_type), ("link", ontology.relationship)):
                    if key in edit and not str(edit[key]).startswith("$"):
                        check(edit[key])
            for criterion in action.criteria:
                name = criterion["function"]
                if name not in functions.REGISTRY and name not in CHECKS:
                    raise SchemaError(f"{where}: unknown criterion function {name}")

    def rank(self, role: str | None) -> int:
        return self.roles.index(role) if role in self.roles else -1

    def allowed(self, role: str | None, action: ActionType) -> bool:
        return self.rank(role) >= self.rank(action.min_role)

    def for_object(self, ontology: Ontology, schema: str) -> list[tuple[ActionType, str]]:
        """Actions with an object parameter that accepts `schema`, and that parameter's name."""
        found = []
        for action in self.types.values():
            for p in action.parameters.values():
                if p.type == "object" and any(ontology.is_a(schema, t) for t in p.object_type):
                    found.append((action, p.name))
                    break
        return found


# --- Users ------------------------------------------------------------------------

def ensure_users(store: Store) -> None:
    """Make the person who first uses a database its admin, so a new install works."""
    if store.db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None:
        with store.transaction():
            store.db.execute("INSERT INTO users (name, role, created_at, created_by) VALUES (?, 'admin', ?, ?)",
                             (getpass.getuser(), now(), "first use"))


def role_of(store: Store, user: str) -> str | None:
    ensure_users(store)
    row = store.db.execute("SELECT role FROM users WHERE name = ?", (user,)).fetchone()
    return row["role"] if row else None


def users(store: Store) -> list[dict]:
    ensure_users(store)
    return [dict(r) for r in store.db.execute("SELECT * FROM users ORDER BY name")]


def set_user(store: Store, actions: Actions, by: str, name: str, role: str) -> None:
    """Add a user or change their role. Only admins may."""
    if actions.rank(role_of(store, by)) < actions.rank("admin"):
        raise ActionError(f"only an admin can manage users; {by} is {role_of(store, by) or 'not a user'}")
    if role not in actions.roles:
        raise ActionError(f"unknown role {role!r}; roles are {', '.join(actions.roles)}")
    if not re.match(r"^[\w.@-]{1,64}$", name):
        raise ActionError("a user name is up to 64 letters, digits and . _ @ -")
    before = role_of(store, name)
    with store.transaction():
        store.db.execute(
            "INSERT INTO users (name, role, created_at, created_by) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (name) DO UPDATE SET role = excluded.role", (name, role, now(), by))
        security.log(store, by, "role set", name, f"{before or 'new user'} -> {role}")


# --- Running ----------------------------------------------------------------------

def _resolve(template: object, env: dict) -> object:
    """A $reference's value, text with ${name} (or ${name|upper}) filled in, or a literal."""
    if not isinstance(template, str):
        return template
    if template.startswith("$") and not template.startswith("${"):
        return env.get(template[1:])

    def fill(match: re.Match) -> str:
        text = "" if env.get(match.group(1)) is None else str(env[match.group(1)])
        return text.upper() if match.group(2) else text

    return " ".join(INTERPOLATE.sub(fill, template).split())


def _empty(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _parameters(store: Store, action: ActionType, raw: dict) -> dict:
    values, problems = {}, []
    for name in raw:
        if name not in action.parameters:
            problems.append(f"unknown parameter {name!r}")
    for name, p in action.parameters.items():
        value = raw.get(name)
        if _empty(value):
            value = p.default
        if _empty(value):
            if p.required:
                problems.append(f"{name} is required")
            values[name] = None
            continue
        text = str(value).strip()
        if p.type == "object":
            entity = store.entity(text)
            if entity is None or not entity["current"]:
                problems.append(f"{name}: no current object {text!r}")
            elif p.object_type and not any(store.ontology.is_a(entity["schema"], t) for t in p.object_type):
                problems.append(f"{name}: {text} is a {entity['schema']}, not a {' or '.join(p.object_type)}")
            values[name] = text
        elif p.type in ("relationship", "entity_type"):
            if text not in p.values:
                problems.append(f"{name}: {text!r} is not one of {', '.join(p.values)}")
            values[name] = text
        else:
            try:
                values[name] = Property(name, p.type, values=p.values).clean(text)
            except SchemaError as exc:
                problems.append(str(exc))
    if problems:
        raise ActionError("invalid parameters", problems)
    return values


def _redacted(action: ActionType | None, raw: dict) -> dict:
    """Parameters as the audit log keeps them: Aadhaar numbers masked."""
    shown = {k: v for k, v in raw.items() if not _empty(v)}
    for name, value in shown.items():
        p = action.parameters.get(name) if action else None
        if p and p.redact == "aadhaar":
            digits = re.sub(r"[\s-]", "", str(value))
            if india.AADHAAR_RE.match(digits):
                shown[name] = f"XXXX XXXX {digits[-4:]}"
    return shown


def _in_unit_interval(value: object = None) -> str | None:
    if value is None:
        return None
    return None if 0 <= float(value) <= 1 else f"confidence must be between 0 and 1, not {value}"


CHECKS: dict[str, Callable[..., str | None]] = {"in_unit_interval": _in_unit_interval}


def _criteria(ctx: functions.Context, action: ActionType, env: dict) -> None:
    for criterion in action.criteria:
        name = criterion["function"]
        if "object" in criterion:
            obj = _resolve(criterion["object"], env)
            if obj is None:
                continue
            problem = functions.call(ctx, name, obj)
        else:
            args = {k: _resolve(v, env) for k, v in criterion.items() if k not in ("function", "message")}
            problem = CHECKS[name](**args)
        if problem:
            raise ActionError(criterion.get("message") or str(problem))


@dataclass
class Run:
    """What an action's edits or function work with while it is applied."""

    store: Store
    action: ActionType
    env: dict
    id: str
    builder: GraphBuilder = field(default_factory=GraphBuilder)
    values: list[tuple[str, str, object, bool]] = field(default_factory=list)  # subject, prop, value, replace
    message: str = ""
    markings: frozenset[str] = frozenset()

    @property
    def user(self) -> str:
        return self.env["user"]


def _edits(run: Run) -> None:
    for i, edit in enumerate(run.action.edits):
        if "when" in edit and _empty(_resolve(edit["when"], run.env)):
            continue
        props = {k: _resolve(v, run.env) for k, v in (edit.get("props") or {}).items()}
        props = {k: v for k, v in props.items() if not _empty(v)}
        if "create" in edit:
            schema = _resolve(edit["create"], run.env)
            node = Node(make_id(f"analyst-{schema.lower()}", run.id, i), schema)
            for prop, value in props.items():
                node.add(prop, value)
            run.builder.emit(node, run.id)
            if "as" in edit:
                run.env[edit["as"]] = node.id
        elif "link" in edit:
            confidence = _resolve(edit.get("confidence", 1), run.env)
            run.builder.link(
                _resolve(edit["link"], run.env), _resolve(edit["from"], run.env), _resolve(edit["to"], run.env),
                run.id, confidence=float(1 if _empty(confidence) else confidence),
                valid_from=_resolve(edit.get("valid_from"), run.env),
                key=str(_resolve(edit.get("key", ""), run.env) or ""), **props,
            )
        else:
            replace = "set" in edit
            target = _resolve(edit["set"] if replace else edit["add"], run.env)
            for prop, value in props.items():
                run.values.append((target, prop, value, replace))


def _apply(run: Run) -> dict:
    """Write a run's changes. Raises ActionError, leaving the caller to roll back."""
    try:
        if run.action.function:
            run.message = ACTION_FUNCTIONS[run.action.function](run) or ""
        else:
            _edits(run)
    except (ValueError, KeyError) as exc:
        if isinstance(exc, ActionError):
            raise
        raise ActionError(str(exc.args[0] if exc.args else exc)) from None

    replaced: list[dict] = []
    dataset = analyst_dataset(run.markings)
    # Other analyst datasets this user sees: a value set here replaces theirs too.
    others = tuple(d for d in sorted(run.store.visible or ()) if is_analyst(d) and d != dataset.id)
    with run.store.ingest(dataset, log_run=False) as writer:
        security.ensure_dataset_markings(run.store, dataset.id, run.markings, run.user)
        # Everything under this run's id, so reverting it removes all of it.
        for node, _ in run.builder.nodes.values():
            writer.node(node, run.id)
        for link, _ in run.builder.links.values():
            writer.link(link, run.id)
        if writer.problems:
            raise ActionError("the ontology does not allow this", list(writer.problems))
        for subject, prop, value, replace in run.values:
            try:
                replaced += writer.value(subject, prop, value, run.id, replace, also_in=others)
            except SchemaError as exc:
                raise ActionError(str(exc)) from None
    links = [run.store.edge_key(link.schema, link.source, link.target, link.key)[0]
             for link, _ in run.builder.links.values()]
    return {
        "created": [node.id for node, _ in run.builder.nodes.values() if node.id.startswith("analyst-")],
        "nodes": list(run.builder.nodes),
        "links": links,
        "values": [[s, p, str(v)] for s, p, v, _ in run.values],
        "replaced": replaced,
        "dataset": dataset.id,
        "markings": sorted(run.markings),
    }


def _log(store: Store, run_id: str, action: str, user: str, role: str | None, params: dict,
         submitted: str, status: str, message: str, edits: dict | None = None, markings=()) -> None:
    store.db.execute(
        "INSERT INTO action_runs (id, action, run_by, role, params, submitted_at, status, message, edits) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, action, user, role, json.dumps(params, ensure_ascii=False), submitted, status, message,
         json.dumps(edits) if edits is not None else None),
    )
    store.db.executemany("INSERT OR IGNORE INTO action_run_markings (run_id, marking) VALUES (?, ?)",
                         [(run_id, m) for m in sorted(set(markings))])


def object_markings(store: Store, entity_id: str) -> set[str]:
    """Markings of the visible datasets that say an object exists: what writes about it inherit."""
    marked = security.dataset_markings(store)
    found: set[str] = set()
    for r in store.db.execute(
            f"SELECT DISTINCT s.dataset FROM statements s WHERE s.subject_id = ? AND s.prop = '$schema' "
            f"AND {store.vis()}", (entity_id,)):
        found |= marked.get(r["dataset"], set())
    return found


def _inherited(store: Store, action: ActionType | None, raw: dict) -> set[str]:
    """Markings of the objects an action's parameters name, for those the user can see."""
    found: set[str] = set()
    for name, p in (action.parameters.items() if action else ()):
        value = raw.get(name)
        if p.type == "object" and not _empty(value) and store.sees(str(value).strip()):
            found |= object_markings(store, str(value).strip())
    return found


def run(store: Store, actions: Actions, name: str, params: dict, user: str,
        graph: Callable | None = None, markings=()) -> dict:
    """Apply an action. Returns the run's id, message and changes, or raises ActionError.

    `markings` are added to what the run writes; the user must hold them.
    """
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    submitted = now()
    store = security.view(store, user)
    action = actions.types.get(name)
    role = role_of(store, user)
    logged = _redacted(action, params)
    held = security.user_markings(store, user)
    requested = {str(m).strip() for m in markings or () if str(m).strip()}
    run_markings = set(action.markings if action else ()) | requested | _inherited(store, action, params)
    try:
        if action is None:
            raise ActionError(f"unknown action {name!r}")
        if role is None:
            raise ActionError(f"unknown user {user!r}; an admin can add them")
        if not actions.allowed(role, action):
            raise ActionError(f"{name} needs the {action.min_role} role or above; {user} is {role}")
        unknown = sorted(requested - set(actions.markings))
        if unknown:
            raise ActionError(f"unknown marking(s) {', '.join(unknown)}; markings are {', '.join(actions.markings)}")
        missing = sorted(run_markings - held)
        if missing:
            raise ActionError(f"what {name} writes would be marked {', '.join(sorted(run_markings))}, "
                              f"and {user} does not hold {', '.join(missing)}")
        values = _parameters(store, action, params)
        env = {**values, "user": user, "role": role, "today": date.today().isoformat(), "now": submitted,
               "run": run_id}
        _criteria(functions.Context(store, graph), action, env)
        current = Run(store, action, env, run_id, markings=frozenset(run_markings))
        with store.transaction():
            edits = _apply(current)
            message = current.message or f"{action.title}: done"
            _log(store, run_id, name, user, role, logged, submitted, "applied", message, edits, run_markings)
    except ActionError as exc:
        exc.run_id = run_id
        with store.transaction():
            _log(store, run_id, name, user, role, logged, submitted, "rejected", str(exc), markings=run_markings)
        raise
    return {"run": run_id, "status": "applied", "message": message, **edits}


def revert(store: Store, actions: Actions, run_id: str, user: str) -> dict:
    """Undo an applied run: remove what it wrote and restore what it replaced."""
    role = role_of(store, user)
    if actions.rank(role) < actions.rank("supervisor"):
        raise ActionError(f"reverting needs the supervisor role; {user} is {role or 'not a user'}")
    row = store.db.execute("SELECT * FROM action_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None or not run_markings(store, run_id) <= security.user_markings(store, user):
        raise ActionError(f"no run {run_id}")
    if row["status"] != "applied" or row["action"] == "revert":
        raise ActionError(f"{run_id} is {row['status']}, not an applied action")
    action = actions.types.get(row["action"])
    if action is not None and not action.revertible:
        raise ActionError(f"{row['action']} cannot be reverted; use its opposite action instead")
    edits = json.loads(row["edits"] or "{}")
    for created in edits.get("created", []):
        later = store.db.execute(
            "SELECT id FROM action_runs WHERE status = 'applied' AND submitted_at > ? AND id != ? "
            "AND (params LIKE ? OR edits LIKE ?) ORDER BY submitted_at",
            (row["submitted_at"], run_id, f"%{created}%", f"%{created}%")).fetchall()
        if later:
            raise ActionError(f"later runs build on {created}; revert them first: "
                              + ", ".join(r["id"] for r in later))
    revert_id = f"run-{uuid.uuid4().hex[:12]}"
    with store.transaction():
        written = json.loads(row["edits"] or "{}").get("dataset", ANALYST.id)
        subjects = [r["subject_id"] for r in store.db.execute(
            "SELECT DISTINCT subject_id FROM statements WHERE dataset = ? AND record_id = ?", (written, run_id))]
        store.db.execute("DELETE FROM statements WHERE dataset = ? AND record_id = ?", (written, run_id))
        for statement in edits.get("replaced", []):
            columns = ", ".join(statement)
            store.db.execute(f"INSERT OR REPLACE INTO statements ({columns}) VALUES ({', '.join('?' * len(statement))})",
                             list(statement.values()))
        store.cleanup(subjects)
        stamp = now()
        store.db.execute("UPDATE action_runs SET status = 'reverted', reverted_by = ?, reverted_at = ? WHERE id = ?",
                         (user, stamp, run_id))
        message = f"reverted {run_id} ({row['action']} by {row['run_by']})"
        _log(store, revert_id, "revert", user, role, {"run": run_id}, stamp, "applied", message,
             markings=run_markings(store, run_id))
    return {"run": revert_id, "status": "applied", "message": message, "removed": len(subjects)}


def run_markings(store: Store, run_id: str) -> set[str]:
    return {r["marking"] for r in store.db.execute("SELECT marking FROM action_run_markings WHERE run_id = ?",
                                                   (run_id,))}


def log(store: Store, limit: int = 50, user: str | None = None, action: str | None = None) -> list[dict]:
    """The audit log, newest first: the runs whose markings the store's viewer holds."""
    sql, args = "SELECT * FROM action_runs WHERE 1 = 1", []
    if user:
        sql += " AND run_by = ?"
        args.append(user)
    if action:
        sql += " AND action = ?"
        args.append(action)
    sql += " ORDER BY submitted_at DESC"
    marked: dict[str, set[str]] = {}
    for r in store.db.execute("SELECT run_id, marking FROM action_run_markings"):
        marked.setdefault(r["run_id"], set()).add(r["marking"])
    rows = []
    for row in store.db.execute(sql, args):
        if len(rows) >= limit:
            break
        if not store.may_see(marked.get(row["id"], ())):
            continue
        item = dict(row)
        item["markings"] = sorted(marked.get(row["id"], ()))
        item["params"] = json.loads(item["params"])
        item["edits"] = json.loads(item["edits"]) if item["edits"] else None
        if item["edits"]:
            # Values a run replaced may come from more tightly marked datasets than the
            # run itself; revert reads them from the database, so the log shows only how many.
            item["edits"]["replaced"] = len(item["edits"].get("replaced") or [])
        rows.append(item)
    return rows


# --- Function-backed actions --------------------------------------------------------

def _add_identifier(run: Run) -> str:
    entity, kind, value, ifsc = (run.env[k] for k in ("entity", "kind", "value", "ifsc"))
    if kind == "bank_account":
        if not ifsc:
            raise ActionError("a bank account needs the branch IFSC")
        run.builder.bank_account(entity, value, ifsc, run.id)
        return f"Added bank account {value} at {ifsc}"
    found, node_id = run.builder.india_identifier(entity, value, run.id, kind)
    node = run.builder.nodes[node_id][0]
    shown = node.first("value") or node.first("address") or value
    return f"Added {IDENTIFIER_LABELS.get(found, found)} {shown}"


IDENTIFIER_LABELS = {"pan": "PAN", "gstin": "GSTIN", "cin": "CIN", "upi": "UPI ID", "aadhaar": "Aadhaar"}


def _decide(run: Run, confirm: bool) -> str:
    left, right = run.env["left"], run.env["right"]
    pairs = {(r["left_id"], r["right_id"]) for r in resolve.candidates(run.store, status=None)}
    pair = (left, right) if (left, right) in pairs else (right, left) if (right, left) in pairs else None
    if pair is None:
        raise ActionError(f"no proposed match between {left} and {right}; run propose-matches first")
    resolve.decide(run.store, [pair], confirm, run.user)
    return f"{'Confirmed' if confirm else 'Rejected'} {pair[0]} = {pair[1]}"


def _raise_alert(run: Run) -> str:
    subject, rule = run.env["subject"], run.env["rule"]
    caption = (run.store.entity(subject) or {}).get("caption") or subject
    node = Node(make_id("analyst-alert", run.id, 0), "Alert")
    node.add("name", f"{rule}: {caption}")
    for prop in ("severity", "rule", "risk_score"):
        node.add(prop, run.env.get(prop))
    for line in str(run.env["reason"]).splitlines():
        node.add("reason", line.strip())
    node.add("status", "open")
    node.add("raised_date", run.env["today"])
    node.add("raised_by", run.user)
    run.builder.emit(node, run.id)
    run.builder.link("ALERT_ON", node.id, subject, run.id)
    return f"Raised an alert on {caption}"


def _escalate_alert(run: Run) -> str:
    alert = run.env["alert"]
    entity = run.store.entity(alert) or {}
    subjects = [l["other_id"] for l in run.store.links(alert) if l["schema"] == "ALERT_ON" and l["direction"] == "out"]
    reasons = [s.value for s in entity.get("statements", ()) if s.prop == "reason"]
    case = Node(make_id("analyst-case", run.id, 0), "Case")
    case.add("name", run.env.get("title") or entity.get("caption") or alert)
    case.add("status", "open")
    case.add("priority", run.env.get("priority"))
    case.add("agency", run.env.get("agency"))
    case.add("summary", "\n".join(reasons) or None)
    case.add("opened_by", run.user)
    case.add("opened_date", run.env["today"])
    run.builder.emit(case, run.id)
    run.builder.link("CASE_EVIDENCE", case.id, alert, run.id)
    for subject in subjects:
        run.builder.link("CASE_SUBJECT", case.id, subject, run.id, role="subject", reason=f"Escalated from alert {alert}")
    for prop, value in (("status", "escalated"), ("decided_by", run.user), ("decided_date", run.env["today"])):
        run.values.append((alert, prop, value, True))
    return "Opened a case from the alert"


ACTION_FUNCTIONS: dict[str, Callable[[Run], str]] = {
    "add_identifier": _add_identifier,
    "raise_alert": _raise_alert,
    "escalate_alert": _escalate_alert,
    "confirm_match": lambda run: _decide(run, True),
    "reject_match": lambda run: _decide(run, False),
}
