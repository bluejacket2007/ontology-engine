import pytest

from ontology_engine import india
from ontology_engine.schema import Ontology, SchemaError


def gstin(state: str, pan: str, entity: str = "1") -> str:
    first14 = f"{state}{pan}{entity}Z"
    return first14 + india.gstin_check_char(first14)


def test_gstin_check_character_matches_the_published_sample():
    # The GST portal's own example GSTIN.
    parsed = india.parse_gstin("27AAPFU0939F1ZV")
    assert parsed.state.name == "Maharashtra"
    assert parsed.pan.value == "AAPFU0939F"
    assert parsed.pan.holder_type == "firm"


def test_gstin_with_wrong_check_character_says_which_is_expected():
    with pytest.raises(ValueError, match=r"check character \(expected V\)"):
        india.parse_gstin("27AAPFU0939F1Z0")


def test_pan_holder_type_and_initial():
    pan = india.parse_pan(" abcpe1234f ")
    assert pan.value == "ABCPE1234F"
    assert (pan.holder_type, pan.entity_type, pan.name_initial) == ("individual", "Person", "E")
    assert india.parse_pan("AAACT1234Q").entity_type == "Company"
    assert india.parse_pan("AAAKT1234Q").holder_type == "unknown"  # valid shape, unlisted code
    with pytest.raises(ValueError):
        india.parse_pan("ABC1234567")


def test_cin_decodes_listing_state_year_and_class():
    cin = india.parse_cin("U85300DL2015NPL123456")
    assert (cin.listed, cin.industry_code, cin.state.name, cin.year) == (False, "85300", "Delhi", "2015")
    assert cin.nonprofit and cin.class_name.startswith("not-for-profit")
    assert india.parse_cin("L17110MH1973PLC019786").listed


def test_ifsc_and_upi():
    assert india.parse_ifsc("hdfc0001234").bank_name == "HDFC Bank"
    assert india.parse_upi("Test.User@okhdfcbank").provider == "Google Pay (HDFC Bank)"
    with pytest.raises(ValueError):
        india.parse_ifsc("HDFC1001234")  # 5th character must be 0


def test_aadhaar_is_reduced_to_a_keyed_token():
    number = "23456789012" + india.verhoeff_digit("23456789012")
    parsed = india.parse_aadhaar(" ".join([number[:4], number[4:8], number[8:]]))
    assert parsed.masked == f"XXXX XXXX {number[-4:]}"
    assert number not in parsed.token
    assert india.parse_aadhaar(number).token == parsed.token
    with pytest.raises(ValueError, match="check digit"):
        india.parse_aadhaar(number[:-1] + str((int(number[-1]) + 1) % 10))


def test_states_found_in_addresses_but_not_foreign_namesakes():
    assert india.find_state("R/o Hanjin Bala (J&K) (Presently in Kotli)").code == "JK"
    assert india.find_state("Bhopal, Madhya Pradesh").code == "MP"
    assert india.find_state("Cuttack, Orissa").code == "OD"
    assert india.find_state("Lahore, Punjab, Pakistan") is None
    assert india.find_state("Phagwara, distt- Kapurthala, Punjab").code == "PB"


def test_nia_case_numbers_are_normalized():
    found = india.find_nia_cases("Wanted in RC-2/2016/NIA/KOC and rc-06/2012/nia/dli")
    assert [c.number for c in found] == ["RC-02/2016/NIA/KOC", "RC-06/2012/NIA/DLI"]
    assert found[0].branch == "Kochi"


def test_detect_and_explain():
    assert india.detect(gstin("29", "ABCPE1234F")).kind == "gstin"
    assert india.detect("ABCPE1234F").kind == "pan"
    assert india.detect("+91 98765 43210").parsed == "919876543210"
    assert india.detect("name@ybl").kind == "upi"
    assert india.detect("someone@example.in").kind == "email"
    assert "check character" in india.explain("27AAPFU0939F1Z0")


def test_value_types_validate_properties():
    ontology = Ontology.load()
    pan = ontology.properties("PAN")["value"]
    assert pan.clean("abcpe1234f") == "ABCPE1234F"
    with pytest.raises(SchemaError, match="not a PAN"):
        pan.clean("ABCPE12345")
    assert ontology.properties("GSTIN")["value"].clean(gstin("07", "ABCPE1234F")).startswith("07")
