"""Markings (who sees what), how writes inherit them, and sign-in."""

import getpass
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from ontology_engine import actions, cli, functions, lineage, resolve, security
from ontology_engine.graph import Graph
from ontology_engine.ingest import mapped
from ontology_engine.model import Dataset, Link, Node
from ontology_engine.schema import Ontology

ME = getpass.getuser()
EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "demo_bank"
PASSWORD = "correct horse battery"


def as_(store, user):
    return security.view(store, user)


def act(store, defined, user, action, markings=(), **params):
    return actions.run(store, defined, action, params, user, markings=markings)


# --- Who sees what ---------------------------------------------------------------------

def test_marked_datasets_are_invisible_without_the_marking(bank):
    ravi, asha, vikram = as_(bank, "ravi"), as_(bank, "asha"), as_(bank, "vikram")
    assert ravi.entity("demobank-cust-C001") is None
    assert asha.entity("demobank-cust-C001")["caption"] == "Ravi Test Kumar"
    assert ravi.entity("nia-p1") is not None  # public lists stay visible to all
    assert "demobank-cust-C001" not in Graph(ravi).nodes
    assert not [m for m in ravi.name_index().search("Ravi Test Kumar", limit=5) if m.key.startswith("demobank")]
    assert not any(d["id"].startswith("demo_bank") for d in ravi.counts()["datasets"])
    # asha holds kyc, not fiu: she sees the customer but not the STR about them.
    assert asha.entity("demobank-str-2026-0001") is None
    assert "REPORTED_IN" not in {l["schema"] for l in asha.links("demobank-cust-C007")}
    assert functions.call(functions.Context(asha), "risk_score", "demobank-cust-C007")["components"]["reports"] == 0
    assert functions.call(functions.Context(vikram), "risk_score", "demobank-cust-C007")["components"]["reports"] == 10


def test_a_shared_node_shows_only_visible_facts(store, defined):
    actions.ensure_users(store)
    marked, public = Dataset("secret_src", "Secret", snapshot=False), Dataset("public_src", "Public", snapshot=False)
    with store.ingest(marked) as writer:
        security.ensure_dataset_markings(store, marked.id, ["kyc"], ME)
        writer.node(Node("x-1", "Person", {"name": ["Secret Name"]}))
        writer.node(Node("x-2", "Person", {"name": ["Only Secret"]}))
        writer.link(Link("ASSOCIATE_OF", "x-1", "x-2"))
    with store.ingest(public) as writer:
        writer.node(Node("x-1", "Agent", {"name": ["Public Name"]}))
    assert store.entity("x-1")["caption"] == "Secret Name"  # the engine sees everything
    outsider = as_(store, ME)
    entity = outsider.entity("x-1")
    assert (entity["schema"], entity["caption"]) == ("Agent", "Public Name")
    assert {s.value for s in entity["statements"]} == {"Agent", "Public Name"}
    assert outsider.links("x-1") == [] and outsider.entity("x-2") is None
    assert Graph(outsider).nodes["x-1"] == ("Agent", "Public Name")
    security.grant(store, defined, ME, ME, "kyc")
    assert as_(store, ME).entity("x-1")["caption"] == "Secret Name"


def test_the_match_queue_shows_pairs_whose_records_you_can_both_see(bank):
    bank.db.execute("INSERT INTO match_candidates (left_id, right_id, left_dataset, right_dataset, score, evidence, "
                    "proposed_at) VALUES ('demobank-cust-C001', 'nia-p1', 'demo_bank_customers', 'in_nia_wanted', "
                    "0.9, '[]', 'now')")
    bank.db.commit()
    assert not [r for r in resolve.candidates(as_(bank, "ravi")) if r["left_id"] == "demobank-cust-C001"]
    assert [r for r in resolve.candidates(as_(bank, "asha")) if r["left_id"] == "demobank-cust-C001"]


def test_lineage_and_runs_hide_marked_datasets(bank, defined):
    act(bank, defined, "asha", "add-note", entity="nia-p1", note="Also banks with us", markings=["kyc"])
    assert not any(r["dataset"].startswith("demo_bank") for r in lineage.runs(as_(bank, "ravi"), limit=100))
    assert any(r["dataset"] == "demo_bank_customers" for r in lineage.runs(as_(bank, "asha"), limit=100))
    notes = lambda user: [f for f in lineage.trace(as_(bank, user), "nia-p1")["facts"]
                          if f["prop"] == "notes" and f["value"] == "Also banks with us"]
    assert notes("ravi") == []
    assert notes("asha")[0]["run"]["kind"] == "action" and notes("asha")[0]["dataset"] == "analyst+kyc"


# --- Writes inherit markings -------------------------------------------------------------

def test_writes_about_marked_objects_are_marked(bank, defined):
    result = act(bank, defined, "asha", "add-note", entity="demobank-cust-C001", note="Visited branch")
    assert result["markings"] == ["kyc"] and result["dataset"] == "analyst+kyc"
    assert security.dataset_markings(bank)["analyst+kyc"] == {"kyc"}
    # A case opened about a marked customer is marked too, and ravi cannot see it.
    case = act(bank, defined, "asha", "open-case", title="Mule ring", subject="demobank-cust-C007")["created"][0]
    assert as_(bank, "ravi").entity(case) is None
    # A case about public data is visible to all; a marked subject added to it is not.
    public = act(bank, defined, "asha", "open-case", title="Absconder", subject="nia-p1")["created"][0]
    act(bank, defined, "asha", "add-case-subject", case=public, subject="demobank-cust-C001", reason="Same phone")
    subjects = lambda user: {l["other_id"] for l in as_(bank, user).links(public) if l["schema"] == "CASE_SUBJECT"}
    assert subjects("ravi") == {"nia-p1"}
    assert subjects("asha") == {"nia-p1", "demobank-cust-C001"}


def test_objects_you_cannot_see_cannot_be_used(bank, defined):
    with pytest.raises(actions.ActionError) as error:
        act(bank, defined, "ravi", "add-note", entity="demobank-cust-C001", note="x")
    assert error.value.problems == ["entity: no current object 'demobank-cust-C001'"]


def test_fiu_reports_need_the_fiu_marking(bank, defined):
    params = dict(report_type="str", subject="nia-p1", grounds="Cash deposits", filed_date="2026-11-01")
    with pytest.raises(actions.ActionError, match="would be marked fiu, and asha does not hold fiu"):
        act(bank, defined, "asha", "record-report", **params)
    result = act(bank, defined, "vikram", "record-report", **params)
    report = result["created"][0]
    assert result["dataset"] == "analyst+fiu"
    assert as_(bank, "asha").entity(report) is None and as_(bank, "vikram").entity(report) is not None
    # The rejected run is marked fiu too: its parameters hold the grounds.
    asha_log = actions.log(as_(bank, "asha"), 100)
    assert result["run"] not in {r["id"] for r in asha_log}
    assert not [r for r in asha_log if r["action"] == "record-report"]


def test_users_can_add_markings_they_hold(bank, defined):
    with pytest.raises(actions.ActionError, match="asha does not hold le_sensitive"):
        act(bank, defined, "asha", "add-note", entity="nia-p1", note="Source is an informant", markings=["le_sensitive"])
    with pytest.raises(actions.ActionError, match="unknown marking"):
        act(bank, defined, "asha", "add-note", entity="nia-p1", note="x", markings=["secret"])
    security.grant(bank, defined, ME, "asha", "le_sensitive")
    result = act(bank, defined, "asha", "add-note", entity="nia-p1", note="Source is an informant",
                 markings=["le_sensitive"])
    assert result["dataset"] == "analyst+le_sensitive"
    assert "Source is an informant" not in as_(bank, "ravi").values("nia-p1", "notes")
    assert "Source is an informant" in as_(bank, "asha").values("nia-p1", "notes")


def test_marked_runs_revert_only_for_those_who_can_see_them(bank, defined):
    run = act(bank, defined, "asha", "add-note", entity="demobank-cust-C001", note="Visited branch")["run"]
    with pytest.raises(actions.ActionError, match=f"no run {run}"):
        actions.revert(bank, defined, run, "sunita")
    actions.revert(bank, defined, run, "vikram")
    assert "Visited branch" not in as_(bank, "asha").values("demobank-cust-C001", "notes")


def test_setting_a_value_replaces_it_in_every_analyst_dataset_you_see(bank, defined):
    case = act(bank, defined, "asha", "open-case", title="Mule ring", subject="demobank-cust-C007")["created"][0]
    act(bank, defined, "asha", "set-case-status", case=case, status="investigating", markings=[])
    act(bank, defined, "vikram", "set-case-status", case=case, status="referred", referred_to="NIA",
        markings=["fiu"])
    assert as_(bank, "vikram").values(case, "status") == ["referred"]
    # A kyc-marked run that replaces the fiu-marked status must not show it to asha in the log.
    run = act(bank, defined, "vikram", "set-case-status", case=case, status="investigating")
    assert run["markings"] == ["kyc"]
    logged = next(r for r in actions.log(as_(bank, "asha"), 50) if r["id"] == run["run"])
    assert logged["edits"]["replaced"] == 1 and "referred" not in str(logged)


# --- Administering markings -----------------------------------------------------------

def test_only_admins_grant_and_mark(bank, defined):
    with pytest.raises(security.SecurityError, match="only an admin"):
        security.grant(bank, defined, "vikram", "ravi", "kyc")
    with pytest.raises(security.SecurityError, match="unknown marking 'secret'"):
        security.grant(bank, defined, ME, "ravi", "secret")
    security.mark_dataset(bank, defined, ME, "in_sansad", "le_sensitive")
    assert as_(bank, "ravi").entity("sansad-mp1") is None
    with pytest.raises(security.SecurityError, match="needs you to hold it"):
        security.unmark_dataset(bank, defined, ME, "in_sansad", "le_sensitive")
    security.grant(bank, defined, ME, ME, "le_sensitive")
    security.unmark_dataset(bank, defined, ME, "in_sansad", "le_sensitive")
    assert as_(bank, "ravi").entity("sansad-mp1") is not None
    events = [(e["event"], e["target"], e["detail"]) for e in security.events(bank, 5)]
    assert ("dataset unmarked", "in_sansad", "le_sensitive") in events
    assert ("marking granted", ME, "le_sensitive") in events


def test_a_mapping_cannot_drop_a_datasets_markings(bank, tmp_path):
    spec = yaml.safe_load((EXAMPLES / "customers.yaml").read_text(encoding="utf-8"))
    del spec["dataset"]["markings"]
    mapping = mapped.Mapping.parse(spec, bank.ontology, Path("customers.yaml"), "x")
    with pytest.raises(mapped.MappingError, match="the mapping must keep kyc"):
        mapped.ingest(bank, mapping, EXAMPLES / "customers.csv", ME)
    spec["dataset"]["markings"] = ["kyc", "secret"]
    mapping = mapped.Mapping.parse(spec, bank.ontology, Path("customers.yaml"), "x")
    with pytest.raises(mapped.MappingError, match="unknown marking"):
        mapped.ingest(bank, mapping, EXAMPLES / "customers.csv", ME)


def test_a_failed_load_report_is_marked_like_its_dataset(store, defined, tmp_path):
    actions.ensure_users(store)
    security.grant(store, defined, ME, ME, "kyc")
    bad = tmp_path / "customers.csv"
    bad.write_text("customer_id,full_name\nC1,Someone\n", encoding="utf-8")  # columns missing
    mapping = mapped.Mapping.load(EXAMPLES / "customers.yaml", store.ontology)
    assert mapped.ingest(store, mapping, bad, ME)["status"] == "failed"
    assert security.dataset_markings(store)["demo_bank_customers"] == {"kyc"}
    actions.set_user(store, defined, ME, "ravi", "analyst")
    assert lineage.runs(as_(store, "ravi")) == []


# --- Passwords and sessions -------------------------------------------------------------

def test_passwords_are_hashed_and_checked(store):
    stored = security.hash_password(PASSWORD)
    assert stored.startswith("pbkdf2_sha256$1000$") and PASSWORD not in stored
    assert security.verify_password(PASSWORD, stored) and not security.verify_password("wrong", stored)
    assert security.hash_password(PASSWORD) != stored  # salted
    actions.ensure_users(store)
    with pytest.raises(security.SecurityError, match="at least 12 characters"):
        security.set_password(store, ME, ME, "short")
    defined = actions.Actions.load(Ontology.load())
    actions.set_user(store, defined, ME, "asha", "analyst")
    with pytest.raises(security.SecurityError, match="only an admin"):
        security.set_password(store, "asha", ME, PASSWORD)
    security.set_password(store, "asha", "asha", PASSWORD)  # her own
    stored = store.db.execute("SELECT password_hash FROM credentials WHERE user = 'asha'").fetchone()[0]
    assert PASSWORD not in stored


def test_sign_in_sessions_and_lockout(store, monkeypatch):
    actions.ensure_users(store)
    security.set_password(store, ME, ME, PASSWORD)
    token = security.sign_in(store, ME, PASSWORD)
    assert security.session_user(store, token) == ME
    assert store.db.execute("SELECT COUNT(*) FROM sessions WHERE token_hash = ?", (token,)).fetchone()[0] == 0
    assert security.session_user(store, "forged") is None
    security.sign_out(store, token)
    assert security.session_user(store, token) is None

    for _ in range(security.MAX_FAILURES):
        with pytest.raises(security.SecurityError):
            security.sign_in(store, ME, "not the password")
    with pytest.raises(security.SecurityError):
        security.sign_in(store, ME, PASSWORD)  # locked, even with the right password
    later = security._now() + security.LOCKOUT + timedelta(seconds=1)
    monkeypatch.setattr(security, "_now", lambda: later)
    token = security.sign_in(store, ME, PASSWORD)
    events = [e["event"] for e in security.events(store, 20)]
    assert "account locked" in events and "sign-in refused" in events and events[0] == "signed in"

    # Sessions end after an idle hour, and after twelve hours whatever happens.
    idle = later + security.IDLE + timedelta(seconds=1)
    monkeypatch.setattr(security, "_now", lambda: idle)
    assert security.session_user(store, token) is None


def test_sessions_end_after_their_lifetime_and_with_a_new_password(store, monkeypatch):
    actions.ensure_users(store)
    security.set_password(store, ME, ME, PASSWORD)
    start = security._now()
    token = security.sign_in(store, ME, PASSWORD)
    for step in range(1, 15):  # active all day, every 45 minutes: never idle for an hour
        moment = start + timedelta(minutes=45 * step)
        monkeypatch.setattr(security, "_now", lambda m=moment: m)
        assert security.session_user(store, token) == ME
    monkeypatch.setattr(security, "_now", lambda: start + security.LIFETIME)
    assert security.session_user(store, token) is None

    monkeypatch.setattr(security, "_now", lambda: start)
    token = security.sign_in(store, ME, PASSWORD)
    security.set_password(store, ME, ME, "another long password")
    assert security.session_user(store, token) is None
    token = security.sign_in(store, ME, "another long password")
    security.clear_password(store, ME, ME)
    assert security.session_user(store, token) is None
    with pytest.raises(security.SecurityError):
        security.sign_in(store, ME, "another long password")


def test_unknown_users_cannot_sign_in(store):
    actions.ensure_users(store)
    with pytest.raises(security.SecurityError) as error:
        security.sign_in(store, "nobody", PASSWORD)
    assert str(error.value) == security.SIGN_IN_FAILED
    assert security.events(store, 1)[0]["event"] == "sign-in failed"


# --- The command line ---------------------------------------------------------------------

def run(store, capsys, *argv, code=0, stdin=None, monkeypatch=None):
    if stdin is not None:
        import io
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    assert cli.main(["--db", str(store.path), *argv]) == code
    return capsys.readouterr().out


def test_cli_reads_as_the_chosen_user(bank, capsys):
    bank.db.commit()
    assert "Imran Test Qureshi" in run(bank, capsys, "--as", "asha", "show", "demobank-cust-C007")
    with pytest.raises(SystemExit, match="No current entity"):
        run(bank, capsys, "--as", "ravi", "exposure", "demobank-cust-C007")
    assert "demo_bank_customers" not in run(bank, capsys, "--as", "ravi", "stats")


def test_cli_security_commands(bank, capsys, monkeypatch):
    bank.db.commit()
    out = run(bank, capsys, "markings")
    assert "kyc: Customer due-diligence" in out and "held by: asha" in out
    assert "datasets: demo_bank_customers, demo_bank_transactions" in out
    assert "ravi now holds kyc" in run(bank, capsys, "markings", "grant", "ravi", "kyc")
    with pytest.raises(SystemExit, match="only an admin"):
        run(bank, capsys, "--as", "asha", "markings", "grant", "asha", "fiu")
    out = run(bank, capsys, "passwd", "ravi", "--stdin", stdin=PASSWORD + "\n", monkeypatch=monkeypatch)
    assert "Password set for ravi" in out
    assert "ravi: analyst, markings kyc, can sign in" in run(bank, capsys, "users")
    out = run(bank, capsys, "--as", "asha", "act", "add-note", "entity=demobank-cust-C001", "note=Seen")
    assert "marked kyc" in out
    log = run(bank, capsys, "security-log")
    assert "password set ravi" in log and "marking granted ravi" in log
    with pytest.raises(SystemExit, match="for admins"):
        run(bank, capsys, "--as", "ravi", "security-log")
