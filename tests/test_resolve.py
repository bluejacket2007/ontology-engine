import pytest
from conftest import SDN, write_export

from ontology_engine import cli, resolve
from ontology_engine.graph import Graph
from ontology_engine.ingest import ofac, un
from ontology_engine.resolve import Profile, Proposal, flag_ambiguous, match_profiles, score_pair


def proposal(store, left, right):
    (row,) = [r for r in resolve.candidates(store, status=None) if (r["left_id"], r["right_id"]) == (left, right)]
    return row


@pytest.fixture
def proposed(both):
    both.queue_summary = resolve.propose(both, "un_sc", "ofac_sdn")
    return both


def test_proposals(proposed):
    pairs = {(r["left_id"], r["right_id"]): r for r in resolve.candidates(proposed)}
    assert set(pairs) == {("un-QDi.900", "ofac-90002"), ("un-QDe.900", "ofac-90001"),
                          ("un-TAi.901", "ofac-90005")}

    person = pairs[("un-QDi.900", "ofac-90002")]
    assert person["score"] == 1.0
    assert person["status"] == "pending"
    assert person["evidence"] == [
        "name 1.00: 'JOHN TESTMAN DOE' ~ 'DOE, John Testman'",
        "same document: passport X1234567",
        "same birth date 1970-01-01",
        "shared nationality af",
    ]
    # "(NTB)" is read as an acronym, so the names match exactly.
    assert pairs[("un-QDe.900", "ofac-90001")]["score"] == 1.0


def test_contradicting_birth_years_push_a_name_match_down(both):
    (found,) = [p for p in resolve.find_matches(both, "un_sc", "ofac_sdn", min_score=0)
                if p.left == "un-TAi.901"]
    assert found.right == "ofac-90005"
    assert found.score == 0.7
    assert "birth years differ: 1990, 1991, 1992 vs 1980" in found.evidence


def test_an_exact_name_stays_in_the_queue_despite_a_birth_conflict(proposed):
    # Below the usual 0.75, but lists often disagree on birth dates.
    row = proposal(proposed, "un-TAi.901", "ofac-90005")
    assert row["score"] == 0.7
    assert row["evidence"][-1] == "names match exactly, so kept for review below 0.75"
    # An analyst asking for a higher bar does not get it.
    assert not [p for p in resolve.find_matches(proposed, "un_sc", "ofac_sdn", min_score=0.8)
                if p.left == "un-TAi.901"]


def test_nothing_merges_until_confirmed(proposed):
    graph = Graph(proposed)
    assert graph.canonical("un-QDi.900") != graph.canonical("ofac-90002")


def test_confirm_merges_and_reject_undoes(proposed):
    resolve.decide(proposed, [("un-QDi.900", "ofac-90002")], confirm=True, decided_by="analyst1")
    row = proposal(proposed, "un-QDi.900", "ofac-90002")
    assert (row["status"], row["decided_by"]) == ("confirmed", "analyst1")
    same_as = [l for l in proposed.links("un-QDi.900") if l["schema"] == "SAME_AS"]
    assert [(l["other_id"], l["datasets"], l["props"]["decided_by"]) for l in same_as] == [
        ("ofac-90002", ["resolutions"], ["analyst1"])
    ]
    graph = Graph(proposed)
    assert graph.canonical("un-QDi.900") == graph.canonical("ofac-90002")
    merged = graph.canonical("un-QDi.900")
    assert graph.designations[merged] == {"ofac-program-sdgt", "un-program-al-qaida"}

    resolve.decide(proposed, [("un-QDi.900", "ofac-90002")], confirm=False, decided_by="analyst2")
    assert proposal(proposed, "un-QDi.900", "ofac-90002")["status"] == "rejected"
    assert not [l for l in proposed.links("un-QDi.900") if l["schema"] == "SAME_AS"]
    graph = Graph(proposed)
    assert graph.canonical("un-QDi.900") != graph.canonical("ofac-90002")


def test_reproposing_keeps_decisions(proposed):
    resolve.decide(proposed, [("un-QDe.900", "ofac-90001")], confirm=False, decided_by="analyst1")
    summary = resolve.propose(proposed, "un_sc", "ofac_sdn")
    assert summary["new"] == 0
    assert proposal(proposed, "un-QDe.900", "ofac-90001")["status"] == "rejected"


def test_unknown_pair(proposed):
    with pytest.raises(KeyError):
        resolve.decide(proposed, [("un-QDi.902", "ofac-90002")], confirm=True, decided_by="x")


def test_a_record_in_the_top_band_with_two_others_needs_review():
    a = Proposal("un-1", "ofac-1", 1.0, ("name",))
    b = Proposal("un-1", "ofac-2", 0.97, ("name",))
    c = Proposal("un-2", "ofac-3", 1.0, ("name",))
    d = Proposal("un-3", "ofac-3", 0.9, ("name",))  # below the top band: does not count
    flagged = {(p.left, p.right): p for p in flag_ambiguous([a, b, c, d])}
    assert flagged[("un-1", "ofac-1")].score == 0.9
    assert flagged[("un-1", "ofac-1")].evidence[-1] == "also in the top band with ofac-2: capped at 0.9"
    assert flagged[("un-1", "ofac-2")].evidence[-1] == "also in the top band with ofac-1: capped at 0.9"
    assert flagged[("un-2", "ofac-3")] == c
    assert flagged[("un-3", "ofac-3")] == d

    # Two left records reaching one right record are just as ambiguous.
    e = Proposal("un-4", "ofac-3", 0.96, ("name",))
    assert {p.score for p in flag_ambiguous([c, e])} == {0.9}

    # Once an analyst rejects one pair, the other is no longer ambiguous.
    flagged = {(p.left, p.right): p for p in flag_ambiguous([a, b], rejected={("un-1", "ofac-2")})}
    assert flagged[("un-1", "ofac-1")] == a


def test_ambiguity_in_the_queue(store, tmp_path, un_file):
    # OFAC lists the brigade twice, say a headquarters and a branch under one name.
    twice = SDN.replace("\n\x1a", "\n" + SDN.splitlines()[0].replace("90001,", "90008,", 1) + "\n\x1a")
    ofac.ingest(store, write_export(tmp_path / "ofac2", sdn=twice))
    un.ingest(store, un_file)

    resolve.propose(store, "un_sc", "ofac_sdn")
    for right in ("ofac-90001", "ofac-90008"):
        row = proposal(store, "un-QDe.900", right)
        assert row["score"] == 0.9
        assert row["evidence"][-1].startswith("also in the top band with ")
    assert proposal(store, "un-QDi.900", "ofac-90002")["score"] == 1.0  # unaffected

    resolve.decide(store, [("un-QDe.900", "ofac-90008")], confirm=False, decided_by="analyst1")
    resolve.propose(store, "un_sc", "ofac_sdn")
    assert proposal(store, "un-QDe.900", "ofac-90001")["score"] == 1.0


def test_cli_bulk_confirm(proposed, tmp_path, capsys):
    db = str(proposed.path)
    proposed.close()
    assert cli.main(["--db", db, "decide", "confirm", "--min-score", "0.95", "--by", "analyst1"]) == 0
    assert "Confirmed 2 proposal(s) as analyst1." in capsys.readouterr().out
    assert cli.main(["--db", db, "matches", "--status", "confirmed"]) == 0
    out = capsys.readouterr().out
    assert "same document: passport X1234567" in out
    assert out.count("confirmed by analyst1") == 2


def person(names, **facts):
    return Profile("p", "Person", set(names), **{k: set(v) for k, v in facts.items()})


def test_name_alone_is_not_enough_for_a_person():
    score, evidence = score_pair(person(["A B"]), person(["A B"]), 1.0, "Karim Testova", "Karim Testova")
    assert score == 0.85
    assert evidence[-1] == "name only: capped at 0.85"


def test_inexact_names_need_strong_evidence():
    left = person(["x"], birth_dates=["1970"], nationalities=["country-af"])
    right = person(["y"], birth_dates=["1970"], nationalities=["country-af"])
    score, _ = score_pair(left, right, 0.9, "Nasir Testani", "Nasser Testani")
    assert score == 0.8
    left.documents = right.documents = {("passport", "X1")}
    score, _ = score_pair(left, right, 0.9, "Nasir Testani", "Nasser Testani")
    assert score == 1.0


def test_organizations_matched_through_an_alias_need_review():
    left = Profile("u", "Organization", {"Jemaah Islamiyah"}, {"Jemaah Islamiyah"})
    right = Profile("o", "Organization", {"TEST MUSLIM BROTHERHOOD", "AL-JAMAAH AL-ISLAMIYAH"},
                    {"TEST MUSLIM BROTHERHOOD"})
    score, evidence = score_pair(left, right, 1.0, "Jemaah Islamiyah", "AL-JAMAAH AL-ISLAMIYAH")
    assert score == 0.85
    assert evidence[-1] == "organization matched through an alias: capped at 0.85"
    # Primary name to primary name is not capped.
    assert score_pair(left, right, 1.0, "Jemaah Islamiyah", "TEST MUSLIM BROTHERHOOD")[0] == 1.0
    # Nor is an alias match backed by the same street address.
    left.addresses = right.addresses = {"address-1": "1 Test Street, Testville"}
    score, evidence = score_pair(left, right, 1.0, "Jemaah Islamiyah", "AL-JAMAAH AL-ISLAMIYAH")
    assert score == 1.0
    assert "same address: 1 Test Street, Testville" in evidence


def test_one_distinctive_word_is_capped():
    left = person(["x"], birth_dates=["1970"])
    right = person(["y"], birth_dates=["1970"])
    score, evidence = score_pair(left, right, 1.0, "Abu Testa", "ABU TESTA")
    assert score == 0.75
    assert evidence[-1] == "one distinctive word in the name: capped at 0.75"


def profile(id, names, schema="Person", **facts):
    return Profile(id, schema, set(names), set(names[:1]), **{k: set(v) for k, v in facts.items()})


def matches(lefts, rights, **kwargs):
    found = match_profiles({p.id: p for p in lefts}, {p.id: p for p in rights}, **kwargs)
    return {(p.left, p.right): p for p in found}


def test_a_name_contained_in_a_longer_one_is_a_candidate():
    # 0.67 similar as whole names, which used to fall below the 0.85 gate.
    left = profile("un-1", ["HAMZA USAMA TESTAM BIN TESTAN"], birth_dates=["1989-05-09"])
    right = profile("ofac-1", ["TESTAN, Hamza"], birth_dates=["1989"])
    (found,) = matches([left], [right]).values()
    assert found.evidence[0] == ("name 0.85: 'HAMZA USAMA TESTAM BIN TESTAN' ~ 'TESTAN, Hamza' "
                                 "(every word of one is in the other)")
    assert found.score == 0.8  # a shared birth year alone is weak: capped as an inexact name
    # The same full birth date is strong evidence, so the cap no longer applies.
    right.birth_dates = {"1989-05-09"}
    assert matches([left], [right])[("un-1", "ofac-1")].score == 0.9
    # Records that share nothing but the contained name are not proposed.
    right.birth_dates = set()
    assert matches([left], [right]) == {}


def test_containment_is_for_people_only():
    # A group whose name contains another's is usually a branch or affiliate.
    left = profile("un-1", ["ISLAMIC TEST STATE WEST PROVINCE"], schema="Organization")
    right = profile("ofac-1", ["ISLAMIC TEST STATE"], schema="Organization")
    assert matches([left], [right]) == {}


def test_a_shared_birth_date_lowers_the_name_bar():
    left = profile("un-1", ["MOUSSA BEN OMAR BEN ALI TESTAADI"], birth_dates=["1964-12-04"])
    right = profile("ofac-1", ["TESTAADI, Moussa Ben Amor Ben Ali"], birth_dates=["1960"])
    assert 0.8 < resolve.best_name(left, right)[0] < 0.85
    assert matches([left], [right]) == {}  # a different birth year: not a candidate
    # 1 January usually stands in for an unknown day, so it does not link records.
    left.birth_dates = right.birth_dates = {"1964-01-01"}
    assert matches([left], [right]) == {}
    left.birth_dates = {"1964-12-04"}
    right.birth_dates = {"1964-12-04"}
    (found,) = matches([left], [right]).values()
    assert "same birth date 1964-12-04" in found.evidence
    assert found.score >= 0.75
    # A shared document or cross-reference works the same way.
    right.birth_dates, left.documents, right.documents = set(), {("passport", "X1")}, {("passport", "X1")}
    assert ("un-1", "ofac-1") in matches([left], [right])
    left.documents, right.documents, left.external_ids = set(), set(), {"ofac-1"}
    assert ("un-1", "ofac-1") in matches([left], [right])


def test_the_exact_name_exception_needs_two_distinctive_words():
    left = profile("un-1", ["Abu Testani"], birth_dates=["1990"])
    right = profile("ofac-1", ["TESTANI, Abu"], birth_dates=["1970"])
    assert matches([left], [right]) == {}
    assert matches([left], [right], min_score=0)[("un-1", "ofac-1")].score < 0.75
    # Titles do not count either.
    left = profile("un-1", ["Hafiz Testeed"], birth_dates=["1950"])
    right = profile("ofac-1", ["TESTEED, Hafiz"], birth_dates=["1977"])
    assert matches([left], [right]) == {}
