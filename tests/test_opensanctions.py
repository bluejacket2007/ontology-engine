from conftest import link, links, props

from ontology_engine import resolve
from ontology_engine.graph import Graph


def test_mha_designations_become_uapa_programs(india):
    assert props(india, "mha-NK-org1")["alias"] == {"NTB"}
    edge = link(india, "mha-NK-per1", "DESIGNATED_UNDER", "mha-program-uapa-4")
    assert edge["valid_from"] == "2019-09-04"
    program = props(india, "mha-program-uapa-1")
    assert program["list_kind"] == {"terrorist_designation"}
    assert program["authority"] == {"Ministry of Home Affairs"}
    assert program["country"] == {"in"}


def test_referents_are_kept_as_external_ids(india):
    assert props(india, "mha-NK-per1")["external_id"] == {"opensanctions:NK-per1", "ofac-90002", "unsc-1"}
    # The UN importer records DATAIDs the same way.
    assert "unsc-1" in props(india, "un-QDi.900")["external_id"]


def test_cross_references_are_strong_match_evidence(india):
    resolve.propose(india, "in_mha_banned", "ofac_sdn")
    rows = {(r["left_id"], r["right_id"]): r for r in resolve.candidates(india)}
    person = rows[("mha-NK-per1", "ofac-90002")]
    assert person["score"] == 1.0
    assert "another source links them: ofac-90002" in person["evidence"]
    # Without it, a person matched on name alone would be capped at 0.85.
    assert not any("capped" in e for e in person["evidence"])


def test_nia_wanted_people_share_their_case(india):
    case = "nia-case-rc-02-2016-nia-koc"
    assert props(india, case)["branch"] == {"Kochi"}
    assert ("ACCUSED_IN", "out", case) in links(india, "nia-p1")
    assert link(india, "nia-p2", "ACCUSED_IN", case)["props"]["status"] == ["absconding"]
    assert link(india, "nia-p1", "DESIGNATED_UNDER", "nia-program-nia-wanted")
    graph = Graph(india)
    assert graph.path("nia-p1", "nia-p2").distance == 2  # through the case


def test_addresses_land_in_their_state(india):
    (address,) = [l["other_id"] for l in india.links("nia-p1") if l["schema"] == "HAS_ADDRESS"]
    assert ("LOCATED_IN", "out", "region-in-kl") in links(india, address)
    assert props(india, "region-in-kl")["iso_code"] == {"IN-KL"}


def test_legal_entities_are_typed_from_their_pan(india):
    assert india.entity("nse-e1")["schema"] == "Person"  # PAN holder code P
    assert india.entity("nse-e2")["schema"] == "Company"  # holder code C
    pan_id = next(l["other_id"] for l in india.links("nse-e1") if l["schema"] == "HAS_IDENTIFIER")
    assert props(india, pan_id) == {"value": {"ABCPE1234F"}, "holder_type": {"individual"}}
    assert india.india_reports["in_nse_debarred"]["types_inferred_from_pan"] == {"Person": 1, "Company": 1}


def test_lapsed_debarments_do_not_count_as_exposure(india):
    graph = Graph(india)
    assert graph.kinds("nse-e1") == {"debarment"}
    assert graph.kinds("nse-e2") == set()
    assert graph.list_kind(next(iter(graph.expired["nse-e2"]))) == "regulatory_warning"


def test_each_term_of_office_is_its_own_link(india):
    terms = [l for l in india.links("sansad-mp1") if l["schema"] == "HOLDS_POSITION"]
    assert sorted((t["valid_from"], t["valid_to"]) for t in terms) == [
        ("2009-05-16", "2014-05-16"), ("2019-05-23", None)]
    family = link(india, "sansad-mp1", "FAMILY_OF", "sansad-rel1")
    assert family["props"]["notes"] == ["Test Relative One is the spouse of Test Member One"]
    assert props(india, "sansad-mp1")["political_party"] == {"Test Party"}


def test_reference_dataset_has_every_state_and_ut(india):
    regions = [r for r in india.entities() if r["id"].startswith("region-in-")]
    assert len(regions) == 36
