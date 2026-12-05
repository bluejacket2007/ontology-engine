import pytest

from ontology_engine.graph import Graph
from ontology_engine.model import Dataset, Link, Node, identifier_id

ANALYST = Dataset(id="analyst", title="Analyst notes", reliability="C", snapshot=False)
CUSTOMER = "case-customer-1"


@pytest.fixture
def with_customer(loaded):
    """Adds a bank customer, not on any list, whose phone matches an OFAC entry's."""
    with loaded.ingest(ANALYST) as writer:
        customer = Node(CUSTOMER, "Person")
        customer.add("name", "TEST CUSTOMER")
        writer.node(customer, record_id="case-1")
        # Formatted differently from OFAC's "971500000000"; normalizes to the same id.
        phone = Node(identifier_id("Phone", "+971 50 000 0000"), "Phone")
        phone.add("value", "+971 50 000 0000")
        writer.node(phone, record_id="case-1")
        writer.link(Link("HAS_IDENTIFIER", CUSTOMER, phone.id), record_id="case-1")
    return loaded


def test_exposure_through_a_shared_identifier(with_customer):
    graph = Graph(with_customer)
    hits = graph.exposure(CUSTOMER)
    nearest = hits[0]
    assert (nearest.node, nearest.distance) == ("ofac-90004", 2)
    assert [step.edge for step in nearest.path] == ["HAS_IDENTIFIER", "HAS_IDENTIFIER"]
    # 90005 is linked to 90004 by a fuzzy name match, so that path is less certain.
    further = next(h for h in hits if h.node == "ofac-90005")
    assert further.distance == 3
    assert 0.92 <= further.confidence < 1


def test_designated_entity_has_zero_distance(loaded):
    hits = Graph(loaded).exposure("ofac-90002")
    assert (hits[0].node, hits[0].distance) == ("ofac-90002", 0)


def test_hubs_do_not_connect(loaded):
    graph = Graph(loaded)
    # Both are tied to Afghanistan and the SDGT program, and to nothing else in common.
    assert graph.path("ofac-90002", "ofac-90005") is None
    reached = {h.node for h in graph.network("ofac-90001", hops=3)}
    assert "ofac-program-sdgt" in reached
    assert "ofac-90005" not in reached


def test_path(loaded):
    hit = Graph(loaded).path("ofac-90002", "ofac-90003")
    assert hit.distance == 2
    first, second = hit.path
    # 90002 is both LINKED_TO and a MEMBER_OF 90001; either edge is a shortest path.
    assert (first.edge in ("LINKED_TO", "MEMBER_OF"), first.forward, first.node) == (True, True, "ofac-90001")
    assert (second.edge, second.forward, second.node) == ("LINKED_TO", False, "ofac-90003")


def test_incremental_datasets_stay_current(with_customer):
    with with_customer.ingest(ANALYST) as writer:
        writer.node(Node("case-customer-2", "Person", {"name": ["OTHER CUSTOMER"]}))
    assert with_customer.entity(CUSTOMER)["current"]


def test_same_as_merges_records(with_customer):
    with with_customer.ingest(ANALYST) as writer:
        writer.link(
            Link("SAME_AS", CUSTOMER, "ofac-90005", props={"judgement": ["probable"]}, confidence=0.8),
            record_id="case-1",
        )
    graph = Graph(with_customer)
    assert graph.canonical(CUSTOMER) == graph.canonical("ofac-90005")
    assert graph.members(CUSTOMER) == sorted([CUSTOMER, "ofac-90005"])
    assert graph.exposure(CUSTOMER)[0].distance == 0
