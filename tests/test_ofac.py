import pytest
from conftest import ADD, ALT, SDN, link, links, props, write_export

from ontology_engine.graph import Graph
from ontology_engine.ingest import ofac
from ontology_engine.model import document_id, identifier_id


@pytest.mark.parametrize("text, expected", [
    ("01 Jan 1970", ["1970-01-01"]),
    ("Jan 1970", ["1970-01"]),
    ("1970", ["1970"]),
    ("circa 1975", ["1975"]),
    ("1968 to 1970", ["1968", "1969", "1970"]),
    ("01 Mar 1960 to 31 Mar 1960", ["1960-03-01", "1960-03-31"]),
    ("1900 to 1950", ["1900", "1950"]),
    ("unknown", []),
])
def test_parse_dates(text, expected):
    assert ofac.parse_dates(text) == expected


def test_name_and_city_helpers():
    assert ofac.reorder_name("DOE, John Testman") == "John Testman DOE"
    assert ofac.reorder_name("NORTHERN TEST BRIGADE") == "NORTHERN TEST BRIGADE"
    assert ofac.split_city("London EC1A 1AA") == ("London", "EC1A 1AA")
    assert ofac.split_city("Karachi, Sindh") == ("Karachi", "")


def test_selection_follows_links_out_of_the_chosen_programs(loaded):
    assert loaded.report["entries_selected"] == 6
    assert loaded.entity("ofac-90006") is None  # CUBA program only, mentioned by no one
    assert loaded.entity("ofac-90004")["schema"] == "Company"  # SDNTK, but linked from 90005


def test_all_programs(store, ofac_dir):
    report = ofac.ingest(store, ofac_dir, programs=None)
    assert report["entries_selected"] == 7
    assert store.entity("ofac-90006") is not None


def test_types_are_refined_from_remarks(loaded):
    assert loaded.entity("ofac-90001")["schema"] == "ArmedGroup"
    assert loaded.entity("ofac-90003")["schema"] == "NonProfit"
    assert loaded.entity("ofac-90007")["schema"] == "Vessel"


def test_person(loaded):
    p = props(loaded, "ofac-90002")
    assert p["name"] == {"DOE, John Testman"}
    assert {"John Testman DOE", "DOE, Johnny", "Johnny DOE"} <= p["alias"]
    assert p["birth_date"] == {"1970-01-01", "1968", "1969", "1970"}
    assert p["gender"] == {"male"}
    assert p["position"] == {"Financial Officer of NORTHERN TEST BRIGADE"}

    found = links(loaded, "ofac-90002")
    assert ("LINKED_TO", "out", "ofac-90001") in found
    assert ("DESIGNATED_UNDER", "out", "ofac-program-sdgt") in found
    assert ("NATIONAL_OF", "out", "country-af") in found
    assert link(loaded, "ofac-90002", "MEMBER_OF", "ofac-90001")["props"] == {"role": ["Financial Officer"]}

    wallet = identifier_id("CryptoWallet", "1TestWalletAddr0000000000000000000")
    assert ("CONTROLS_WALLET", "out", wallet) in found
    assert props(loaded, wallet)["currency"] == {"XBT"}
    assert ("HAS_IDENTIFIER", "out", identifier_id("Email", "JDOE@example.test")) in found


def test_identity_document(loaded):
    passport = document_id("Passport", "X1234567", "af")
    assert ("HAS_IDENTIFIER", "out", passport) in links(loaded, "ofac-90002")
    assert props(loaded, passport) == {
        "name": {"Passport X1234567 (AF)"},
        "value": {"X1234567"},
        "doc_type": {"Passport"},
        "country": {"af"},
        "expiry_date": {"2030-01-01"},
    }


def test_places(loaded):
    born = {o for s, d, o in links(loaded, "ofac-90002") if s == "BORN_IN"}
    (city,) = born
    assert props(loaded, city) == {"name": {"Kandahar"}, "country": {"af"}}
    assert ("LOCATED_IN", "out", "country-af") in links(loaded, city)

    (address,) = {o for s, d, o in links(loaded, "ofac-90002") if s == "HAS_ADDRESS"}
    assert props(loaded, address)["full"] == {"12 Example Street, Kabul, Afghanistan"}
    (kabul,) = {o for s, d, o in links(loaded, address) if s == "LOCATED_IN"}
    assert loaded.entity(kabul)["caption"] == "Kabul"

    # A region in place of a country, placed inside the country it belongs to.
    (region,) = {o for s, d, o in links(loaded, "ofac-90001") if s == "HAS_ADDRESS"}
    assert loaded.entity(region)["schema"] == "Region"
    assert ("LOCATED_IN", "out", "country-ml") in links(loaded, region)


def test_uncertain_facts_carry_lower_confidence(loaded):
    # "nationality possibly Palestinian"
    assert link(loaded, "ofac-90005", "NATIONAL_OF", "country-ps")["confidence"] == 0.5
    # "Linked To: SAMPLE FRONT TRADNG L.L.C." only fuzzily matches entry 90004.
    fuzzy = link(loaded, "ofac-90005", "LINKED_TO", "ofac-90004")
    assert 0.92 <= fuzzy["confidence"] < 1


def test_unresolved_link_becomes_a_placeholder(loaded):
    stubs = [o for s, d, o in links(loaded, "ofac-90005") if s == "LINKED_TO" and o != "ofac-90004"]
    (stub,) = stubs
    assert loaded.entity(stub)["schema"] == "Agent"
    assert props(loaded, stub)["name"] == {"UNKNOWN TEST NETWORK"}


def test_vessel(loaded):
    p = props(loaded, "ofac-90007")
    assert p["imo_number"] == {"9999999"}
    assert p["mmsi"] == {"123456789"}
    assert p["tonnage"] == {"50000"}
    assert p["build_date"] == {"2001"}
    found = links(loaded, "ofac-90007")
    assert ("OWNS", "in", "ofac-90001") in found
    assert ("REGISTERED_IN", "out", "country-pa") in found


def test_nothing_is_lost(loaded):
    assert "Some Unrecognized Remark 42" in props(loaded, "ofac-90005")["notes"]
    assert loaded.report["unparsed_remarks"] == {"Some Unrecognized": 1}
    assert loaded.report["problems"] == {}
    assert "nodes_rejected" not in loaded.report["counts"]


def test_provenance(loaded):
    entity = loaded.entity("ofac-90002")
    (exists,) = [s for s in entity["statements"] if s.prop == "$schema"]
    assert (exists.dataset, exists.record_id, exists.value) == ("ofac_sdn", "90002", "Person")
    assert loaded.links("ofac-90002")[0]["datasets"] == ["ofac_sdn"]


def test_reingest_updates_in_place(loaded, ofac_dir):
    before = loaded.counts()
    ofac.ingest(loaded, ofac_dir)
    after = loaded.counts()
    assert after["entities"] == before["entities"]
    assert after["statements"] == before["statements"]


def test_delisted_entries_stop_being_current(loaded, tmp_path):
    without = "\n".join(line for line in SDN.splitlines() if not line.startswith("90003,"))
    ofac.ingest(loaded, write_export(tmp_path / "later", sdn=without, add=ADD, alt=ALT))

    entity = loaded.entity("ofac-90003")
    assert entity is not None  # history is kept
    assert not entity["current"]
    assert not any(s.current for s in entity["statements"])
    assert loaded.entity("ofac-90002")["current"]
    assert "ofac-90003" not in Graph(loaded).nodes
    assert "ofac-90003" in Graph(loaded, include_stale=True).nodes
