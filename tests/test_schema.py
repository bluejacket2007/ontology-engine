import pytest

from ontology_engine import Ontology, SchemaError


@pytest.fixture(scope="module")
def ontology():
    return Ontology.load()


def test_inheritance(ontology):
    assert ontology.ancestors("NonProfit") == ["NonProfit", "Organization", "Agent", "Thing"]
    assert ontology.is_a("CryptoWallet", "FinancialInstrument")
    assert not ontology.is_a("Person", "Organization")
    person = ontology.properties("Person")
    assert {"name", "alias", "classification", "birth_date"} <= set(person)


def test_abstract_types_cannot_be_stored(ontology):
    with pytest.raises(SchemaError, match="abstract"):
        ontology.check_entity("Location", {"name": ["Somewhere"]})


def test_required_properties(ontology):
    with pytest.raises(SchemaError, match="missing required address"):
        ontology.check_entity("CryptoWallet", {"currency": ["XBT"]})


def test_values_are_cleaned_and_bad_ones_dropped(ontology):
    cleaned, problems = ontology.check_entity("Person", {
        "name": ["Test Person"],
        "birth_date": ["1970-01-31", "31/01/1970"],
        "gender": ["Male"],
        "colour": ["red"],
    })
    assert cleaned == {"name": ["Test Person"], "birth_date": ["1970-01-31"], "gender": ["male"]}
    assert len(problems) == 2


def test_single_valued_properties_keep_the_first_value(ontology):
    cleaned, problems = ontology.check_entity("Person", {"name": ["X"], "gender": ["male", "female"]})
    assert cleaned["gender"] == ["male"]
    assert problems == ["Person.gender: extra value 'female' dropped"]


def test_relationship_endpoints(ontology):
    ontology.check_edge("NATIONAL_OF", "Person", "Country", {})
    ontology.check_edge("BORN_IN", "Person", "City", {})  # any Location
    with pytest.raises(SchemaError, match="source cannot be a Company"):
        ontology.check_edge("NATIONAL_OF", "Company", "Country", {})
    with pytest.raises(SchemaError, match="target cannot be a Person"):
        ontology.check_edge("CONTROLS_WALLET", "Person", "Person", {})


def test_edge_properties(ontology):
    cleaned, problems = ontology.check_edge(
        "TRANSFERRED_TO", "BankAccount", "CryptoWallet",
        {"amount": ["1,500.50"], "channel": ["Hawala"], "notes": ["seen twice"]},
    )
    assert cleaned == {"amount": ["1500.50"], "channel": ["hawala"], "notes": ["seen twice"]}
    assert problems == []


def test_hub_types_are_not_traveled_through(ontology):
    assert not ontology.pass_through("Country")
    assert not ontology.pass_through("SanctionsProgram")
    assert ontology.pass_through("Address")
    assert ontology.pass_through("ArmedGroup")


def test_merge_types(ontology):
    assert ontology.merge_types("Agent", "Person") == "Person"
    assert ontology.merge_types("Company", "Organization") == "Company"
    with pytest.raises(SchemaError):
        ontology.merge_types("Person", "Company")


def test_bad_ontology_is_refused():
    with pytest.raises(SchemaError, match="unknown parent"):
        Ontology({"entities": {"A": {"parent": "Missing"}}, "relationships": {}})
    with pytest.raises(SchemaError, match="unknown entity type"):
        Ontology({"entities": {"A": {}}, "relationships": {"R": {"source": ["A"], "target": ["B"]}}})
