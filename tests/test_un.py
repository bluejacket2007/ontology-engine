from conftest import link, links, props

from ontology_engine.graph import Graph
from ontology_engine.ingest import un
from ontology_engine.model import document_id


def test_selection_by_list(both, store, un_file):
    assert both.un_report["entries_in_file"] == 5
    assert both.un_report["entries_selected"] == 4
    assert both.entity("un-KPi.900") is None  # DPRK list, not a terrorism list
    assert both.un_report["problems"] == {}


def test_all_lists(store, un_file):
    report = un.ingest(store, un_file, lists=None)
    assert report["entries_selected"] == 5


def test_person(both):
    p = props(both, "un-QDi.900")
    assert p["name"] == {"JOHN TESTMAN DOE"}
    assert p["alias"] == {"Johnny Doe"}
    assert p["weak_alias"] == {"Abu Test"}
    assert p["previous_name"] == {"John Oldname"}
    assert p["birth_date"] == {"1970-01-01"}
    assert p["gender"] == {"male"}
    assert p["position"] == {"Haji", "Financial officer"}
    assert p["source_url"] == {"https://www.interpol.int/notices#test-900"}
    assert "Document without number: National Identification Number; number not known" in p["notes"]

    found = links(both, "un-QDi.900")
    assert ("NATIONAL_OF", "out", "country-af") in found
    listing = link(both, "un-QDi.900", "DESIGNATED_UNDER", "un-program-al-qaida")
    assert listing["valid_from"] == "2001-10-06"


def test_weak_aliases_are_not_used_for_screening(both):
    index = both.name_index()
    assert "un-QDi.900" not in {m.key for m in index.search("Abu Test")}
    assert "un-QDi.900" in {m.key for m in index.search("Johnny Doe")}


def test_birth_date_ranges(both):
    assert props(both, "un-TAi.901")["birth_date"] == {"1990", "1991", "1992"}


def test_places_are_shared_with_ofac(both):
    # The UN gives the province too: Kandahar city -> Kandahar Province -> Afghanistan.
    (city,) = {o for s, d, o in links(both, "un-QDi.900") if s == "BORN_IN"}
    assert ("BORN_IN", "in", "ofac-90002") in links(both, city)  # the same city node as OFAC's
    parents = {o for s, d, o in links(both, city) if s == "LOCATED_IN" and d == "out"}
    assert "country-af" in parents  # from OFAC
    (province,) = parents - {"country-af"}
    assert props(both, province)["name"] == {"Kandahar Province"}

    kabul = link(both, "un-QDi.900", "HAS_ADDRESS",
                 next(o for s, d, o in links(both, "un-QDi.900") if s == "HAS_ADDRESS"))
    assert kabul["other_caption"] == "Kabul"
    assert kabul["props"] == {"notes": ["previous address"]}


def test_the_same_passport_connects_the_two_lists(both):
    passport = document_id("Passport", "X1234567", "af")
    holders = {(o, s) for s, d, o in links(both, passport) if d == "in"}
    assert holders == {("ofac-90002", "HAS_IDENTIFIER"), ("un-QDi.900", "HAS_IDENTIFIER")}
    # Even before anyone decides they are the same person, they are two hops apart.
    assert Graph(both).path("un-QDi.900", "ofac-90002").distance == 2


def test_entity(both):
    entity = both.entity("un-QDe.900")
    assert entity["schema"] == "Organization"
    assert props(both, "un-QDe.900")["alias"] == {"Brigade of the North"}
    (address,) = {o for s, d, o in links(both, "un-QDe.900") if s == "HAS_ADDRESS"}
    assert props(both, address)["full"] == {"1 Hideout Road, Gao, Mali"}
