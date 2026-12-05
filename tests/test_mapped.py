"""Mapped CSV loads: the Demo Bank examples, data checks, lineage and permissions."""

import getpass
import json
import shutil
from pathlib import Path

import pytest
import yaml
from conftest import link, links, props

from ontology_engine import actions, cli, functions, lineage, security
from ontology_engine.ingest import mapped
from ontology_engine.schema import Ontology

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "demo_bank"
ME = getpass.getuser()


def load(store, name, csv_path=None, user=ME, dry_run=False):
    mapping = mapped.Mapping.load(EXAMPLES / f"{name}.yaml", store.ontology)
    return mapped.ingest(store, mapping, csv_path or EXAMPLES / f"{name}.csv", user, dry_run=dry_run)


def parse(store, spec):
    return mapped.Mapping.parse(spec, store.ontology, Path("test.yaml"), "test")


@pytest.fixture(autouse=True)
def cleared(store):
    """The Demo Bank datasets are marked kyc and fiu; the test user holds both."""
    defined = actions.Actions.load(Ontology.load())
    actions.ensure_users(store)
    for marking in ("kyc", "fiu"):
        security.grant(store, defined, ME, ME, marking)
    return defined


@pytest.fixture
def bank(store):
    """The three Demo Bank files, loaded in order; reports on `.reports`."""
    store.reports = {name: load(store, name) for name in ("customers", "transactions", "strs")}
    return store


def dataset_statements(store, dataset):
    return store.db.execute("SELECT COUNT(*) FROM statements WHERE dataset = ?", (dataset,)).fetchone()[0]


# --- The examples -------------------------------------------------------------------

def test_example_files_load(bank):
    customers, transactions, strs = (bank.reports[n] for n in ("customers", "transactions", "strs"))
    assert [r["status"] for r in bank.reports.values()] == ["applied"] * 3
    assert customers["rows"] == {"read": 10, "accepted": 9, "rejected": 1}
    assert customers["rejected"] == {"empty full_name": 1}
    assert customers["rejected_samples"] == [{"row": 11, "reason": "empty full_name"}]
    assert customers["invalid_values"] == {"customer.pan (pan)": 1, "customer.aadhaar (aadhaar)": 1}
    assert {s["row"] for s in customers["invalid_samples"]} == {9, 10}
    assert transactions["rows"]["accepted"] == 11 and strs["rows"]["accepted"] == 2
    assert all(check["passed"] for r in bank.reports.values() for check in r["expectations"])


def test_customers_become_typed_objects_with_identifiers(bank):
    ravi = props(bank, "demobank-cust-C001")
    assert ravi["name"] == {"Ravi Test Kumar"}
    assert ravi["birth_date"] == {"1985-04-12"}  # from 12-04-1985
    assert ravi["gender"] == {"male"}
    assert bank.entity("demobank-cust-C001")["schema"] == "Person"
    assert bank.entity("demobank-cust-C004")["schema"] == "Organization"  # Proprietorship
    assert bank.entity("demobank-cust-C005")["schema"] == "Company"
    assert bank.entity("demobank-cust-C006")["schema"] == "NonProfit"
    kinds = {schema for schema, _, _ in links(bank, "demobank-cust-C005")}
    assert {"HAS_IDENTIFIER", "HOLDS_ACCOUNT", "HAS_ADDRESS"} <= kinds
    others = {(schema, bank.entity(other)["schema"]) for schema, _, other in links(bank, "demobank-cust-C005")}
    assert {("HAS_IDENTIFIER", t) for t in ("PAN", "GSTIN", "CIN", "Email")} <= others
    # The address is placed in the state it names.
    address = next(o for s, _, o in links(bank, "demobank-cust-C005") if s == "HAS_ADDRESS")
    assert ("LOCATED_IN", "out", "region-in-mh") in links(bank, address)


def test_shared_identifiers_connect_customers(bank):
    ctx = functions.Context(bank)
    shared = {item["schema"]: {o["id"] for o in item["others"]}
              for item in functions.call(ctx, "shared_identifiers", "demobank-cust-C002")}
    # "+91 90000 00002" and "090000 00002" are one phone; the addresses differ only in case.
    assert shared == {"Phone": {"demobank-cust-C003"}, "Address": {"demobank-cust-C003"}}
    checks = {c["check"]: c["severity"] for c in functions.call(ctx, "identifier_checks", "demobank-cust-C004")}
    # A proprietorship trading on its owner's PAN: the same PAN as customer C001.
    assert checks["PAN shared"] == "warning" and checks["PAN holder type"] == "warning"


def test_transactions_link_accounts_and_upi_ids(bank):
    rohan_upi = next(o for s, _, o in links(bank, "demobank-cust-C007") if bank.entity(o)["schema"] == "UpiId")
    incoming = [l for l in bank.links(rohan_upi) if l["schema"] == "TRANSFERRED_TO" and l["direction"] == "in"]
    assert len(incoming) == 5
    one = next(l for l in incoming if l["props"].get("reference") == ["UPI630200001"])
    assert one["valid_from"] == "2026-11-02"
    assert one["props"]["amount"] == ["49000.00"]
    assert one["props"]["channel"] == ["upi"] and one["props"]["currency"] == ["INR"]
    # The customer file and the transaction file name the same account: one node.
    account = next(o for s, _, o in links(bank, "demobank-cust-C005") if s == "HOLDS_ACCOUNT")
    assert sum(1 for l in bank.links(account) if l["schema"] == "TRANSFERRED_TO" and l["direction"] == "in") == 3


def test_strs_raise_the_customers_risk_score(bank):
    risk = functions.call(functions.Context(bank), "risk_score", "demobank-cust-C007")
    assert risk["components"]["reports"] == 10
    assert "1 suspicious transaction report(s), +10" in risk["reasons"]
    report = props(bank, "demobank-str-2026-0001")
    assert report["report_type"] == {"str"} and report["date"] == {"2026-11-12"}
    assert link(bank, "demobank-str-2026-0001", "FILED_BY",
                next(o for s, _, o in links(bank, "demobank-str-2026-0001") if s == "FILED_BY"))


def test_reloading_an_incremental_file_changes_nothing(bank):
    before = bank.db.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    assert load(bank, "transactions")["status"] == "applied"
    assert bank.db.execute("SELECT COUNT(*) FROM edges").fetchone()[0] == before


def test_aadhaar_numbers_never_reach_the_store(bank):
    text = (EXAMPLES / "customers.csv").read_text(encoding="utf-8")
    numbers = {cell.replace(" ", "") for line in text.splitlines()[1:] for cell in [line.split(",")[7]] if cell}
    assert numbers
    dump = "\n".join(str(tuple(r)) for table in ("statements", "entities", "ingest_runs")
                     for r in bank.db.execute(f"SELECT * FROM {table}"))
    for number in numbers:
        assert number not in dump and f"{number[:4]} {number[4:8]} {number[8:]}" not in dump


# --- Checks ---------------------------------------------------------------------------

def test_snapshot_retires_customers_missing_from_the_next_file(bank, tmp_path):
    lines = (EXAMPLES / "customers.csv").read_text(encoding="utf-8").splitlines()
    smaller = tmp_path / "customers.csv"
    smaller.write_text("\n".join(l for l in lines if not l.startswith("C009,")) + "\n", encoding="utf-8")
    report = load(bank, "customers", smaller)
    assert report["status"] == "applied"
    assert bank.entity("demobank-cust-C009")["current"] is False  # kept as history
    assert bank.entity("demobank-cust-C001")["current"] is True
    # Transactions are their own dataset, so they are untouched.
    assert dataset_statements(bank, "demo_bank_transactions") > 0


def test_a_much_smaller_snapshot_is_refused(bank, tmp_path):
    lines = (EXAMPLES / "customers.csv").read_text(encoding="utf-8").splitlines()
    cut = tmp_path / "customers.csv"
    cut.write_text("\n".join(lines[:4]) + "\n", encoding="utf-8")  # header and three customers
    before = dataset_statements(bank, "demo_bank_customers")
    report = load(bank, "customers", cut)
    assert report["status"] == "failed"
    assert report["failed"][0].startswith("max_shrink: 3 rows against 9 in the last run")
    assert dataset_statements(bank, "demo_bank_customers") == before
    assert bank.entity("demobank-cust-C009")["current"] is True
    assert lineage.runs(bank, "demo_bank_customers")[0]["status"] == "failed"


def test_repeated_aadhaar_keys_are_masked_in_the_report(store, tmp_path):
    spec = yaml.safe_load((EXAMPLES / "customers.yaml").read_text(encoding="utf-8"))
    spec["expectations"]["unique"] = ["aadhaar"]
    text = (EXAMPLES / "customers.csv").read_text(encoding="utf-8")
    path = tmp_path / "customers.csv"
    path.write_text(text + text.splitlines()[1].replace("C001", "C011") + "\n", encoding="utf-8")
    report = mapped.ingest(store, parse(store, spec), path, ME)
    (sample,) = report["duplicate_samples"]
    assert sample["key"] == {"aadhaar": "XXXX XXXX 0019"}
    assert "2345 6789" not in json.dumps(report)


def test_a_failed_check_writes_nothing_and_is_logged(store, tmp_path):
    text = (EXAMPLES / "customers.csv").read_text(encoding="utf-8")
    duplicated = tmp_path / "customers.csv"
    duplicated.write_text(text + text.splitlines()[1] + "\n", encoding="utf-8")
    report = load(store, "customers", duplicated)
    assert report["status"] == "failed"
    assert report["failed"] == ["unique: 1 row(s) repeat a customer_id seen earlier in the file"]
    assert report["duplicate_samples"] == [{"row": 12, "same_as_row": 2, "key": {"customer_id": "C001"}}]
    assert store.db.execute("SELECT COUNT(*) FROM entities").fetchone()[0] == 0
    (run,) = lineage.runs(store)
    assert run["status"] == "failed" and run["source"]["name"] == "customers.csv" and run["run"] == report["run"]


def test_dry_run_checks_everything_and_writes_nothing(store):
    report = load(store, "customers", dry_run=True)
    assert report["status"] == "dry-run"
    assert report["counts"]["nodes"] > 0
    assert store.db.execute("SELECT COUNT(*) FROM statements").fetchone()[0] == 0
    assert lineage.runs(store) == []


def test_unknown_customers_in_an_str_file_fail_the_check(bank, tmp_path):
    bad = tmp_path / "strs.csv"
    bad.write_text("str_ref,filed_date,customer_id,account_number,ifsc,amount,grounds,filed_by_ifsc\n"
                   "2026-0009,14/11/2026,C999,,,100,test,\n", encoding="utf-8")
    report = load(bank, "strs", bad)
    assert report["status"] == "failed"
    assert report["rejected_samples"] == [{"row": 2, "reason": "subject: no object demobank-cust-C999"}]
    assert "max_unresolved_refs: 1 references to unknown objects in 1 rows, limit 0" in report["failed"]


def test_missing_columns_fail_before_reading(store, tmp_path):
    wrong = tmp_path / "transactions.csv"
    wrong.write_text("date;utr;amount\n01/11/2026;X1;5\n", encoding="utf-8")
    report = load(store, "transactions", wrong)
    assert report["status"] == "failed"
    assert "the file has no column" in report["failed"][0]
    assert "is the delimiter ',' right?" in report["failed"][0]


def test_a_transfer_without_a_receiver_is_rejected(store, tmp_path):
    lines = (EXAMPLES / "transactions.csv").read_text(encoding="utf-8").splitlines()
    path = tmp_path / "transactions.csv"
    path.write_text("\n".join([lines[0], "10/11/2026,UPI9,UPI,,,payer.one@xmplpay,,,,10.00,x"]) + "\n",
                    encoding="utf-8")
    report = load(store, "transactions", path)
    assert report["rejected"] == {"TRANSFERRED_TO: no to (credit_vpa or credit_account)": 1}
    assert report["status"] == "failed"  # max_rejected_rows: 0


# --- Lineage ----------------------------------------------------------------------------

def test_lineage_traces_facts_to_run_file_and_row(bank):
    found = lineage.trace(bank, "demobank-cust-C007")
    name = next(f for f in found["facts"] if f["prop"] == "name")
    assert name["dataset"] == "demo_bank_customers" and name["record_id"] == "cust C007"
    run = name["run"]
    assert run["file"] == "customers.csv" and run["mapping"] == "customers.yaml" and run["run_by"] == ME
    assert run["sha256"] == bank.reports["customers"]["source"]["sha256"]
    reported = next(l for l in found["links"] if l["schema"] == "REPORTED_IN")
    assert reported["record_id"] == "str 2026-0001" and reported["run"]["file"] == "strs.csv"


def test_lineage_of_analyst_edits_points_to_the_action(bank):
    defined = actions.Actions.load(Ontology.load())
    result = actions.run(bank, defined, "add-note", {"entity": "demobank-cust-C007", "note": "Called in"}, ME)
    note = next(f for f in lineage.trace(bank, "demobank-cust-C007")["facts"] if f["prop"] == "notes")
    assert note["run"]["kind"] == "action" and note["run"]["run"] == result["run"]
    assert note["run"]["action"] == "add-note"


def test_cli_ingest_runs_and_lineage(store, capsys):
    db = str(store.path)
    args = ["--db", db, "ingest-csv", str(EXAMPLES / "customers.yaml"), str(EXAMPLES / "customers.csv")]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "Read 10 rows: 9 accepted, 1 rejected." in out and "Applied: run #1." in out
    assert "row 9: customer.pan (pan): 'ZZTPN900' is not a PAN" in out
    assert cli.main(["--db", db, "runs"]) == 0
    assert "demo_bank_customers" in capsys.readouterr().out
    assert cli.main(["--db", db, "lineage", "demobank-cust-C001"]) == 0
    out = capsys.readouterr().out
    assert "record cust C001: ingest run #1" in out and "customers.csv sha256" in out


# --- Who may load what ---------------------------------------------------------------------

def test_loading_needs_a_supervisor(store):
    defined = actions.Actions.load(Ontology.load())
    actions.set_user(store, defined, ME, "asha", "analyst")
    actions.set_user(store, defined, ME, "vikram", "supervisor")
    with pytest.raises(mapped.MappingError, match="needs the supervisor role or above; asha is analyst"):
        load(store, "customers", user="asha")
    with pytest.raises(mapped.MappingError, match="vikram does not hold kyc"):
        load(store, "customers", user="vikram")
    security.grant(store, defined, ME, "vikram", "kyc")
    assert load(store, "customers", user="vikram")["run_by"] == "vikram"


def test_refuses_datasets_of_other_importers(india, tmp_path):
    spec = yaml.safe_load((EXAMPLES / "customers.yaml").read_text(encoding="utf-8"))
    spec["dataset"]["id"] = "ofac_sdn"
    with pytest.raises(mapped.MappingError, match="written by another importer"):
        mapped.ingest(india, parse(india, spec), EXAMPLES / "customers.csv", ME)


def test_two_mappings_cannot_share_a_snapshot_dataset(bank, tmp_path):
    other = tmp_path / "other.yaml"
    shutil.copy(EXAMPLES / "customers.yaml", other)
    mapping = mapped.Mapping.load(other, bank.ontology)
    with pytest.raises(mapped.MappingError, match="is loaded with customers.yaml"):
        mapped.ingest(bank, mapping, EXAMPLES / "customers.csv", ME)


# --- Linking to the lists -------------------------------------------------------------------

def test_a_customer_sharing_a_pan_with_a_debarred_entity_is_exposed(india, tmp_path):
    """The NSE fixture's debarred trader holds PAN ABCPE1234F; a bank customer presents it too."""
    path = tmp_path / "customers.csv"
    path.write_text("customer_id,constitution,full_name,pan,account_number,ifsc\n"
                    "K1,Individual,Test Customer,ABCPE1234F,123456,DEMO0000101\n", encoding="utf-8")
    spec = yaml.safe_load((EXAMPLES / "customers.yaml").read_text(encoding="utf-8"))
    for key in ("father_name", "birth_date", "gender"):
        del spec["objects"]["customer"]["properties"][key]
    customer = spec["objects"]["customer"]
    customer["identifiers"] = {"pan": "pan", "bank_account": {"column": "account_number", "ifsc": "ifsc"}}
    del customer["address"]
    report = mapped.ingest(india, parse(india, spec), path, ME)
    assert report["status"] == "applied"
    ctx = functions.Context(india)
    shared = functions.call(ctx, "shared_identifiers", "demobank-cust-K1")
    assert {o["id"] for item in shared for o in item["others"]} == {"nse-e1"}
    hits = functions.call(ctx, "exposure", "demobank-cust-K1")
    assert hits and hits[0]["distance"] == 2


# --- Mapping errors ------------------------------------------------------------------------

def minimal(**changes):
    spec = {
        "dataset": {"id": "test_set", "title": "Test", "snapshot": False},
        "objects": {"person": {"id": "t-{id}", "type": "Person", "properties": {"name": "name"}}},
    }
    spec.update(changes)
    return spec


@pytest.mark.parametrize("change, message", [
    ({"objects": {"p": {"id": "t-{id}", "type": "Persn"}}}, "unknown object type 'Persn'"),
    ({"objects": {"p": {"id": "t-{id}", "type": "constitution"}}}, "write {column: constitution"),
    ({"objects": {"p": {"id": "t-{id}", "type": "Agent"}}}, ""),  # Agent is storable
    ({"objects": {"p": {"id": "t-{id}", "type": "Thing"}}}, "Thing is abstract"),
    ({"objects": {"p": {"id": "t-{id}", "type": "Company", "properties": {"birth_date": "dob"}}}},
     "no Company has a property 'birth_date'"),
    ({"objects": {"p": {"id": "t-{id}", "type": "Person", "propertes": {}}}}, "unknown key(s) propertes"),
    ({"objects": {"p": {"id": "fixed", "type": "Person"}}}, "a template with at least one {column}"),
    ({"objects": {"a": {"identifier": "bank_account", "value": "acct"}}}, "a bank account needs ifsc"),
    ({"objects": {"a": {"identifier": "passport", "value": "x"}}}, "unknown kind 'passport'"),
    ({"objects": {"p": {"id": "t-{id}", "type": {"column": "kind", "map": {"i": "Persn"}}}},
      "links": [{"type": "OWNS", "from": "p", "to": "p"}]}, "unknown object type 'Persn'"),
    ({"objects": {"p": {"id": "t-{id}", "type": {"column": "kind", "map": {"yes": "Person"}}}}}, ""),
    ({"objects": {"p": {"id": "t-{id}", "type": {"column": "kind", "map": {True: "Person"}}}}}, "quote True"),
    ({"links": [{"type": "OWNS", "from": "person", "to": "nobody"}]}, "no object 'nobody'"),
    ({"links": [{"type": "BRANCH_OF", "from": "person", "to": "person"}]},
     "person is a Person; BRANCH_OF from must be a BankBranch"),
    ({"links": [{"type": "FAMILY_OF", "from": "person", "to": "person", "properties": {"amount": "x"}}]},
     "FAMILY_OF has no property 'amount'"),
    ({"expectations": {"max_rejected_rows": "lots"}}, "'lots' is not a count or a percentage"),
    ({"expectations": {"max_shrink": "10%"}}, "max_shrink: only for snapshot datasets"),
    ({"expectations": {"uniq": ["id"]}}, "unknown check 'uniq'"),
    ({"objects": {"p": {"id": "t-{uid}", "type": "Person", "identifiers": {"aadhaar": "uid"}}}},
     "objects.p: uid holds Aadhaar numbers"),
    ({"objects": {"p": {"id": "t-{id}", "type": "Person", "identifiers": {"aadhaar": "uid"},
                        "properties": {"notes": "uid"}}}}, "objects.p: uid holds Aadhaar numbers"),
    ({"objects": {"p": {"id": "t-{id}", "type": "Person", "identifiers": {"aadhaar": "uid"}}},
      "record_id": "row {uid}"}, "record_id: uid holds Aadhaar numbers"),
    ({"objects": {"p": {"id": "t-{id}", "type": "Person", "identifiers": {"aadhaar": "uid"}}}}, ""),
    ({"dataset": {"id": "analyst", "title": "x", "snapshot": False}}, "analyst is reserved"),
    ({"dataset": {"id": "test_set", "title": "x"}}, "dataset.snapshot: true if each file restates"),
])
def test_mapping_errors_name_the_problem(store, change, message):
    spec = minimal(**change)
    if not message:
        parse(store, spec)
        return
    with pytest.raises(mapped.MappingError) as error:
        parse(store, spec)
    assert any(message in p for p in error.value.problems), error.value.problems


def test_value_specs(store, tmp_path):
    spec = minimal(objects={"person": {
        "id": "t-{id}", "type": "Person",
        "properties": {
            "name": "{first} {last}",
            "alias": {"column": "aliases", "split": ";"},
            "birth_date": {"column": "born", "date": ["%d/%m/%Y", "%Y"]},
            "gender": {"column": "sex", "map": {"m": "male", "f": "female", "?": None}, "default": "other"},
            "notes": {"value": "loaded in a test"},
        }}})
    path = tmp_path / "people.csv"
    path.write_text("id,first,last,aliases,born,sex\n"
                    "1,Asha,Test,A. Test; Ashu ,05/01/1990,F\n"
                    "2,Ravi,,,1975,?\n"
                    "3/x,Rohan,Test,,31/02/1990,Z\n", encoding="utf-8")
    report = mapped.ingest(store, parse(store, spec), path, ME)
    assert report["status"] == "applied", report["failed"]
    assert props(store, "t-1") == {"name": {"Asha Test"}, "alias": {"A. Test", "Ashu"}, "birth_date": {"1990-01-05"},
                                   "gender": {"female"}, "notes": {"loaded in a test"}}
    assert props(store, "t-2") == {"name": {"Ravi"}, "birth_date": {"1975"}, "notes": {"loaded in a test"}}
    third = props(store, "t-3-x")  # "/" is not safe in an id
    assert third["gender"] == {"other"} and "birth_date" not in third
    assert report["invalid_values"] == {"person.birth_date (born)": 1}
