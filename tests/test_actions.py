import getpass
import json

import pytest

from ontology_engine import actions, india
from ontology_engine.schema import Ontology


@pytest.fixture
def defined():
    return actions.Actions.load(Ontology.load())


@pytest.fixture
def team(india, defined):
    """The India fixture with an analyst and a supervisor."""
    admin = getpass.getuser()
    actions.set_user(india, defined, admin, "asha", "analyst")
    actions.set_user(india, defined, admin, "vikram", "supervisor")
    actions.set_user(india, defined, admin, "guest", "viewer")
    return india


def act(store, defined, user, action, **params):
    return actions.run(store, defined, action, params, user)


def statuses(store, case):
    return store.values(case, "status")


def test_first_user_is_admin(store):
    assert actions.role_of(store, getpass.getuser()) == "admin"
    assert actions.role_of(store, "somebody") is None


def test_only_admins_manage_users(team, defined):
    with pytest.raises(actions.ActionError, match="only an admin"):
        actions.set_user(team, defined, "vikram", "eve", "admin")


def test_open_case_with_subject(team, defined):
    result = act(team, defined, "asha", "open-case", title="Hawala ring", priority="high", subject="nia-p1")
    (case,) = result["created"]
    assert team.values(case, "status") == ["open"]
    assert team.values(case, "opened_by") == ["asha"]
    assert any(l["schema"] == "CASE_SUBJECT" and l["other_id"] == "nia-p1" for l in team.links(case))
    # Every statement it wrote traces back to the run.
    records = {r[0] for r in team.db.execute("SELECT record_id FROM statements WHERE dataset = 'analyst'")}
    assert records == {result["run"]}


def test_roles_and_parameters_are_checked_and_rejections_logged(team, defined):
    with pytest.raises(actions.ActionError, match="needs the analyst role"):
        act(team, defined, "guest", "add-note", entity="nia-p1", note="x")
    with pytest.raises(actions.ActionError) as error:
        act(team, defined, "asha", "record-transfer", sender="nia-p1", receiver="mha-program-uapa-1",
            amount="ten", channel="pigeon", date="2026-13-01")
    problems = " ".join(error.value.problems)
    assert "receiver: mha-program-uapa-1 is a SanctionsProgram" in problems
    assert "amount" in problems and "channel" in problems and "date" in problems
    log = actions.log(team, 10)
    assert [r["status"] for r in log[:2]] == ["rejected", "rejected"]
    assert log[0]["run_by"] == "asha"


def test_case_lifecycle_and_revert(team, defined):
    case = act(team, defined, "asha", "open-case", title="Test case")["created"][0]
    act(team, defined, "asha", "set-case-status", case=case, status="referred", referred_to="NIA")
    with pytest.raises(actions.ActionError, match="supervisor"):
        act(team, defined, "asha", "close-case", case=case, closure_note="done")
    closed = act(team, defined, "vikram", "close-case", case=case, closure_note="Referred; done")
    assert statuses(team, case) == ["closed"]
    with pytest.raises(actions.ActionError, match="case is closed"):
        act(team, defined, "asha", "add-case-subject", case=case, subject="nia-p2", reason="late")
    # Reverting the close restores the status it replaced.
    actions.revert(team, defined, closed["run"], "vikram")
    assert statuses(team, case) == ["referred"]
    assert team.values(case, "closure_note") == []
    assert actions.log(team, 1)[0]["action"] == "revert"


def test_revert_is_refused_while_later_runs_build_on_it(team, defined):
    opened = act(team, defined, "asha", "open-case", title="Test case")
    act(team, defined, "asha", "add-note", entity=opened["created"][0], note="first lead")
    with pytest.raises(actions.ActionError, match="revert them first"):
        actions.revert(team, defined, opened["run"], "vikram")
    with pytest.raises(actions.ActionError, match="supervisor"):
        actions.revert(team, defined, opened["run"], "asha")


def test_gstin_links_its_pan_and_state(team, defined):
    first14 = "24ABCPE1234F1Z"
    value = first14 + india.gstin_check_char(first14)
    person = act(team, defined, "asha", "create-entity", type="Person", name="Test Customer")["created"][0]
    result = act(team, defined, "asha", "add-identifier", entity=person, value=value)
    assert result["message"] == f"Added GSTIN {value}"
    held = {l["other_schema"]: l["other_id"] for l in team.links(person) if l["schema"] == "HAS_IDENTIFIER"}
    assert set(held) == {"GSTIN", "PAN"}
    # Same PAN as the debarred fixture record, so the customer is now two links from it.
    pan_holders = {l["other_id"] for l in team.links(held["PAN"]) if l["schema"] == "HAS_IDENTIFIER"}
    assert pan_holders == {person, "nse-e1"}
    assert any(l["schema"] == "REGISTERED_IN" and l["other_id"] == "region-in-gj" for l in team.links(held["GSTIN"]))


def test_invalid_identifiers_say_why(team, defined):
    person = act(team, defined, "asha", "create-entity", type="Person", name="Test Customer")["created"][0]
    with pytest.raises(actions.ActionError, match=r"check character \(expected"):
        act(team, defined, "asha", "add-identifier", entity=person, value="24ABCPE1234F1Z0")
    with pytest.raises(actions.ActionError, match="needs the branch IFSC"):
        act(team, defined, "asha", "add-identifier", entity=person, kind="bank_account", value="123")


def test_aadhaar_never_reaches_the_database(team, defined):
    number = "98765432101" + india.verhoeff_digit("98765432101")
    person = act(team, defined, "asha", "create-entity", type="Person", name="Test Customer")["created"][0]
    result = act(team, defined, "asha", "add-identifier", entity=person, kind="aadhaar", value=number)
    assert result["message"] == f"Added Aadhaar XXXX XXXX {number[-4:]}"
    dump = "\n".join(team.db.iterdump())
    assert number not in dump
    assert json.loads(team.db.execute("SELECT params FROM action_runs WHERE id = ?",
                                      (result["run"],)).fetchone()[0])["value"] == f"XXXX XXXX {number[-4:]}"


def test_bank_account_and_upi(team, defined):
    person = act(team, defined, "asha", "create-entity", type="Person", name="Test Customer")["created"][0]
    act(team, defined, "asha", "add-identifier", entity=person, kind="bank_account", value="00123456789",
        ifsc="SBIN0001234")
    act(team, defined, "asha", "add-identifier", entity=person, value="test.customer@oksbi")
    held = {l["other_schema"]: l["other_id"] for l in team.links(person) if l["schema"] == "HOLDS_ACCOUNT"}
    assert set(held) == {"BankAccount", "UpiId"}
    branch = next(l["other_id"] for l in team.links(held["BankAccount"]) if l["schema"] == "ACCOUNT_AT")
    bank = next(l["other_caption"] for l in team.links(branch) if l["schema"] == "BRANCH_OF")
    assert bank == "State Bank of India"


def test_match_decisions_need_a_supervisor_and_a_proposal(team, defined):
    from ontology_engine import resolve

    with pytest.raises(actions.ActionError, match="no proposed match"):
        act(team, defined, "vikram", "confirm-match", left="mha-NK-per1", right="ofac-90002")
    resolve.propose(team, "in_mha_banned", "ofac_sdn")
    with pytest.raises(actions.ActionError, match="supervisor"):
        act(team, defined, "asha", "confirm-match", left="mha-NK-per1", right="ofac-90002")
    act(team, defined, "vikram", "confirm-match", left="ofac-90002", right="mha-NK-per1")  # either order
    assert team.same_as_groups()["mha-NK-per1"] == ["mha-NK-per1", "ofac-90002"]


def test_action_definitions_are_checked_against_the_ontology(defined):
    data = {"roles": [{"name": "analyst"}], "actions": {"bad": {
        "min_role": "analyst", "parameters": {"x": {"type": "string"}},
        "edits": [{"link": "NOT_A_LINK", "from": "$x", "to": "$y"}]}}}
    with pytest.raises(Exception, match="unknown reference"):
        actions.Actions(data, Ontology.load())
