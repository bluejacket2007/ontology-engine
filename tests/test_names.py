from ontology_engine.names import NameIndex, contained, normalize, similarity


def test_normalize():
    assert normalize("AL-QA'IDA") == "al qaida"
    assert normalize("Mohammed Ahmed") == "muhammad ahmad"
    assert normalize("Sample Trading L.L.C.") == "sample trading llc"
    assert normalize("Café Zürich") == "cafe zurich"


def test_similarity_ignores_order_articles_and_spelling():
    assert similarity("ABBAS, Abu", "Abu Abbas") == 1.0
    assert similarity("Osama bin Ladin", "Usama BIN LADIN") == 1.0
    assert similarity("Ayman al-Zawahiri", "Dr. Ayman Zawahiri") == 1.0
    assert similarity("Hezbollah", "HIZBALLAH") == 1.0
    assert 0.9 < similarity("Northern Test Brigade", "Northern Tset Brigade") < 1.0
    assert similarity("Northern Test Brigade", "Southern Example Group") < 0.6


def test_index_search():
    index = NameIndex()
    index.add("k1", "NORTHERN TEST BRIGADE")
    index.add("k1", "NTB")
    index.add("k2", "SOUTHERN EXAMPLE GROUP")
    assert index.exact("Northern Test Brigade") == {"k1"}
    assert index.exact("ntb") == {"k1"}
    matches = index.search("Northern Tset Brigade")
    assert [m.key for m in matches] == ["k1"]
    assert matches[0].name == "NORTHERN TEST BRIGADE"
    assert index.search("Completely Different") == []


def test_contained_names():
    # One source adds a middle name and patronymic that the other leaves out.
    assert similarity("Karim Testam Rafiq bin Testani", "TESTANI, Karim") < 0.85
    assert contained("Karim Testam Rafiq bin Testani", "TESTANI, Karim")
    assert contained("TESTANI, Karim", "Karim Testam Rafiq bin Testani")  # either order
    assert not contained("Karim Testani", "TESTANI, Karim")  # the same words: an exact match, not containment
    assert not contained("Abu Testani", "Abu Testani Karim")  # one distinctive word is too little
    assert not contained("Haji Sahib", "Haji Sahib Testullah Wakil")  # titles are not distinctive
    assert not contained("Karim Testani", "Karim Testanov Rafiq")  # a word is missing


def test_index_search_with_containment():
    index = NameIndex()
    index.add("k1", "Karim Testam Rafiq bin Testani")
    index.add("k2", "Abu Testani Karim Rafiq Samir")
    assert index.search("TESTANI, Karim", threshold=0.85) == []
    matches = index.search("TESTANI, Karim", threshold=0.85, contained_score=0.85)
    assert [(m.key, m.score) for m in matches] == [("k1", 0.85), ("k2", 0.85)]
    # A better whole-name score is kept.
    assert index.search("Karim Testam Rafiq bin Testany", threshold=0.85, contained_score=0.85)[0].score > 0.85
