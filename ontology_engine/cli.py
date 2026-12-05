"""Command line: python -m ontology_engine <command>. Run with -h for the list."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path

from . import actions, functions, lineage, objectsets, resolve, rules, security
from .graph import Graph, Hit
from .ingest import mapped, ofac, opensanctions, un
from .names import comparison_key
from .schema import Ontology, SchemaError
from .store import Store

DEFAULT_DB = Path("data/ctf.db")
DEFAULT_OFAC_DIR = Path("data/raw/ofac")
DEFAULT_UN_DIR = Path("data/raw/un")
DEFAULT_OS_DIR = Path("data/raw/opensanctions")


def _ids(ids: list[str]) -> str:
    """'ofac-7264 = un-QDi.080' for records merged together."""
    return " = ".join(ids)


def _label(graph: Graph, node_id: str) -> str:
    return f"{graph.caption(node_id)} [{graph.schema(node_id)}] ({_ids(graph.members(node_id))})"


def _sources(datasets: list[str], show: bool) -> str:
    return f"  [{', '.join(datasets)}]" if show else ""


def _print_path(graph: Graph, start: str, hit: Hit, indent: str = "    ") -> None:
    print(f"{indent}{_label(graph, graph.canonical(start))}")
    for step in hit.path:
        arrow = f"-[{step.edge}]->" if step.forward else f"<-[{step.edge}]-"
        confidence = f"  (confidence {step.confidence:.2f})" if step.confidence < 1 else ""
        print(f"{indent}  {arrow} {_label(graph, step.node)}{confidence}")


def _open(args) -> Store:
    """The database as the --as user may see it: datasets with markings they do not hold are left out."""
    if not args.db.exists():
        sys.exit(f"No database at {args.db}. Run ingest-ofac first.")
    return security.view(Store(args.db), args.user)


def _system(args) -> Store:
    """The whole database, for security administration."""
    if not args.db.exists():
        sys.exit(f"No database at {args.db}.")
    return Store(args.db)


def _require(graph: Graph, node_id: str) -> str:
    if node_id not in graph.nodes:
        sys.exit(f"No current entity {node_id!r}. Use search to find ids.")
    return node_id


def cmd_schema(args) -> int:
    ontology = Ontology.load()
    if args.type:
        entity = ontology.entity_type(args.type)
        print(f"{entity.name}{' (abstract)' if entity.abstract else ''}: {entity.description}".rstrip(": "))
        print(f"  is a: {' > '.join(ontology.ancestors(entity.name))}")
        print("  properties:")
        for name, prop in ontology.properties(entity.name).items():
            flags = ", ".join(f for f, on in (("multi", prop.multi), ("required", prop.required)) if on)
            print(f"    {name}: {prop.type}{f' ({flags})' if flags else ''}  {prop.description}".rstrip())
        print("  relationships:")
        for role, rel in ontology.relationships_for(entity.name):
            if role == "source":
                print(f"    -[{rel.name}]-> {', '.join(rel.target)}")
            else:
                print(f"    <-[{rel.name}]- {', '.join(rel.source)}")
        return 0

    def tree(name: str, depth: int) -> None:
        entity = ontology.entities[name]
        print(f"{'  ' * depth}{name}{' (abstract)' if entity.abstract else ''}")
        for child in ontology.entities.values():
            if child.parent == name:
                tree(child.name, depth + 1)

    print(f"Ontology {ontology.version}\n\nValue types:")
    for name, description in ontology.value_types.items():
        print(f"  {name}: {description}")
    print("\nEntity types:")
    for root in (e.name for e in ontology.entities.values() if e.parent is None):
        tree(root, 1)
    print("\nRelationships:")
    for rel in ontology.relationships.values():
        print(f"  {rel.name}: {', '.join(rel.source)} -> {', '.join(rel.target)}"
              f"{' (symmetric)' if rel.symmetric else ''}")
    return 0


def cmd_fetch_ofac(args) -> int:
    for name, size in ofac.fetch(args.dir):
        print(f"{args.dir / name}: {size:,} bytes")
    return 0


def _print_report(report: dict, source: str, selection: str) -> None:
    counts = report["counts"]
    print(f"Selected {report['entries_selected']:,} of {report['entries_in_file']:,} {source} entries "
          f"({selection}).")
    print(f"Wrote {counts.get('nodes', 0):,} nodes and {counts.get('links', 0):,} links; "
          f"rejected {counts.get('nodes_rejected', 0)} nodes and {counts.get('links_rejected', 0)} links.")
    if report["problems"]:
        print(f"\n{len(report['problems'])} kinds of dropped value. Most common:")
        for message, n in list(report["problems"].items())[:10]:
            print(f"  {n:5}  {message}")


def _codes(text: str) -> list[str] | None:
    return None if text.lower() == "all" else [code.strip() for code in text.split(",")]


def _after_load(store: Store, args) -> None:
    """New data is what brings objects into a rule's set, so every load ends by running the rules."""
    if getattr(args, "no_rules", False):
        return
    line = rules.summary(rules.run_all(store))
    if line:
        print(f"\n{line}")


def cmd_ingest_ofac(args) -> int:
    programs = _codes(args.programs)
    with Store(args.db) as store:
        report = ofac.ingest(store, args.dir, programs)
        _after_load(store, args)
    _print_report(report, "OFAC", f"programs: {', '.join(report['programs']) if programs else 'all'}")
    if report["unparsed_remarks"]:
        print("\nRemarks kept only as notes (first two words, count):")
        for words, n in report["unparsed_remarks"].items():
            print(f"  {n:5}  {words}")
    return 0


def cmd_fetch_un(args) -> int:
    path, size = un.fetch(args.dir)
    print(f"{path}: {size:,} bytes")
    return 0


def cmd_ingest_un(args) -> int:
    lists = _codes(args.lists)
    with Store(args.db) as store:
        report = un.ingest(store, args.file, lists)
        _after_load(store, args)
    _print_report(report, "UN", f"lists: {', '.join(report['lists']) if lists else 'all'}")
    return 0


def _pair_label(store: Store, entity_id: str) -> str:
    entity = store.entity(entity_id)
    return f"{entity['caption']} [{entity['schema']}] ({entity_id})" if entity else entity_id


def cmd_propose_matches(args) -> int:
    with _open(args) as store:
        summary = resolve.propose(store, args.left, args.right, args.min_score)
    print(f"{summary['proposals']} proposals for {summary['entities compared']} {args.left} records "
          f"({summary['new']} new, {summary['dropped']} pending ones dropped):")
    for band in ("score >= 0.95", "0.85 to 0.95", "below 0.85"):
        print(f"  {summary.get(band, 0):5}  {band}")
    print("\nReview them with: matches. Decide with: decide confirm|reject LEFT RIGHT")
    return 0


def cmd_matches(args) -> int:
    with _open(args) as store:
        status = None if args.status == "all" else args.status
        rows = resolve.candidates(store, status, args.min_score, args.limit)
        for row in rows:
            decided = f" by {row['decided_by']}" if row["decided_by"] else ""
            print(f"{row['score']:.2f}  {row['status']}{decided}")
            print(f"      {_pair_label(store, row['left_id'])}")
            print(f"    ~ {_pair_label(store, row['right_id'])}")
            for reason in row["evidence"]:
                print(f"        {reason}")
    if not rows:
        print("No proposals match.")
    return 0


def cmd_decide(args) -> int:
    confirm = args.decision == "confirm"
    with _open(args) as store:
        if args.left and args.right:
            pairs = [(args.left, args.right)]
        elif args.min_score is not None and not args.left:
            pairs = [(r["left_id"], r["right_id"])
                     for r in resolve.candidates(store, "pending", args.min_score)]
        else:
            sys.exit("Give LEFT and RIGHT ids, or --min-score to decide every pending proposal above it.")
        try:
            done = resolve.decide(store, pairs, confirm, args.by)
        except KeyError as exc:
            sys.exit(str(exc.args[0]))
    print(f"{'Confirmed' if confirm else 'Rejected'} {done} proposal(s) as {args.by}.")
    return 0


def cmd_stats(args) -> int:
    with _open(args) as store:
        counts = store.counts()
    for dataset in counts["datasets"]:
        print(f"{dataset['id']}: {dataset['title']} (reliability {dataset['reliability']}), "
              f"last ingested {dataset['last_run_finished']}")
    print(f"\n{counts['statements']:,} statements")
    if counts["matches"]:
        print("Match review queue: " + ", ".join(f"{n:,} {status}" for status, n in counts["matches"].items()))
    for heading in ("entities", "edges"):
        print(f"\n{heading.capitalize()}:")
        for schema, n in counts[heading].items():
            print(f"  {n:7,}  {schema}")
    return 0


def cmd_search(args) -> int:
    with _open(args) as store:
        index = store.name_index()
        groups = store.same_as_groups()
        seen: set[str] = set()
        shown = 0
        for match in index.search(args.name, limit=len(index), threshold=args.threshold):
            ids = groups.get(match.key, [match.key])
            if ids[0] in seen:  # merged records are one result, at their best score
                continue
            seen.add(ids[0])
            schema, caption = store.summary(ids)
            if args.type and not store.ontology.is_a(schema, args.type):
                continue
            # Name the alias that matched, unless it is the caption in another word order.
            via = "" if comparison_key(match.name) == comparison_key(caption) else f'  via "{match.name}"'
            print(f"{match.score:.2f}  {caption} [{schema}] ({_ids(ids)}){via}")
            shown += 1
            if shown >= args.limit:
                break
    if not shown:
        print("No matches.")
    return 0


def cmd_show(args) -> int:
    with _open(args) as store:
        record = store.merged(args.id)
    if record is None:
        sys.exit(f"No entity {args.id!r}.")
    # With more than one source, each fact is tagged with the datasets that give it.
    tagged = len({s.dataset for _, s in record["sources"]}) > 1
    status = "" if record["current"] else "  (no longer asserted by any source)"
    print(f"{record['caption']} [{record['schema']}] ({_ids(record['ids'])}){status}")
    for member, s in record["sources"]:
        where = f" ({member})" if len(record["ids"]) > 1 else ""
        print(f"  source: {s.dataset} record {s.record_id or '-'}{where}, first seen {s.first_seen[:10]}, "
              f"last seen {s.last_seen[:10]}")
    for merge in record["merges"]:
        decided = merge["props"]
        print(f"  merged: {merge['member']} = {merge['other_id']}, confirmed by "
              f"{', '.join(decided.get('decided_by', ['?']))} (match score {', '.join(decided.get('score', ['?']))})")
    print()
    for value in record["values"]:
        notes = [] if value["confidence"] == 1 else [f"confidence {value['confidence']:.2f}"]
        if not value["current"]:
            notes.append("no longer in source")
        suffix = f"  ({', '.join(notes)})" if notes else ""
        print(f"  {value['prop']}: {value['value']}{_sources(value['datasets'], tagged)}{suffix}")
    links = record["links"]
    if links:
        print("\nLinks:")
    for link in links:
        arrow = f"-[{link['schema']}]->" if link["direction"] == "out" else f"<-[{link['schema']}]-"
        props = "; ".join(f"{k}: {', '.join(v)}" for k, v in link["props"].items() if k != "notes")
        notes = [props] if props else []
        if link["valid_from"]:
            notes.append(f"since {link['valid_from']}")
        if link["confidence"] < 1:
            notes.append(f"confidence {link['confidence']:.2f}")
        if not link["current"]:
            notes.append("no longer in source")
        suffix = f"  ({'; '.join(notes)})" if notes else ""
        print(f"  {arrow} {link['other_caption']} [{link['other_schema']}] ({_ids(link['other_ids'])})"
              f"{_sources(link['datasets'], tagged)}{suffix}")
    return 0


def cmd_network(args) -> int:
    with _open(args) as store:
        graph = Graph(store)
    start = _require(graph, args.id)
    hits = graph.network(start, args.hops)
    print(f"{len(hits)} nodes within {args.hops} hop(s) of {_label(graph, graph.canonical(start))}:")
    for hit in hits:
        last = hit.path[-1]
        arrow = f"-[{last.edge}]->" if last.forward else f"<-[{last.edge}]-"
        print(f"  {hit.distance}  {arrow} {_label(graph, hit.node)}")
    return 0


def cmd_path(args) -> int:
    with _open(args) as store:
        graph = Graph(store)
    hit = graph.path(_require(graph, args.source), _require(graph, args.target), args.hops)
    if hit is None:
        print(f"No path within {args.hops} hops (countries, cities and sanctions programs are not "
              "traveled through).")
        return 1
    print(f"Path of {hit.distance} hop(s), confidence {hit.confidence:.2f}:")
    _print_path(graph, args.source, hit)
    return 0


def cmd_exposure(args) -> int:
    with _open(args) as store:
        graph = Graph(store)
    start = _require(graph, args.id)
    hits = graph.exposure(start, args.hops)
    if not hits:
        print(f"No designated entity within {args.hops} hops.")
        return 0
    for hit in hits[: args.limit]:
        programs = ", ".join(sorted(graph.caption(p).split(":")[0] for p in graph.designations[hit.node]))
        kinds = ", ".join(sorted(graph.kinds(hit.node))).replace("_", " ")
        print(f"{hit.distance} hop(s), confidence {hit.confidence:.2f}: "
              f"{_label(graph, hit.node)}, listed under {programs} ({kinds})")
        if hit.distance:
            _print_path(graph, start, hit)
    if len(hits) > args.limit:
        print(f"... and {len(hits) - args.limit} more (use --limit).")
    return 0


# --- India data -------------------------------------------------------------------

def cmd_fetch_opensanctions(args) -> int:
    for path, size in opensanctions.fetch(args.dir, args.names or opensanctions.INDIA):
        print(f"{path}: {size:,} bytes")
    print(f"\nLicence: {opensanctions.LICENSE}")
    return 0


def cmd_ingest_opensanctions(args) -> int:
    names = args.names or opensanctions.INDIA
    with Store(args.db) as store:
        report = opensanctions.ingest_reference(store)
        print(f"India reference: {report['counts'].get('nodes', 0)} states, union territories and country")
        for name in names:
            path = args.dir / f"{name}.ftm.json"
            if not path.exists():
                print(f"\n{name}: no file at {path}; run fetch-opensanctions {name}")
                continue
            report = opensanctions.ingest(store, name, path)
            print(f"\n{name}:")
            _print_report(report, "OpenSanctions", name)
            if report.get("types_inferred_from_pan"):
                inferred = ", ".join(f"{n:,} {t}" for t, n in report["types_inferred_from_pan"].items())
                print(f"Typed from their PAN's holder code: {inferred}.")
            if report.get("unmapped_schemas"):
                print(f"Not mapped: {report['unmapped_schemas']}")
        _after_load(store, args)
    return 0


# --- Mapped files and lineage ----------------------------------------------------------

def _short(sha: str | None) -> str:
    return (sha or "")[:12]


def cmd_ingest_csv(args) -> int:
    with Store(args.db) as store:
        try:
            mapping = mapped.Mapping.load(args.mapping, store.ontology)
            report = mapped.ingest(store, mapping, args.file, args.user, dry_run=args.dry_run)
        except mapped.MappingError as exc:
            sys.exit(str(exc))
    rows, source = report["rows"], report["source"]
    print(f"{mapping.dataset.id} ({'snapshot' if mapping.dataset.snapshot else 'incremental'}) <- {source['name']} "
          f"(sha256 {_short(source['sha256'])}), mapping {report['mapping']['name']} "
          f"(sha256 {_short(report['mapping']['sha256'])})")
    if rows["read"]:
        print(f"Read {rows['read']:,} rows: {rows['accepted']:,} accepted, {rows['rejected']:,} rejected.")
    for heading, counts, samples, detail in (
        ("Rejected rows", report.get("rejected"), report.get("rejected_samples"), "reason"),
        ("Invalid values, dropped", report.get("invalid_values"), report.get("invalid_samples"), "problem"),
    ):
        if counts:
            print(f"\n{heading}:")
            for what, n in counts.items():
                print(f"  {n:5}  {what}")
            for sample in (samples or [])[:5]:
                where = f"{sample['value']}: " if "value" in sample else ""
                print(f"         row {sample['row']}: {where}{sample[detail]}")
    if report.get("duplicate_samples"):
        print("\nRepeated keys:")
        for sample in report["duplicate_samples"][:5]:
            key = ", ".join(f"{k}={v}" for k, v in sample["key"].items())
            print(f"  row {sample['row']} repeats row {sample['same_as_row']} ({key})")
    if report.get("not_applicable"):
        print("\nValues the row's type has no property for, left out:")
        for what, n in report["not_applicable"].items():
            print(f"  {n:5}  {what}")
    if report.get("unresolved_refs"):
        print(f"\nReferences to objects not in the database: {report['unresolved_refs']}")
    if report["expectations"]:
        print("\nChecks:")
        for check in report["expectations"]:
            print(f"  {'pass' if check['passed'] else 'FAIL':4}  {check['check']} {check['limit']}: {check['observed']}")
    counts = report.get("counts") or {}
    if report["status"] == "applied":
        print(f"\nWrote {counts.get('nodes', 0):,} nodes and {counts.get('links', 0):,} links "
              f"(rejected {counts.get('nodes_rejected', 0)} and {counts.get('links_rejected', 0)}).")
        for message, n in list((report.get("problems") or {}).items())[:10]:
            print(f"  {n:5}  {message}")
        print(f"Applied: run #{report['run']}.")
        with Store(args.db) as store:
            _after_load(store, args)
        return 0
    if report["status"] == "dry-run":
        print(f"\nDry run: would write {counts.get('nodes', 0):,} nodes and {counts.get('links', 0):,} links. "
              "Nothing was written.")
        return 0
    print("\nFailed, nothing written" + (f" (logged as run #{report['run']})" if report.get("run") else "") + ":")
    for reason in report["failed"]:
        print(f"  {reason}")
    return 1


def cmd_runs(args) -> int:
    with _open(args) as store:
        found = lineage.runs(store, args.dataset, args.limit)
    for run in found:
        source, rows = run["source"], run["rows"]
        what = (f"{source['name']} sha256 {_short(source['sha256'])}  {rows['accepted']:,}/{rows['read']:,} rows"
                if source else f"{run['counts'].get('nodes', 0):,} nodes, {run['counts'].get('links', 0):,} links")
        by = f"  by {run['run_by']}" if run["run_by"] else ""
        print(f"{run['started'][:19]}  #{run['run']:<4} {run['dataset']:24} {run['status']:8} {what}{by}")
        for reason in run["failed"]:
            print(f"      {reason}")
    if not found:
        print("No ingest runs" + (f" for {args.dataset}." if args.dataset else "."))
    return 0


def _run_label(run: dict | None) -> str:
    if run is None:
        return "run not found"
    if run["kind"] == "action":
        return f"action {run['action']} {run['run']} by {run['run_by']}, {run['started'][:16]}"
    where = f", {run['file']} sha256 {_short(run['sha256'])}" if run.get("file") else ""
    mapping = f", mapping {run['mapping']}" if run.get("mapping") else ""
    by = f", by {run['run_by']}" if run.get("run_by") else ""
    return f"ingest run #{run['run']} {run['started'][:16]}{where}{mapping}{by}"


def cmd_lineage(args) -> int:
    with _open(args) as store:
        found = lineage.trace(store, args.id)
    if found is None:
        sys.exit(f"No entity {args.id!r}.")
    print(f"{found['caption']} [{found['schema']}] ({found['id']}){'' if found['current'] else '  (not current)'}")
    for heading, items in (("Facts", found["facts"]), ("Links", found["links"])):
        print(f"\n{heading}:")
        groups: dict[tuple, list[dict]] = {}
        for item in items:
            run = item["run"]
            key = (item["dataset"], item["record_id"], run["kind"] if run else None, run["run"] if run else None)
            groups.setdefault(key, []).append(item)
        for (dataset, record_id, _, _), group in groups.items():
            print(f"  {dataset}, record {record_id or '-'}: {_run_label(group[0]['run'])}")
            for item in group:
                stale = "" if item["current"] else "  (no longer stated)"
                if heading == "Links":
                    arrow = f"-[{item['schema']}]->" if item["direction"] == "out" else f"<-[{item['schema']}]-"
                    print(f"      {arrow} {item['other_caption']} ({item['other_id']}){stale}")
                else:
                    prop = "type" if item["prop"] == "$schema" else item["prop"]
                    print(f"      {prop} = {item['value']}{stale}")
    return 0


# --- Kinetic layer: users, actions, functions, object sets ----------------------------

def _pairs(items: list[str]) -> dict[str, str]:
    """key=value arguments as a dict."""
    found = {}
    for item in items:
        if "=" not in item:
            sys.exit(f"Expected key=value, got {item!r}.")
        key, value = item.split("=", 1)
        found[key.strip()] = value.strip()
    return found


def _actions(store: Store) -> actions.Actions:
    return actions.Actions.load(store.ontology)


def cmd_users(args) -> int:
    with _open(args) as store:
        if args.name:
            try:
                actions.set_user(store, _actions(store), args.user, args.name, args.role or "analyst")
            except actions.ActionError as exc:
                sys.exit(str(exc))
            print(f"{args.name} is now {args.role or 'analyst'}.")
        held = security.all_user_markings(store)
        for user in actions.users(store):
            marks = ", ".join(sorted(held.get(user["name"], ()))) or "none"
            password = "can sign in" if security.has_password(store, user["name"]) else "no password"
            print(f"  {user['name']}: {user['role']}, markings {marks}, {password} "
                  f"(added {user['created_at'][:10]} by {user['created_by']})")
    return 0


def cmd_passwd(args) -> int:
    with _system(args) as store:
        actions.ensure_users(store)
        try:
            if args.clear:
                security.clear_password(store, args.user, args.name)
                print(f"{args.name} can no longer sign in; their sessions are ended.")
                return 0
            if args.stdin:
                password = sys.stdin.readline().rstrip("\r\n")
            else:
                password = getpass.getpass(f"New password for {args.name}: ")
                if getpass.getpass("Again: ") != password:
                    sys.exit("The passwords differ; nothing changed.")
            security.set_password(store, args.user, args.name, password)
        except security.SecurityError as exc:
            sys.exit(str(exc))
    print(f"Password set for {args.name}. They can sign in to the web app (serve); their other sessions are ended.")
    return 0


def cmd_markings(args) -> int:
    with _system(args) as store:
        defined = _actions(store)
        actions.ensure_users(store)
        command = args.command_ or "list"
        if command != "list":
            if not (args.target and args.marking):
                sys.exit(f"Usage: markings {command} {'USER' if command in ('grant', 'revoke') else 'DATASET'} MARKING")
            change = {"grant": security.grant, "revoke": security.revoke,
                      "mark": security.mark_dataset, "unmark": security.unmark_dataset}[command]
            try:
                change(store, defined, args.user, args.target, args.marking)
            except security.SecurityError as exc:
                sys.exit(str(exc))
            done = {"grant": f"{args.target} now holds {args.marking}",
                    "revoke": f"{args.target} no longer holds {args.marking}",
                    "mark": f"{args.target} is now marked {args.marking}",
                    "unmark": f"{args.target} is no longer marked {args.marking}"}[command]
            print(f"{done}. Logged in the security log.")
            return 0
        holders = security.all_user_markings(store)
        datasets = security.dataset_markings(store)
        print("Markings (defined in actions.yaml). A user sees a dataset only if they hold all its markings.")
        for name, description in defined.markings.items():
            print(f"\n  {name}: {description}")
            users = sorted(u for u, held in holders.items() if name in held)
            marked = sorted(d for d, held in datasets.items() if name in held)
            print(f"    held by: {', '.join(users) or 'nobody'}")
            print(f"    datasets: {', '.join(marked) or 'none'}")
        mine = sorted(security.user_markings(store, args.user))
        print(f"\n{args.user} holds: {', '.join(mine) or 'none'}")
    return 0


def cmd_security_log(args) -> int:
    with _system(args) as store:
        if actions.role_of(store, args.user) != "admin":
            sys.exit(f"The security log is for admins; {args.user} is {actions.role_of(store, args.user) or 'not a user'}.")
        rows = security.events(store, args.limit)
    for row in rows:
        target = f" {row['target']}" if row["target"] else ""
        detail = f"  ({row['detail']})" if row["detail"] else ""
        print(f"{row['at'][:19]}  {row['actor']}: {row['event']}{target}{detail}")
    if not rows:
        print("Nothing logged yet.")
    return 0


def cmd_actions(args) -> int:
    ontology = Ontology.load()
    defined = actions.Actions.load(ontology)
    if args.name:
        action = defined.types.get(args.name) or sys.exit(f"No action {args.name!r}.")
        marked = f"; writes data marked {', '.join(action.markings)}" if action.markings else ""
        print(f"{action.name}: {action.title} (needs {action.min_role}{marked})")
        if action.description:
            print(f"  {action.description}")
        for p in action.parameters.values():
            kind = f"object ({' or '.join(p.object_type)})" if p.type == "object" else p.type
            extras = [x for x in ("required" if p.required else "", f"default {p.default}" if p.default is not None else "") if x]
            choices = f" one of {', '.join(p.values)}" if p.values else ""
            print(f"    {p.name}: {kind}{choices}{' (' + ', '.join(extras) + ')' if extras else ''}  {p.description}".rstrip())
        return 0
    for role in defined.roles:
        print(f"{role}: {defined.role_descriptions[role]}")
    print()
    for action in defined.types.values():
        print(f"  {action.name:18} {action.min_role:10} {action.title}")
    print("\nDetails: actions NAME. Run: act NAME key=value ...")
    return 0


def cmd_act(args) -> int:
    with _open(args) as store:
        try:
            marks = [m for m in (args.mark or "").split(",") if m.strip()]
            result = actions.run(store, _actions(store), args.name, _pairs(args.params), args.user, markings=marks)
        except actions.ActionError as exc:
            print(f"Rejected ({exc.run_id}): {exc}")
            return 1
    marked = f", marked {', '.join(result['markings'])}" if result.get("markings") else ""
    print(f"{result['message']} ({result['run']}{marked})")
    for created in result["created"]:
        print(f"  created {created}")
    return 0


def cmd_audit(args) -> int:
    with _open(args) as store:
        rows = actions.log(store, args.limit, args.by, args.action)
    for row in rows:
        params = ", ".join(f"{k}={v}" for k, v in row["params"].items())
        reverted = f", reverted by {row['reverted_by']}" if row["reverted_by"] else ""
        marked = f"  [{', '.join(row['markings'])}]" if row.get("markings") else ""
        print(f"{row['submitted_at'][:19]}  {row['id']}  {row['run_by']} ({row['role']})  {row['action']}  "
              f"{row['status']}{reverted}{marked}")
        print(f"      {params}")
        if row["message"]:
            print(f"      {row['message']}")
    if not rows:
        print("No actions yet.")
    return 0


def cmd_revert(args) -> int:
    with _open(args) as store:
        try:
            result = actions.revert(store, _actions(store), args.run_id, args.user)
        except actions.ActionError as exc:
            sys.exit(str(exc))
    print(f"{result['message'].capitalize()} ({result['run']}).")
    return 0


def cmd_fn(args) -> int:
    if not args.name:
        for fn in functions.REGISTRY.values():
            applies = f" [{', '.join(fn.applies_to)}]" if fn.applies_to else " [used by actions]"
            print(f"  {fn.name:20}{applies}  {fn.description}")
        return 0
    if not args.id:
        sys.exit("Give an object id.")
    with _open(args) as store:
        try:
            result = functions.call(functions.Context(store), args.name, args.id, **_pairs(args.options))
        except (functions.FunctionError, ValueError) as exc:
            sys.exit(str(exc))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def _definition(items: list[str]) -> dict:
    """Object set filters from key=value arguments, e.g. list_kinds=debarment state=GJ."""
    definition: dict = {}
    for key, value in _pairs(items).items():
        if key in ("datasets", "list_kinds", "ids", "patterns"):
            definition[key] = [v.strip() for v in value.split(",") if v.strip()]
        elif key == "exposed":
            definition[key] = int(value)
        elif key == "near":
            node, _, hops = value.partition(":")
            definition[key] = {"id": node, "hops": int(hops or 1)}
        elif key.startswith("props."):
            definition.setdefault("props", {})[key[len("props."):]] = value
        else:
            definition[key] = value
    return definition


def cmd_sets(args) -> int:
    with _open(args) as store:
        ctx = functions.Context(store)
        try:
            if args.command_ == "list":
                for saved in objectsets.all_sets(store):
                    print(f"  {saved['name']}: {json.dumps(saved['definition'])}  (by {saved['created_by']})")
                return 0
            if args.command_ == "save":
                defined = _actions(store)
                if defined.rank(actions.role_of(store, args.user)) < defined.rank("analyst"):
                    sys.exit("Saving object sets needs the analyst role.")
                objectsets.save(store, args.name, _definition(args.filters), args.user, args.description or "")
                print(f"Saved {args.name}.")
            if args.command_ == "delete":
                print("Deleted." if objectsets.delete(store, args.name) else "No such set.")
                return 0
            if args.command_ == "query":
                definition = _definition([args.name, *args.filters] if args.name else args.filters)
            else:
                saved = objectsets.get(store, args.name) or sys.exit(f"No object set {args.name!r}.")
                definition = saved["definition"]
            result = objectsets.evaluate(ctx, definition, args.limit)
        except (ValueError, SchemaError) as exc:
            sys.exit(str(exc))
    print(f"{result['count']:,} object(s):")
    for item in result["items"]:
        score = f"{item['score']:.2f}  " if "score" in item else ""
        kinds = f"  [{', '.join(item['kinds'])}]" if item["kinds"] else ""
        print(f"  {score}{item['caption']} [{item['schema']}] ({_ids(item['ids'])}){kinds}")
    return 0


SEVERITY_ORDER = {"high": 0, "elevated": 1, "medium": 2, "low": 3}


def _rule_line(rule: rules.Rule) -> str:
    extra = []
    if rule.min_risk is not None:
        extra.append(f"risk >= {rule.min_risk}")
    extra.append(f"severity {rule.severity}")
    state = "" if rule.enabled else "  DISABLED"
    return f"{rule.name}: {json.dumps(rule.definition)}, {', '.join(extra)}; owner {rule.owner}{state}"


def _print_rule_report(report: dict, show_subjects: bool) -> None:
    head = "Dry run of" if report["dry_run"] else "Baseline of" if report["baseline"] else "Ran"
    if report["status"] != "ok":
        print(f"{head} {report['rule']}: {report['status']}, {report.get('reason', '')}")
        return
    print(f"{head} {report['rule']} as {report['owner']}: {report['members']} in the set, {report['entered']} new, "
          f"{report['left']} left.")
    if report["dry_run"]:
        print(f"  Would raise {len(report['would_alert'])} alert(s)"
              + (f", hold back {report['held_back']}" if report["held_back"] else "") + ":")
        for item in report["would_alert"] if show_subjects else ():
            risk = f", risk {item['risk']}" if item["risk"] is not None else ""
            print(f"    {item['severity']:8} {item['caption']} [{item['schema']}] ({item['id']}){risk}")
        return
    if report["baseline"]:
        print(f"  Recorded {report['entered']} object(s) already in the set; only later arrivals raise alerts.")
        return
    print(f"  Raised {len(report['alerts'])} alert(s)"
          + (f"; {report['held_back']} held back for the next run" if report["held_back"] else "") + ".")
    for item in report["alerts"] if show_subjects else ():
        print(f"    {item['severity']:8} {item['alert']} on {item['subject']}")
    for error in report["errors"]:
        print(f"  Not raised: {error}")


def cmd_rules(args) -> int:
    command = args.command_ or "list"
    with _system(args) as store:
        defined = _actions(store)
        actions.ensure_users(store)
        try:
            if command == "list":
                found = rules.all_rules(store)
                for rule in found:
                    last = rule.last_report or {}
                    ran = (f"last run {rule.last_run[:16]}: {last.get('members', 0)} in the set, "
                           f"{last.get('alerts', 0)} alert(s) raised" if rule.last_run else "never run")
                    if last.get("status") not in (None, "ok"):
                        ran += f" ({last['status']}: {last.get('reason', '')})"
                    print(f"  {_rule_line(rule)}\n      {ran}")
                if not found:
                    print("No alert rules yet. Add one with: rules add NAME type=Person exposed=2 --min-risk 40")
                return 0
            if command == "add":
                if not args.name:
                    sys.exit("Usage: rules add NAME key=value ... [--min-risk N] [--severity S] [--from-now]")
                baseline = rules.save(store, defined, args.user, args.name, _definition(args.filters),
                                      args.description or "", args.min_risk, args.severity, args.max_alerts,
                                      args.from_now)
                print(f"Saved rule {args.name}, owned by {rules.get(store, args.name).owner}.")
                if baseline:
                    _print_rule_report(baseline, show_subjects=False)
                else:
                    print("It runs after every load, with `rules run`, or from the web app's Alerts page.")
                return 0
            if command == "run":
                names = [args.name] if args.name else [r.name for r in rules.all_rules(store) if r.enabled]
                contexts: dict = {}
                for name in names:
                    rule = rules.get(store, name) or sys.exit(f"No rule {name!r}.")
                    if rule.owner != args.user and defined.rank(actions.role_of(store, args.user)) < defined.rank("supervisor"):
                        sys.exit(f"Only {rule.owner} or a supervisor may run {name}.")
                    report = rules.run(store, defined, name, dry_run=args.dry_run, baseline=args.baseline,
                                       contexts=contexts)
                    _print_rule_report(report, show_subjects=rule.owner == args.user)
                if not names:
                    print("No enabled rules.")
                return 0
            if not args.name:
                sys.exit(f"Usage: rules {command} NAME")
            if command == "show":
                rule = rules.get(store, args.name) or sys.exit(f"No rule {args.name!r}.")
                print(_rule_line(rule))
                if rule.description:
                    print(f"  {rule.description}")
                print(f"  max {rule.max_alerts} alert(s) a run; created {rule.created_at[:16]}, changed {rule.updated_at[:16]}")
                print(f"  last run: {json.dumps(rule.last_report) if rule.last_report else 'never'}")
                return 0
            if command in ("enable", "disable"):
                rules.set_enabled(store, defined, args.user, args.name, command == "enable")
                print(f"{args.name} {command}d.")
                return 0
            if command == "delete":
                rules.delete(store, defined, args.user, args.name)
                print(f"Deleted {args.name}. Its alerts stay.")
                return 0
        except rules.RuleError as exc:
            sys.exit(str(exc))
    return 0


def cmd_alerts(args) -> int:
    with _open(args) as store:
        ctx = functions.Context(store)
        definition = {"type": "Alert"}
        if args.status != "all":
            definition["props"] = {"status": args.status}
        items = objectsets.evaluate(ctx, definition, None)["items"]
        found = []
        for item in items:
            values = {p: (store.values(item["id"], p) or [None])[0]
                      for p in ("severity", "rule", "raised_date", "status", "risk_score")}
            subject = next((l for l in store.links(item["id"]) if l["schema"] == "ALERT_ON"), None)
            found.append((item, values, subject))
    found.sort(key=lambda f: (SEVERITY_ORDER.get(f[1]["severity"], 9), -(float(f[1]["risk_score"] or 0)),
                              f[1]["raised_date"] or ""))
    for item, values, subject in found[:args.limit]:
        about = f"{subject['other_caption']} ({subject['other_id']})" if subject else "?"
        risk = f", risk {values['risk_score']}" if values["risk_score"] else ""
        print(f"  {values['severity'] or '?':8} {values['raised_date'] or ''}  {about}{risk}")
        print(f"           {values['rule']}  [{values['status']}]  {item['id']}")
    if not found:
        print(f"No {args.status if args.status != 'all' else ''} alerts.".replace("  ", " "))
    elif len(found) > args.limit:
        print(f"... and {len(found) - args.limit} more (--limit).")
    return 0


def cmd_serve(args) -> int:
    from .web.server import serve

    if not args.db.exists():
        sys.exit(f"No database at {args.db}.")
    serve(args.db, args.host, args.port, secure_cookies=args.https)
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(
        prog="python -m ontology_engine",
        description="Counter-terrorism financing ontology engine.",
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"database file (default {DEFAULT_DB})")
    parser.add_argument("--as", dest="user", default=getpass.getuser(),
                        help="user to act and read as: their role and markings apply (default: your login)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")

    p = sub.add_parser("schema", help="show the ontology, or one entity type in detail")
    p.add_argument("type", nargs="?")
    p.set_defaults(run=cmd_schema)

    p = sub.add_parser("fetch-ofac", help="download the current OFAC SDN list")
    p.add_argument("--dir", type=Path, default=DEFAULT_OFAC_DIR)
    p.set_defaults(run=cmd_fetch_ofac)

    p = sub.add_parser("ingest-ofac", help="load an OFAC SDN download into the database")
    p.add_argument("--dir", type=Path, default=DEFAULT_OFAC_DIR)
    p.add_argument("--programs", default=",".join(sorted(ofac.TERRORISM_PROGRAMS)),
                   help="comma-separated OFAC program codes, or 'all' (default: terrorism programs)")
    p.add_argument("--no-rules", action="store_true", help="do not run the alert rules afterwards")
    p.set_defaults(run=cmd_ingest_ofac)

    p = sub.add_parser("fetch-un", help="download the current UN Security Council consolidated list")
    p.add_argument("--dir", type=Path, default=DEFAULT_UN_DIR)
    p.set_defaults(run=cmd_fetch_un)

    p = sub.add_parser("ingest-un", help="load a UN consolidated list download into the database")
    p.add_argument("--file", type=Path, default=DEFAULT_UN_DIR / un.FILE)
    p.add_argument("--lists", default=",".join(sorted(un.TERRORISM_LISTS)),
                   help="comma-separated UN list names, or 'all' (default: Al-Qaida,Taliban)")
    p.add_argument("--no-rules", action="store_true", help="do not run the alert rules afterwards")
    p.set_defaults(run=cmd_ingest_un)

    p = sub.add_parser("propose-matches", help="queue likely SAME_AS matches between two datasets for review")
    p.add_argument("--left", default=un.DATASET.id)
    p.add_argument("--right", default=ofac.DATASET.id)
    p.add_argument("--min-score", type=float, default=resolve.MIN_SCORE)
    p.set_defaults(run=cmd_propose_matches)

    p = sub.add_parser("matches", help="list proposed matches with their evidence")
    p.add_argument("--status", default="pending", choices=["pending", "confirmed", "rejected", "all"])
    p.add_argument("--min-score", type=float, default=0.0)
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(run=cmd_matches)

    p = sub.add_parser("decide", help="confirm or reject proposed matches")
    p.add_argument("decision", choices=["confirm", "reject"])
    p.add_argument("left", nargs="?")
    p.add_argument("right", nargs="?")
    p.add_argument("--min-score", type=float,
                   help="instead of one pair, decide every pending proposal scoring at least this")
    p.add_argument("--by", default=getpass.getuser(), help="analyst name recorded with the decision")
    p.set_defaults(run=cmd_decide)

    p = sub.add_parser("stats", help="count what is in the database")
    p.set_defaults(run=cmd_stats)

    p = sub.add_parser("search", help="screen a name against every name and alias")
    p.add_argument("name")
    p.add_argument("--type", help="only entities of this type or its subtypes, e.g. Person")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--threshold", type=float, default=0.75, help="minimum similarity, 0 to 1")
    p.set_defaults(run=cmd_search)

    p = sub.add_parser("show", help="an entity's properties, sources and links")
    p.add_argument("id")
    p.set_defaults(run=cmd_show)

    p = sub.add_parser("network", help="nodes within N hops of an entity")
    p.add_argument("id")
    p.add_argument("--hops", type=int, default=1)
    p.set_defaults(run=cmd_network)

    p = sub.add_parser("path", help="shortest connection between two entities")
    p.add_argument("source")
    p.add_argument("target")
    p.add_argument("--hops", type=int, default=6)
    p.set_defaults(run=cmd_path)

    p = sub.add_parser("exposure", help="designated entities within N hops of an entity")
    p.add_argument("id")
    p.add_argument("--hops", type=int, default=3)
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(run=cmd_exposure)

    p = sub.add_parser("fetch-opensanctions", help="download OpenSanctions datasets (default: the India set)")
    p.add_argument("names", nargs="*", help=f"dataset names (default: {' '.join(opensanctions.INDIA)})")
    p.add_argument("--dir", type=Path, default=DEFAULT_OS_DIR)
    p.set_defaults(run=cmd_fetch_opensanctions)

    p = sub.add_parser("ingest-opensanctions", help="load OpenSanctions downloads, plus India's states and UTs")
    p.add_argument("names", nargs="*", help="dataset names (default: the India set)")
    p.add_argument("--dir", type=Path, default=DEFAULT_OS_DIR)
    p.add_argument("--no-rules", action="store_true", help="do not run the alert rules afterwards")
    p.set_defaults(run=cmd_ingest_opensanctions)

    p = sub.add_parser("ingest-csv", help="load a CSV file through a mapping (supervisors), e.g. a bank's customer file")
    p.add_argument("mapping", type=Path, help="the mapping (YAML): dataset, objects, links and checks")
    p.add_argument("file", type=Path, help="the CSV file")
    p.add_argument("--dry-run", action="store_true", help="run every check and report, but write nothing")
    p.add_argument("--no-rules", action="store_true", help="do not run the alert rules afterwards")
    p.set_defaults(run=cmd_ingest_csv)

    p = sub.add_parser("rules", help="alert rules: list, add, run, show, enable, disable or delete")
    p.add_argument("command_", nargs="?", choices=["list", "add", "run", "show", "enable", "disable", "delete"],
                   metavar="list|add|run|show|enable|disable|delete")
    p.add_argument("name", nargs="?")
    p.add_argument("filters", nargs="*", metavar="key=value",
                   help="for add: object set filters (as for sets), or set=SAVED_SET")
    p.add_argument("--min-risk", type=int, help="for add: only objects whose risk_score reaches this")
    p.add_argument("--severity", default="auto", help="for add: auto (from the risk score), low, medium, elevated or high")
    p.add_argument("--max-alerts", type=int, default=rules.DEFAULT_MAX_ALERTS, help="for add: most alerts a run raises")
    p.add_argument("--from-now", action="store_true", help="for add: alert only on objects that enter the set from now on")
    p.add_argument("--description")
    p.add_argument("--dry-run", action="store_true", help="for run: say what would be raised, write nothing")
    p.add_argument("--baseline", action="store_true", help="for run: record who is in the set, raise no alerts")
    p.set_defaults(run=cmd_rules)

    p = sub.add_parser("alerts", help="alerts you can see, most severe first")
    p.add_argument("--status", default="open", choices=["open", "dismissed", "escalated", "all"])
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(run=cmd_alerts)

    p = sub.add_parser("runs", help="ingest runs, newest first, with their files, checks and who ran them")
    p.add_argument("dataset", nargs="?")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(run=cmd_runs)

    p = sub.add_parser("lineage", help="which run, file and row each fact about an object came from")
    p.add_argument("id")
    p.set_defaults(run=cmd_lineage)

    p = sub.add_parser("users", help="list users, or add one / change their role (admins only)")
    p.add_argument("name", nargs="?")
    p.add_argument("role", nargs="?", help="viewer, analyst, supervisor or admin (default analyst)")
    p.set_defaults(run=cmd_users)

    p = sub.add_parser("passwd", help="set a user's web sign-in password (admins, or users for themselves)")
    p.add_argument("name")
    p.add_argument("--clear", action="store_true", help="remove the password and end the user's sessions (admins)")
    p.add_argument("--stdin", action="store_true", help="read the password from standard input, for scripts")
    p.set_defaults(run=cmd_passwd)

    p = sub.add_parser("markings", help="list markings, or grant/revoke them to users and mark/unmark datasets (admins)")
    p.add_argument("command_", nargs="?", choices=["list", "grant", "revoke", "mark", "unmark"],
                   metavar="list|grant|revoke|mark|unmark")
    p.add_argument("target", nargs="?", help="a user (grant, revoke) or a dataset (mark, unmark)")
    p.add_argument("marking", nargs="?")
    p.set_defaults(run=cmd_markings)

    p = sub.add_parser("security-log", help="sign-ins, password, role and marking changes, newest first (admins)")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(run=cmd_security_log)

    p = sub.add_parser("actions", help="list action types and roles, or show one action's parameters")
    p.add_argument("name", nargs="?")
    p.set_defaults(run=cmd_actions)

    p = sub.add_parser("act", help="run an action, e.g. act open-case title=\"Hawala ring\" priority=high")
    p.add_argument("name")
    p.add_argument("params", nargs="*", metavar="key=value")
    p.add_argument("--mark", help="markings to add to what it writes, e.g. le_sensitive (you must hold them)")
    p.set_defaults(run=cmd_act)

    p = sub.add_parser("audit", help="the action audit log, newest first")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--by", help="only this user's actions")
    p.add_argument("--action", help="only this action type")
    p.set_defaults(run=cmd_audit)

    p = sub.add_parser("revert", help="undo an applied action (supervisors)")
    p.add_argument("run_id")
    p.set_defaults(run=cmd_revert)

    p = sub.add_parser("fn", help="list functions, or run one on an object, e.g. fn risk_score nse-...")
    p.add_argument("name", nargs="?")
    p.add_argument("id", nargs="?")
    p.add_argument("options", nargs="*", metavar="key=value")
    p.set_defaults(run=cmd_fn)

    p = sub.add_parser("sets", help="object sets: query, save, show, list or delete saved queries")
    p.add_argument("command_", choices=["query", "save", "show", "list", "delete"], metavar="query|save|show|list|delete")
    p.add_argument("name", nargs="?", help="set name (for query: the first filter)")
    p.add_argument("filters", nargs="*", metavar="key=value",
                   help="type=, search=, datasets=a,b, list_kinds=a,b, state=GJ, exposed=N, near=ID:N, props.X=, "
                        "patterns=fan_in,pass_through (or any)")
    p.add_argument("--description")
    p.add_argument("--limit", type=int, default=25)
    p.set_defaults(run=cmd_sets)

    p = sub.add_parser("serve", help="the web app: Object Explorer, object pages, actions, cases, audit")
    p.add_argument("--host", default="127.0.0.1", help="interface to listen on (default: this computer only)")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--https", action="store_true",
                   help="served to browsers over HTTPS (behind a TLS proxy): send session cookies as Secure")
    p.set_defaults(run=cmd_serve)

    args = parser.parse_args(argv)
    return args.run(args)
