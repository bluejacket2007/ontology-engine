"""Alert rules: watched object sets that raise alerts as their owner, and the alert workflow."""

import getpass
from pathlib import Path

import pytest

from ontology_engine import actions, cli, functions, objectsets, rules, security
from ontology_engine.ingest import mapped

ME = getpass.getuser()
EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "demo_bank"
CUSTOMERS = {"type": "Agent", "datasets": ["demo_bank_customers"]}
# Risk scores of the Demo Bank customers as someone holding kyc sees them: identifier
# warnings (C001, C004) and transaction patterns (C005, C006, C007). Holding fiu as
# well adds 10 for an STR to C005 and C007.
KYC_RISK = {"C007": 30, "C004": 20, "C001": 10, "C005": 10, "C006": 10}
RISKY = {f"demobank-cust-{c}" for c in KYC_RISK}


def as_(store, user):
    return security.view(store, user)


def alerts(store, user, status="open"):
    """{subject id: alert id} of the alerts a user can see."""
    view = as_(store, user)
    definition = {"type": "Alert", "props": {"status": status}} if status else {"type": "Alert"}
    found = {}
    for item in objectsets.evaluate(functions.Context(view), definition, None)["items"]:
        subject = next(l["other_id"] for l in view.links(item["id"]) if l["schema"] == "ALERT_ON")
        found[subject] = item["id"]
    return found


def load_strs(store, tmp_path, *rows):
    path = tmp_path / "strs.csv"
    path.write_text("str_ref,filed_date,customer_id,account_number,ifsc,amount,grounds,filed_by_ifsc\n"
                    + "".join(f"{r},14/11/2026,{c},,,1000,Test grounds,DEMO0000101\n" for r, c in rows),
                    encoding="utf-8")
    mapping = mapped.Mapping.load(EXAMPLES / "strs.yaml", store.ontology)
    assert mapped.ingest(store, mapping, path, ME)["status"] == "applied"


# --- Raising alerts --------------------------------------------------------------------

def test_a_rule_alerts_on_objects_that_enter_its_set(bank, defined):
    rules.save(bank, defined, "asha", "Risky customers", CUSTOMERS, min_risk=10)
    report = rules.run(bank, defined, "Risky customers")
    # asha holds kyc but not fiu: the STRs do not count for her; identifier warnings and
    # transaction patterns do.
    assert {a["subject"] for a in report["alerts"]} == RISKY
    assert [a["subject"] for a in report["alerts"][:2]] == ["demobank-cust-C007", "demobank-cust-C004"]  # riskiest first
    assert report["alerts"][0]["severity"] == "medium"
    raised = {a["subject"]: a["alert"] for a in report["alerts"]}
    view = as_(bank, "asha")
    alert = raised["demobank-cust-C004"]
    assert view.values(alert, "status") == ["open"] and view.values(alert, "risk_score") == ["20"]
    assert view.values(alert, "raised_by") == ["asha"] and view.values(alert, "rule") == ["Risky customers"]
    reasons = view.values(alert, "reason")
    assert "Risk score 20 (medium)." in reasons and any(r.startswith("PAN shared") for r in reasons)
    reasons = view.values(raised["demobank-cust-C007"], "reason")
    assert any(r.startswith("Many senders: 5 different senders within 3 days") for r in reasons)
    # Raised through the raise-alert action, as asha, and marked like its subject.
    run = next(r for r in actions.log(view, 20) if r["action"] == "raise-alert")
    assert run["run_by"] == "asha" and run["markings"] == ["kyc"]
    assert as_(bank, "ravi").entity(alert) is None


def test_the_owners_markings_decide_what_a_rule_sees(bank, defined):
    rules.save(bank, defined, "vikram", "Risky customers (FIU)", CUSTOMERS, min_risk=10)
    raised = {a["subject"] for a in rules.run(bank, defined, "Risky customers (FIU)")["alerts"]}
    assert raised == RISKY
    rules.save(bank, defined, "ravi", "Customers (no markings)", CUSTOMERS)
    assert rules.run(bank, defined, "Customers (no markings)")["members"] == 0
    # vikram's alerts rest on data marked kyc and fiu (two have STR points in their scores),
    # so they carry both: asha, who holds kyc alone, must not learn of them.
    assert set(alerts(bank, "vikram")) == raised
    assert alerts(bank, "asha") == {} and alerts(bank, "ravi") == {}
    run = next(r for r in actions.log(as_(bank, "vikram"), 20) if r["action"] == "raise-alert")
    assert run["markings"] == ["fiu", "kyc"]


def test_only_new_arrivals_raise_alerts_and_returning_ones_raise_again(bank, defined, tmp_path):
    rules.save(bank, defined, "vikram", "Risky", CUSTOMERS, min_risk=10)
    assert len(rules.run(bank, defined, "Risky")["alerts"]) == 5
    again = rules.run(bank, defined, "Risky")
    assert (again["entered"], again["alerts"], again["members"]) == (0, [], 5)
    # New data brings a customer in: an STR about Arjun.
    load_strs(bank, tmp_path, ("2026-0003", "C003"))
    assert [a["subject"] for a in rules.run(bank, defined, "Risky")["alerts"]] == ["demobank-cust-C003"]
    # Ravi's customer record leaves the bank's file, then comes back.
    lines = (EXAMPLES / "customers.csv").read_text(encoding="utf-8").splitlines()
    smaller = tmp_path / "customers.csv"
    smaller.write_text("\n".join(l for l in lines if not l.startswith("C001,")) + "\n", encoding="utf-8")
    customers = mapped.Mapping.load(EXAMPLES / "customers.yaml", bank.ontology)
    mapped.ingest(bank, customers, smaller, ME)
    assert rules.run(bank, defined, "Risky")["left"] == 1
    mapped.ingest(bank, customers, EXAMPLES / "customers.csv", ME)
    back = rules.run(bank, defined, "Risky")
    assert [a["subject"] for a in back["alerts"]] == ["demobank-cust-C001"]
    view = as_(bank, "vikram")
    on_ravi = [l for l in view.links("demobank-cust-C001") if l["schema"] == "ALERT_ON"]
    assert len(on_ravi) == 2  # the first alert, and one for coming back


def test_from_now_records_the_set_without_alerting(bank, defined, tmp_path):
    baseline = rules.save(bank, defined, "vikram", "From now", CUSTOMERS, min_risk=10, from_now=True)
    assert baseline["baseline"] and baseline["entered"] == 5 and baseline["alerts"] == []
    assert alerts(bank, "vikram") == {}
    load_strs(bank, tmp_path, ("2026-0003", "C003"))
    assert [a["subject"] for a in rules.run(bank, defined, "From now")["alerts"]] == ["demobank-cust-C003"]


def test_at_most_max_alerts_a_run_the_rest_wait(bank, defined):
    rules.save(bank, defined, "vikram", "Two at a time", CUSTOMERS, min_risk=10, max_alerts=2)
    first = rules.run(bank, defined, "Two at a time")
    assert len(first["alerts"]) == 2 and first["held_back"] == 3
    second = rules.run(bank, defined, "Two at a time")
    assert len(second["alerts"]) == 2 and second["held_back"] == 1
    assert len(rules.run(bank, defined, "Two at a time")["alerts"]) == 1
    assert rules.run(bank, defined, "Two at a time")["alerts"] == []


def test_dry_run_writes_nothing(bank, defined):
    rules.save(bank, defined, "vikram", "Risky", CUSTOMERS, min_risk=10)
    report = rules.run(bank, defined, "Risky", dry_run=True)
    assert [w["id"] for w in report["would_alert"]][0] == "demobank-cust-C007"  # risk 40 for vikram
    assert rules.get(bank, "Risky").last_run is None and alerts(bank, "vikram") == {}


def test_a_rule_can_follow_a_saved_object_set(bank, defined):
    objectsets.save(bank, "Bank customers", CUSTOMERS, "vikram")
    rules.save(bank, defined, "vikram", "Saved", {"set": "Bank customers"}, min_risk=15)
    # C007 at 40, then C005 and C004 at 20 (by name).
    assert [a["subject"] for a in rules.run(bank, defined, "Saved")["alerts"]] == [
        "demobank-cust-C007", "demobank-cust-C005", "demobank-cust-C004"]
    objectsets.delete(bank, "Bank customers")
    report = rules.run(bank, defined, "Saved")
    assert report["status"] == "failed" and "no saved object set" in report["reason"]


def test_severity_can_be_fixed(bank, defined):
    rules.save(bank, defined, "vikram", "Everything high", CUSTOMERS, min_risk=10, severity="high")
    assert {a["severity"] for a in rules.run(bank, defined, "Everything high")["alerts"]} == {"high"}


# --- Who may do what ---------------------------------------------------------------------

@pytest.mark.parametrize("definition, message", [
    ({"type": "Alert"}, "cannot watch alerts"),
    ({"colour": "red"}, "unknown filter"),
    ({"set": "nothing"}, "no saved object set"),
    ({}, "at least one filter"),
])
def test_bad_rules_are_refused(bank, defined, definition, message):
    with pytest.raises(rules.RuleError, match=message):
        rules.save(bank, defined, "asha", "Bad", definition)


def test_rules_need_an_analyst_and_belong_to_their_owner(bank, defined):
    actions.set_user(bank, defined, ME, "guest", "viewer")
    with pytest.raises(rules.RuleError, match="need the analyst role"):
        rules.save(bank, defined, "guest", "Mine", CUSTOMERS)
    rules.save(bank, defined, "asha", "Asha's", CUSTOMERS)
    with pytest.raises(rules.RuleError, match="only asha, who owns the rule, or a supervisor"):
        rules.set_enabled(bank, defined, "ravi", "Asha's", False)
    rules.set_enabled(bank, defined, "vikram", "Asha's", False)
    assert rules.run_all(bank, defined) == []  # disabled rules do not run
    rules.set_enabled(bank, defined, "asha", "Asha's", True)
    actions.set_user(bank, defined, ME, "asha", "viewer")
    report = rules.run(bank, defined, "Asha's")
    assert report["status"] == "skipped" and "no longer an analyst" in report["reason"]
    events = [e["event"] for e in security.events(bank, 10)]
    assert {"rule created", "rule disabled", "rule enabled"} <= set(events)
    rules.delete(bank, defined, "vikram", "Asha's")
    assert rules.get(bank, "Asha's") is None


# --- The alert workflow ---------------------------------------------------------------------

def test_dismissing_and_escalating_alerts(bank, defined):
    rules.save(bank, defined, "asha", "Risky", CUSTOMERS, min_risk=10)
    rules.run(bank, defined, "Risky")
    raised = alerts(bank, "asha")
    dismissed, escalated = raised["demobank-cust-C001"], raised["demobank-cust-C004"]

    with pytest.raises(actions.ActionError) as error:
        actions.run(bank, defined, "dismiss-alert", {"alert": dismissed}, "asha")
    assert error.value.problems == ["note is required"]
    actions.run(bank, defined, "dismiss-alert", {"alert": dismissed, "note": "Proprietor's PAN; expected"}, "asha")
    view = as_(bank, "asha")
    assert view.values(dismissed, "status") == ["dismissed"] and view.values(dismissed, "decided_by") == ["asha"]
    with pytest.raises(actions.ActionError, match="already dismissed"):
        actions.run(bank, defined, "dismiss-alert", {"alert": dismissed, "note": "again"}, "asha")

    result = actions.run(bank, defined, "escalate-alert", {"alert": escalated, "priority": "high"}, "asha")
    case = result["created"][0]
    assert result["markings"] == ["kyc"]
    view = as_(bank, "asha")
    assert view.values(escalated, "status") == ["escalated"]
    assert view.values(case, "status") == ["open"] and view.values(case, "priority") == ["high"]
    links = {(l["schema"], l["other_id"]) for l in view.links(case)}
    assert ("CASE_SUBJECT", "demobank-cust-C004") in links and ("CASE_EVIDENCE", escalated) in links
    assert as_(bank, "ravi").entity(case) is None
    assert set(alerts(bank, "asha", "open")) == RISKY - {"demobank-cust-C001", "demobank-cust-C004"}


def test_analysts_can_raise_an_alert_by_hand(bank, defined):
    result = actions.run(bank, defined, "raise-alert",
                         {"subject": "nia-p1", "rule": "Manual: tip-off", "reason": "Seen in Kochi\nUsing a new phone"},
                         "ravi")
    alert = result["created"][0]
    view = as_(bank, "ravi")
    assert view.values(alert, "severity") == ["medium"]
    assert sorted(view.values(alert, "reason")) == ["Seen in Kochi", "Using a new phone"]
    assert result["markings"] == []  # about a public record


# --- Triggers ----------------------------------------------------------------------------------

def run_cli(store, capsys, *argv, code=0):
    assert cli.main(["--db", str(store.path), *argv]) == code
    return capsys.readouterr().out


def test_cli_rules_and_alerts(bank, capsys, tmp_path):
    bank.db.commit()
    out = run_cli(bank, capsys, "--as", "vikram", "rules", "add", "Risky customers", "type=Agent",
                  "datasets=demo_bank_customers", "--min-risk", "10")
    assert "Saved rule Risky customers, owned by vikram." in out
    out = run_cli(bank, capsys, "--as", "vikram", "rules", "run", "--dry-run")
    assert "Would raise 5 alert(s)" in out and "Test Traders [Organization]" in out
    out = run_cli(bank, capsys, "--as", "sunita", "rules", "run", "--dry-run")
    assert "Would raise 5 alert(s)" in out and "Test Traders" not in out  # not hers: counts only
    with pytest.raises(SystemExit, match="Only vikram or a supervisor"):
        run_cli(bank, capsys, "--as", "asha", "rules", "run", "Risky customers")
    # A load runs the rules.
    out = run_cli(bank, capsys, "ingest-csv", str(EXAMPLES / "strs.yaml"), str(EXAMPLES / "strs.csv"))
    assert "Alert rules: 1 run, 5 new alert(s)." in out
    out = run_cli(bank, capsys, "--as", "vikram", "alerts")
    assert out.splitlines()[0].split()[0] == "medium" and "Test Traders (demobank-cust-C004), risk 20" in out
    assert "No open alerts." in run_cli(bank, capsys, "--as", "ravi", "alerts")
    out = run_cli(bank, capsys, "rules")
    assert "Risky customers:" in out and "5 alert(s) raised" in out
    out = run_cli(bank, capsys, "ingest-csv", str(EXAMPLES / "strs.yaml"), str(EXAMPLES / "strs.csv"), "--no-rules")
    assert "Alert rules" not in out
