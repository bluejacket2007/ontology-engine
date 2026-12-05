import pytest

from ontology_engine import cli, resolve
from ontology_engine.model import document_id

PERSON = ["ofac-90002", "un-QDi.900"]
BRIGADE = ["ofac-90001", "un-QDe.900"]


@pytest.fixture
def merged(both):
    resolve.propose(both, "un_sc", "ofac_sdn")
    resolve.decide(both, [("un-QDi.900", "ofac-90002"), ("un-QDe.900", "ofac-90001")],
                   confirm=True, decided_by="analyst1")
    return both


def by_link(record):
    return {(l["schema"], l["direction"], l["other_id"]): l for l in record["links"]}


def test_groups(merged):
    groups = merged.same_as_groups()
    assert groups["un-QDi.900"] == groups["ofac-90002"] == PERSON
    assert groups["ofac-90001"] == BRIGADE
    assert "ofac-90005" not in groups


def test_combined_values_name_their_sources(merged):
    record = merged.merged("un-QDi.900")
    assert (record["id"], record["ids"], record["schema"]) == ("ofac-90002", PERSON, "Person")
    values = {(v["prop"], v["value"]): v["datasets"] for v in record["values"]}
    assert values[("birth_date", "1970-01-01")] == ["ofac_sdn", "un_sc"]  # both lists say so
    assert values[("birth_date", "1968")] == ["ofac_sdn"]
    assert values[("weak_alias", "Abu Test")] == ["un_sc"]
    assert values[("gender", "male")] == ["ofac_sdn", "un_sc"]
    assert {member for member, _ in record["sources"]} == set(PERSON)
    (merge,) = record["merges"]
    assert (merge["member"], merge["other_id"], merge["props"]["decided_by"]) == (
        "ofac-90002", "un-QDi.900", ["analyst1"])


def test_combined_links(merged):
    links = by_link(merged.merged("ofac-90002"))
    passport = document_id("Passport", "X1234567", "af")
    assert links[("HAS_IDENTIFIER", "out", passport)]["datasets"] == ["ofac_sdn", "un_sc"]
    assert links[("NATIONAL_OF", "out", "country-af")]["datasets"] == ["ofac_sdn", "un_sc"]
    assert links[("DESIGNATED_UNDER", "out", "ofac-program-sdgt")]["datasets"] == ["ofac_sdn"]
    un_listing = links[("DESIGNATED_UNDER", "out", "un-program-al-qaida")]
    assert (un_listing["datasets"], un_listing["valid_from"]) == (["un_sc"], "2001-10-06")
    born = [l for key, l in links.items() if key[0] == "BORN_IN"]
    assert [(l["other_caption"], l["datasets"]) for l in born] == [("Kandahar", ["ofac_sdn", "un_sc"])]
    # The other end is merged too, so OFAC's link to the brigade points at the merged brigade.
    brigade = links[("LINKED_TO", "out", "ofac-90001")]
    assert (brigade["other_ids"], brigade["other_schema"]) == (BRIGADE, "ArmedGroup")
    assert not [key for key in links if key[0] == "SAME_AS"]


def test_merged_type_is_the_most_specific(merged):
    assert merged.merged("un-QDe.900")["schema"] == "ArmedGroup"  # UN: Organization, OFAC: ArmedGroup


def test_unmerged_records_stand_alone(merged):
    record = merged.merged("ofac-90005")
    assert record["ids"] == ["ofac-90005"]
    assert record["merges"] == []


def test_rejecting_splits_the_group(merged):
    resolve.decide(merged, [("un-QDi.900", "ofac-90002")], confirm=False, decided_by="analyst2")
    assert "un-QDi.900" not in merged.same_as_groups()
    assert merged.merged("un-QDi.900")["ids"] == ["un-QDi.900"]


def run(store, capsys, *argv):
    db = str(store.path)
    assert cli.main(["--db", db, *argv]) == 0
    return capsys.readouterr().out


def test_cli_search_shows_merged_records_once(merged, capsys):
    out = run(merged, capsys, "search", "John Testman Doe")
    lines = [line for line in out.splitlines() if "90002" in line or "QDi.900" in line]
    assert lines == ["1.00  DOE, John Testman [Person] (ofac-90002 = un-QDi.900)"]


def test_cli_show_tags_sources(merged, capsys):
    out = run(merged, capsys, "show", "un-QDi.900")
    assert out.startswith("DOE, John Testman [Person] (ofac-90002 = un-QDi.900)\n")
    assert "  merged: ofac-90002 = un-QDi.900, confirmed by analyst1 (match score 1.0)" in out
    assert "  birth_date: 1970-01-01  [ofac_sdn, un_sc]" in out
    assert "  weak_alias: Abu Test  [un_sc]" in out
    assert "(ofac-90001 = un-QDe.900)  [ofac_sdn]" in out  # LINKED_TO the merged brigade


def test_cli_single_source_has_no_tags(loaded, capsys):
    out = run(loaded, capsys, "show", "ofac-90005")
    assert "[ofac_sdn]" not in out


def test_cli_exposure_labels_merged_nodes(merged, capsys):
    out = run(merged, capsys, "exposure", "un-QDi.900", "--limit", "1")
    assert out.startswith("0 hop(s), confidence 1.00: DOE, John Testman [Person] (ofac-90002 = un-QDi.900), "
                          "listed under OFAC SDGT, UN Al-Qaida (sanctions)")
