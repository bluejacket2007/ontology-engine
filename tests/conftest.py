"""Shared fixtures: a small, entirely fictional OFAC-format export."""

from __future__ import annotations

import pytest

from ontology_engine import Store
from ontology_engine.ingest import ofac, un

# All names, numbers and addresses are invented. The rows follow OFAC's
# legacy CSV layout: no header, '-0- ' for empty cells, and a trailing
# end-of-file marker line.
SDN = """\
90001,"NORTHERN TEST BRIGADE",-0- ,"SDGT] [FTO",-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,"a.k.a. 'NTB'; Organization Type: Transnational Terrorist Group; Secondary sanctions risk: section 1(b) of Executive Order 13224."
90002,"DOE, John Testman","individual","SDGT","Financial Officer of NORTHERN TEST BRIGADE",-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,"DOB 01 Jan 1970; alt. DOB 1968 to 1970; POB Kandahar, Afghanistan; nationality Afghanistan; Gender Male; Passport X1234567 (Afghanistan) expires 01 Jan 2030; Digital Currency Address - XBT 1TestWalletAddr0000000000000000000; Email Address jdoe@example.test; Linked To: NORTHERN TEST BRIGADE."
90003,"EXAMPLE RELIEF FOUNDATION",-0- ,"SDGT",-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,"Target Type Charity or Nonprofit Organization; Registered Charity No. 555000 (United Kingdom); Website www.example-relief.test; Linked To: NORTHERN TEST BRIGADE."
90004,"SAMPLE FRONT TRADING LLC",-0- ,"SDNTK",-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,"Company Number 777 (United Arab Emirates); Phone Number 971500000000."
90005,"ROE, Jane Testwoman","individual","SDGT",-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,"DOB circa 1980; nationality possibly Palestinian; POB Afghanistan; Linked To: SAMPLE FRONT TRADNG L.L.C.; Linked To: UNKNOWN TEST NETWORK; Some Unrecognized Remark 42."
90006,"UNRELATED TEST COMPANY",-0- ,"CUBA",-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,-0-
90007,"TEST CARRIER","vessel","SDGT",-0- ,"ABC1","Crude Oil Tanker","50,000","30,000","Panama","NORTHERN TEST BRIGADE","Vessel Registration Identification IMO 9999999; MMSI 123456789; Vessel Year of Build 2001."
\x1a"""

ADD = """\
90001,1,-0- ,-0- ,"Region: Northern Mali",-0-
90002,2,"12 Example Street","Kabul","Afghanistan",-0-
90003,3,"1 Charity Lane","London EC1A 1AA","United Kingdom",-0-
90004,4,"Office 5, Test Tower","Dubai","United Arab Emirates",-0-
\x1a"""

ALT = """\
90002,1,"aka","DOE, Johnny",-0-
90003,2,"fka","OLD EXAMPLE RELIEF SOCIETY",-0-
\x1a"""


# A fictional UN consolidated list. QDi.900 is the same person as OFAC 90002
# (same passport and birth date), TAi.901 shares a name with OFAC 90005 but
# not her birth year, and QDe.900 is OFAC 90001 under its own name.
UN_XML = """<?xml version="1.0" encoding="UTF-8"?>
<CONSOLIDATED_LIST dateGenerated="2026-10-27T23:00:00Z">
  <INDIVIDUALS>
    <INDIVIDUAL>
      <DATAID>1</DATAID>
      <FIRST_NAME>JOHN</FIRST_NAME>
      <SECOND_NAME>TESTMAN</SECOND_NAME>
      <THIRD_NAME>DOE</THIRD_NAME>
      <UN_LIST_TYPE>Al-Qaida</UN_LIST_TYPE>
      <REFERENCE_NUMBER>QDi.900</REFERENCE_NUMBER>
      <LISTED_ON>2001-10-06</LISTED_ON>
      <GENDER>Male</GENDER>
      <COMMENTS1>Fictional test entry.</COMMENTS1>
      <INTERPOL_LINK>https://www.interpol.int/notices#test-900</INTERPOL_LINK>
      <TITLE><VALUE>Haji</VALUE></TITLE>
      <DESIGNATION><VALUE>Financial officer</VALUE></DESIGNATION>
      <NATIONALITY><VALUE>Afghanistan</VALUE></NATIONALITY>
      <INDIVIDUAL_ALIAS><QUALITY>Good</QUALITY><ALIAS_NAME>Johnny Doe</ALIAS_NAME></INDIVIDUAL_ALIAS>
      <INDIVIDUAL_ALIAS><QUALITY>Low</QUALITY><ALIAS_NAME>Abu Test</ALIAS_NAME></INDIVIDUAL_ALIAS>
      <INDIVIDUAL_ALIAS><QUALITY>Good</QUALITY><ALIAS_NAME>John Oldname</ALIAS_NAME><NOTE>previously listed as</NOTE></INDIVIDUAL_ALIAS>
      <INDIVIDUAL_ADDRESS><CITY>Kabul</CITY><COUNTRY>Afghanistan</COUNTRY><NOTE>previous address</NOTE></INDIVIDUAL_ADDRESS>
      <INDIVIDUAL_DATE_OF_BIRTH><TYPE_OF_DATE>EXACT</TYPE_OF_DATE><DATE>1970-01-01</DATE></INDIVIDUAL_DATE_OF_BIRTH>
      <INDIVIDUAL_PLACE_OF_BIRTH><CITY>Kandahar</CITY><STATE_PROVINCE>Kandahar Province</STATE_PROVINCE><COUNTRY>Afghanistan</COUNTRY></INDIVIDUAL_PLACE_OF_BIRTH>
      <INDIVIDUAL_DOCUMENT><TYPE_OF_DOCUMENT>Passport</TYPE_OF_DOCUMENT><NUMBER>X 1234567</NUMBER><ISSUING_COUNTRY>Afghanistan</ISSUING_COUNTRY><DATE_OF_EXPIRY>2030-01-01</DATE_OF_EXPIRY></INDIVIDUAL_DOCUMENT>
      <INDIVIDUAL_DOCUMENT><TYPE_OF_DOCUMENT>National Identification Number</TYPE_OF_DOCUMENT><NOTE>number not known</NOTE></INDIVIDUAL_DOCUMENT>
    </INDIVIDUAL>
    <INDIVIDUAL>
      <DATAID>2</DATAID>
      <FIRST_NAME>JANE</FIRST_NAME>
      <SECOND_NAME>TESTWOMAN</SECOND_NAME>
      <THIRD_NAME>ROE</THIRD_NAME>
      <UN_LIST_TYPE>Taliban</UN_LIST_TYPE>
      <REFERENCE_NUMBER>TAi.901</REFERENCE_NUMBER>
      <LISTED_ON>2010-01-01</LISTED_ON>
      <INDIVIDUAL_DATE_OF_BIRTH><TYPE_OF_DATE>BETWEEN</TYPE_OF_DATE><FROM_YEAR>1990</FROM_YEAR><TO_YEAR>1992</TO_YEAR></INDIVIDUAL_DATE_OF_BIRTH>
    </INDIVIDUAL>
    <INDIVIDUAL>
      <DATAID>3</DATAID>
      <FIRST_NAME>COMPLETELY</FIRST_NAME>
      <SECOND_NAME>OTHER PERSON</SECOND_NAME>
      <UN_LIST_TYPE>Al-Qaida</UN_LIST_TYPE>
      <REFERENCE_NUMBER>QDi.902</REFERENCE_NUMBER>
      <LISTED_ON>2015-05-05</LISTED_ON>
    </INDIVIDUAL>
    <INDIVIDUAL>
      <DATAID>4</DATAID>
      <FIRST_NAME>KIM</FIRST_NAME>
      <SECOND_NAME>TEST</SECOND_NAME>
      <UN_LIST_TYPE>DPRK</UN_LIST_TYPE>
      <REFERENCE_NUMBER>KPi.900</REFERENCE_NUMBER>
      <LISTED_ON>2016-03-02</LISTED_ON>
    </INDIVIDUAL>
  </INDIVIDUALS>
  <ENTITIES>
    <ENTITY>
      <DATAID>5</DATAID>
      <FIRST_NAME>NORTHERN TEST BRIGADE (NTB)</FIRST_NAME>
      <UN_LIST_TYPE>Al-Qaida</UN_LIST_TYPE>
      <REFERENCE_NUMBER>QDe.900</REFERENCE_NUMBER>
      <LISTED_ON>2002-02-02</LISTED_ON>
      <ENTITY_ALIAS><QUALITY>a.k.a.</QUALITY><ALIAS_NAME>Brigade of the North</ALIAS_NAME></ENTITY_ALIAS>
      <ENTITY_ADDRESS><STREET>1 Hideout Road</STREET><CITY>Gao</CITY><COUNTRY>Mali</COUNTRY></ENTITY_ADDRESS>
    </ENTITY>
  </ENTITIES>
</CONSOLIDATED_LIST>
"""


def write_export(directory, sdn=SDN, add=ADD, alt=ALT):
    directory.mkdir(parents=True, exist_ok=True)
    for name, text in (("SDN.CSV", sdn), ("ADD.CSV", add), ("ALT.CSV", alt)):
        (directory / name).write_text(text.replace("\n", "\r\n"), encoding="latin-1", newline="")
    return directory


@pytest.fixture
def ofac_dir(tmp_path):
    return write_export(tmp_path / "ofac")


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "test.db") as store:
        yield store


@pytest.fixture
def loaded(store, ofac_dir):
    """A store with the fixture export ingested; the run report is on `.report`."""
    store.report = ofac.ingest(store, ofac_dir)
    return store


@pytest.fixture
def un_file(tmp_path):
    path = tmp_path / "un" / "consolidated.xml"
    path.parent.mkdir()
    path.write_text(UN_XML, encoding="utf-8")
    return path


@pytest.fixture
def both(loaded, un_file):
    """The OFAC fixture plus the UN fixture; the UN run report is on `.un_report`."""
    loaded.un_report = un.ingest(loaded, un_file)
    return loaded


def props(store, entity_id):
    """An entity's current property values as {prop: set of values}."""
    entity = store.entity(entity_id)
    found = {}
    for s in entity["statements"]:
        if s.current and not s.prop.startswith("$"):
            found.setdefault(s.prop, set()).add(s.value)
    return found


def links(store, entity_id):
    """An entity's current links as a set of (schema, direction, other id)."""
    return {
        (link["schema"], link["direction"], link["other_id"])
        for link in store.links(entity_id)
        if link["current"]
    }


def link(store, entity_id, schema, other_id):
    """The one link of a type between an entity and another."""
    found = [
        l for l in store.links(entity_id)
        if l["schema"] == schema and l["other_id"] == other_id
    ]
    assert len(found) == 1, found
    return found[0]


# --- India layer: fictional OpenSanctions-format (FollowTheMoney) exports ---------------

FIRST_SCHEDULE = "TERRORIST ORGANISATIONS LISTED IN THE FIRST SCHEDULE OF THE UNLAWFUL ACTIVITIES (PREVENTION) ACT, 1967"
FOURTH_SCHEDULE = "INDIVIDUALS TERRORISTS LISTED IN THE FOURTH SCHEDULE OF THE UNLAWFUL ACTIVITIES (PREVENTION) ACT, 1967"
NSE = "National Stock Exchange of India Limited"

# The MHA records point at the OFAC and UN fixture records through OpenSanctions referents.
FTM = {
    "in_mha_banned": [
        {"id": "NK-org1", "schema": "Organization", "target": True, "referents": ["ofac-90001"],
         "properties": {"name": ["Northern Test Brigade"], "abbreviation": ["NTB"], "topics": ["sanction"]}},
        {"id": "NK-per1", "schema": "Person", "target": True, "referents": ["ofac-90002", "unsc-1"],
         "properties": {"name": ["John Testman Doe"], "topics": ["sanction"]}},
        {"id": "in-mha-s1", "schema": "Sanction", "properties": {
            "entity": ["NK-org1"], "program": [FIRST_SCHEDULE], "authority": ["Ministry of Home Affairs"]}},
        {"id": "in-mha-s2", "schema": "Sanction", "properties": {
            "entity": ["NK-per1"], "program": [FOURTH_SCHEDULE], "authority": ["Ministry of Home Affairs"],
            "startDate": ["2019-09-04"]}},
    ],
    "in_nia_wanted": [
        {"id": "in-nia-p1", "schema": "Person", "target": True, "properties": {
            "name": ["Test Absconder One"], "notes": ["RC-02/2016/NIA/KOC"], "topics": ["wanted"],
            "address": ["House 1, Test Nagar, Kochi, Kerala"]}},
        {"id": "in-nia-p2", "schema": "Person", "target": True, "properties": {
            "name": ["Test Absconder Two"], "notes": ["RC-2/2016/NIA/KOC"], "topics": ["wanted"],
            "status": ["Absconding"]}},
    ],
    "in_nse_debarred": [
        {"id": "in-nse-deb-e1", "schema": "LegalEntity", "target": True, "properties": {
            "name": ["Test Debarred Trader"], "taxNumber": ["ABCPE1234F"], "jurisdiction": ["in"],
            "topics": ["debarment"]}},
        {"id": "in-nse-deb-e2", "schema": "LegalEntity", "target": True, "properties": {
            "name": ["Test Holdings Limited"], "taxNumber": ["AAACT1234Q"], "jurisdiction": ["in"],
            "address": ["Plot 9, Test Estate, Ahmedabad, Gujarat"], "topics": ["reg.warn"]}},
        {"id": "in-nse-deb-s1", "schema": "Sanction", "properties": {
            "entity": ["in-nse-deb-e1"], "authority": [NSE], "date": ["2020-01-01"],
            "description": ["Order Particulars: test debarment"]}},
        {"id": "in-nse-deb-s2", "schema": "Sanction", "properties": {
            "entity": ["in-nse-deb-e2"], "authority": [NSE], "date": ["2015-01-01"], "endDate": ["2016-01-01"]}},
        {"id": "in-nse-deb-o1", "schema": "Ownership", "properties": {
            "owner": ["in-nse-deb-e1"], "asset": ["in-nse-deb-e2"]}},
    ],
    "in_sansad": [
        {"id": "pos-ls", "schema": "Position", "properties": {
            "name": ["Member of the Lok Sabha of India"], "country": ["in"]}},
        {"id": "in-sansad-mp1", "schema": "Person", "target": True, "properties": {
            "name": ["Test Member One"], "topics": ["role.pep"], "political": ["Test Party"],
            "address": ["12 Test Marg, New Delhi"], "birthDate": ["1960-01-01"]}},
        {"id": "in-sansad-rel1", "schema": "Person", "target": True, "properties": {
            "name": ["Test Relative One"], "topics": ["role.rca"]}},
        {"id": "in-sansad-occ1", "schema": "Occupancy", "properties": {
            "holder": ["in-sansad-mp1"], "post": ["pos-ls"], "startDate": ["2009-05-16"],
            "endDate": ["2014-05-16"], "status": ["ended"]}},
        {"id": "in-sansad-occ2", "schema": "Occupancy", "properties": {
            "holder": ["in-sansad-mp1"], "post": ["pos-ls"], "startDate": ["2019-05-23"], "status": ["current"]}},
        {"id": "in-sansad-fam1", "schema": "Family", "properties": {
            "person": ["in-sansad-mp1"], "relative": ["in-sansad-rel1"], "relationship": ["spouse"]}},
    ],
}


@pytest.fixture(autouse=True)
def pii_key(monkeypatch):
    """Aadhaar hashing key for tests, so no key file is written."""
    monkeypatch.setenv("ONTOLOGY_PII_KEY", "test-key")


@pytest.fixture(autouse=True)
def fast_hashes(monkeypatch):
    """Cheap password hashing in tests; real hashes use security.ITERATIONS."""
    from ontology_engine import security

    monkeypatch.setattr(security, "ITERATIONS", 1000)


@pytest.fixture
def ftm_dir(tmp_path):
    import json

    directory = tmp_path / "opensanctions"
    directory.mkdir()
    for name, entities in FTM.items():
        lines = [json.dumps({"referents": [], "target": False, **entity}) for entity in entities]
        (directory / f"{name}.ftm.json").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return directory


@pytest.fixture
def defined():
    """The action types, roles and markings."""
    from ontology_engine import actions
    from ontology_engine.schema import Ontology

    return actions.Actions.load(Ontology.load())


@pytest.fixture
def bank(india, defined):
    """The India fixture plus the Demo Bank files (marked kyc and fiu), and a team:

    asha: analyst, kyc   ravi: analyst, no markings
    vikram: supervisor, kyc and fiu   sunita: supervisor, no markings
    """
    import getpass
    from pathlib import Path

    from ontology_engine import actions, security
    from ontology_engine.ingest import mapped

    me = getpass.getuser()
    examples = Path(__file__).resolve().parents[1] / "examples" / "demo_bank"
    actions.ensure_users(india)
    for marking in ("kyc", "fiu"):
        security.grant(india, defined, me, me, marking)
    for name in ("customers", "transactions", "strs"):
        mapping = mapped.Mapping.load(examples / f"{name}.yaml", india.ontology)
        assert mapped.ingest(india, mapping, examples / f"{name}.csv", me)["status"] == "applied"
    for name, role, markings in (("asha", "analyst", ["kyc"]), ("ravi", "analyst", []),
                                 ("vikram", "supervisor", ["kyc", "fiu"]), ("sunita", "supervisor", [])):
        actions.set_user(india, defined, me, name, role)
        for marking in markings:
            security.grant(india, defined, me, name, marking)
    return india


@pytest.fixture
def india(both, ftm_dir):
    """OFAC and UN fixtures plus the India datasets; reports on `.india_reports`."""
    from ontology_engine.ingest import opensanctions

    opensanctions.ingest_reference(both)
    both.india_reports = {
        name: opensanctions.ingest(both, name, ftm_dir / f"{name}.ftm.json") for name in FTM
    }
    return both
