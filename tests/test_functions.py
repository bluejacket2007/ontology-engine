import getpass

import pytest

from ontology_engine import actions, functions, objectsets
from ontology_engine.schema import Ontology


@pytest.fixture
def ctx(india):
    return functions.Context(india)


def test_designations_across_lists(ctx):
    found = functions.call(ctx, "designations", "mha-NK-per1")
    assert [(d["name"], d["list_kind"], d["active"]) for d in found] == [
        ("UAPA Fourth Schedule: individual terrorists", "terrorist_designation", True)]
    lapsed = functions.call(ctx, "designations", "nse-e2")
    assert lapsed[0]["active"] is False and lapsed[0]["until"] == "2016-01-01"


def test_risk_score_explains_every_point(india):
    defined = actions.Actions.load(Ontology.load())
    run = actions.run(india, defined, "create-entity", {"type": "Company", "name": "Test Customer Co"},
                      getpass.getuser())
    company = run["created"][0]
    # A company presenting an individual's PAN, which a debarred person also holds.
    actions.run(india, defined, "add-identifier", {"entity": company, "value": "ABCPE1234F"}, getpass.getuser())
    risk = functions.call(functions.Context(india), "risk_score", company)
    assert risk["components"]["exposure"] == round(55 * 0.35)
    assert risk["components"]["identifiers"] == 20  # holder type mismatch + PAN shared
    assert risk["score"] == 39 and risk["band"] == "medium"
    assert any(r.startswith("2 link(s) from Test Debarred Trader (debarment)") for r in risk["reasons"])
    checks = {f["check"] for f in functions.call(functions.Context(india), "identifier_checks", company)}
    assert {"PAN holder type", "PAN shared"} <= checks


def test_listed_objects_score_by_kind(ctx):
    assert functions.call(ctx, "risk_score", "mha-NK-per1")["components"]["listing"] == 100
    assert functions.call(ctx, "risk_score", "nia-p1")["components"]["listing"] == 85
    assert functions.call(ctx, "risk_score", "nse-e2")["components"]["listing"] == round(25 * 0.25)


def test_pep_and_rca(ctx):
    mp = functions.call(ctx, "pep_status", "sansad-mp1")
    assert mp["pep"] and len(mp["positions"]) == 2
    relative = functions.call(ctx, "pep_status", "sansad-rel1")
    assert relative["rca"] and relative["pep_relatives"][0]["id"] == "sansad-mp1"
    assert functions.call(ctx, "risk_score", "sansad-rel1")["components"]["pep"] == 10


def test_shared_identifiers(india):
    defined = actions.Actions.load(Ontology.load())
    person = actions.run(india, defined, "create-entity", {"type": "Person", "name": "Test Customer"},
                         getpass.getuser())["created"][0]
    actions.run(india, defined, "add-identifier", {"entity": person, "value": "AAACT1234Q"}, getpass.getuser())
    (shared,) = functions.call(functions.Context(india), "shared_identifiers", person)
    assert shared["schema"] == "PAN" and [o["id"] for o in shared["others"]] == ["nse-e2"]


def test_unknown_function_and_option(ctx):
    with pytest.raises(functions.FunctionError):
        functions.call(ctx, "nope", "nia-p1")
    with pytest.raises(functions.FunctionError):
        functions.call(ctx, "exposure", "nia-p1", depth=2)


def test_object_set_filters(ctx):
    def ids(**definition):
        return [item["id"] for item in objectsets.evaluate(ctx, definition)["items"]]

    assert ids(datasets=["in_nia_wanted"], type="Person") == ["nia-p1", "nia-p2"]
    assert ids(list_kinds=["debarment"]) == ["nse-e1"]
    assert ids(state="GJ", type="Agent") == ["nse-e2"]
    assert "nia-p2" in ids(near={"id": "nia-p1", "hops": 2})
    assert ids(search="Test Absconder One")[0] == "nia-p1"
    assert ids(props={"gender": "MALE"}, datasets=["ofac_sdn"]) == ["ofac-90002"]
    assert "nse-e2" in ids(exposed=1)  # owned by a debarred person
    with pytest.raises(ValueError, match="unknown filter"):
        objectsets.evaluate(ctx, {"colour": "red"})
    with pytest.raises(ValueError, match="unknown state code"):
        objectsets.evaluate(ctx, {"state": "XX"})


def test_saved_sets(india, ctx):
    objectsets.save(india, "wanted", {"list_kinds": ["wanted"]}, "asha", "NIA wanted")
    saved = objectsets.get(india, "wanted")
    assert saved["definition"] == {"list_kinds": ["wanted"]}
    assert objectsets.evaluate(ctx, saved["definition"])["count"] == 2
    assert [s["name"] for s in objectsets.all_sets(india)] == ["wanted"]
    assert objectsets.delete(india, "wanted") and objectsets.get(india, "wanted") is None
