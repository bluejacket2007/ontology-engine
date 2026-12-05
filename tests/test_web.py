import getpass
import json
import threading
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

import pytest

from ontology_engine import actions, security
from ontology_engine.ingest import mapped
from ontology_engine.schema import Ontology
from ontology_engine.web.server import make_server

ME = getpass.getuser()
PASSWORD = "correct horse battery"
EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "demo_bank"


def start(store):
    store.db.commit()
    srv, app = make_server(store.path, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, app, f"http://127.0.0.1:{srv.server_address[1]}"


@pytest.fixture
def server(india):
    actions.ensure_users(india)
    security.set_password(india, ME, ME, PASSWORD)
    srv, app, base = start(india)
    yield base
    srv.shutdown()
    srv.server_close()
    app.store.close()


class Client:
    """A browser stand-in that keeps cookies."""

    def __init__(self, base):
        self.base = base
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        self.last_headers = None

    def call(self, path, body=None, headers=None, method=None):
        request = urllib.request.Request(self.base + path, method=method or ("POST" if body is not None else "GET"))
        request.add_header("Accept", "application/json")
        if body is not None:
            request.add_header("Content-Type", "application/json")
            request.data = json.dumps(body).encode()
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            with self.opener.open(request, timeout=30) as response:
                self.last_headers = response.headers
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            self.last_headers = error.headers
            return error.code, json.loads(error.read())

    def sign_in(self, name=ME, password=PASSWORD):
        return self.call("/api/login", {"name": name, "password": password})


@pytest.fixture
def client(server):
    c = Client(server)
    status, session = c.sign_in()
    assert status == 200 and session["signed_in"] and session["user"] == ME
    return c


def test_page_and_static_files_need_no_sign_in(server):
    with urllib.request.urlopen(server + "/", timeout=10) as response:
        assert b"/static/app.js" in response.read()
        assert "default-src 'self'" in response.headers["Content-Security-Policy"]
    status, _ = Client(server).call("/static/../../server.py")
    assert status == 404


def test_the_api_needs_a_session(server):
    anonymous = Client(server)
    status, session = anonymous.call("/api/session")
    assert status == 200 and session == {"signed_in": False, "sign_in_ready": True,
                                         "ontology_version": session["ontology_version"]}
    for path in ("/api/search?q=test", "/api/object/nia-p1", "/api/audit", "/api/facets"):
        assert anonymous.call(path)[0] == 401
    # The old way of saying who you are counts for nothing.
    status, _ = anonymous.call("/api/actions/add-note", {"params": {"entity": "nia-p1", "note": "x"}},
                               headers={"X-User": ME})
    assert status == 401


def test_sign_in_sets_a_strict_http_only_cookie(server):
    c = Client(server)
    status, error = c.sign_in(password="wrong password!!")
    assert status == 401 and error["error"] == security.SIGN_IN_FAILED
    status, _ = c.sign_in(name="nobody")
    assert status == 401
    status, session = c.sign_in()
    assert status == 200
    cookie = c.last_headers["Set-Cookie"]
    assert cookie.startswith("oe_session=") and "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert "Secure" not in cookie  # plain HTTP on this computer; --https adds it
    assert session["role"] == "admin" and session["markings"] == []
    assert c.call("/api/search?q=Test%20Absconder%20One")[0] == 200
    status, _ = c.call("/api/logout", {})
    assert status == 200
    assert c.call("/api/search?q=test")[0] == 401


def test_search_by_name_and_by_pan(client):
    status, found = client.call("/api/search?q=Test%20Absconder%20One")
    assert status == 200 and found["items"][0]["id"] == "nia-p1"
    status, found = client.call("/api/search?q=abcpe1234f")
    assert [item["via"] for item in found["items"][:2]] == ["PAN match", "holds this PAN"]
    assert found["items"][1]["id"] == "nse-e1"


def test_object_page(client):
    status, record = client.call("/api/object/mha-NK-per1")
    assert status == 200
    assert record["stamps"][0]["list_kind"] == "terrorist_designation"
    assert "risk_score" in {f["name"] for f in record["functions"]}
    assert "open-case" in {a["name"] for a in record["actions"]}
    status, graph = client.call("/api/object/nia-p1/neighbors")
    assert {n["id"] for n in graph["nodes"]} >= {"nia-p1", "nia-case-rc-02-2016-nia-koc"}
    status, _ = client.call("/api/object/nothing-here")
    assert status == 404


def test_actions_run_as_the_signed_in_user(client):
    status, error = client.call("/api/actions/add-note", {"params": {"entity": "nia-p1"}})
    assert status == 400 and error["problems"] == ["note is required"] and error["run"].startswith("run-")
    status, result = client.call("/api/actions/add-note", {"params": {"entity": "nia-p1", "note": "seen"}})
    assert status == 200
    status, log = client.call("/api/audit")
    assert [row["status"] for row in log[:2]] == ["applied", "rejected"]
    assert log[0]["run_by"] == ME
    status, record = client.call("/api/object/nia-p1")
    assert "seen" in {v["value"] for v in record["values"] if v["prop"] == "notes"}  # caches refreshed


def test_cross_site_requests_are_refused(client):
    status, _ = client.call("/api/actions/add-note", {"params": {"entity": "nia-p1", "note": "x"}},
                            headers={"Origin": "http://evil.example"})
    assert status == 403
    status, _ = client.call("/api/session", headers={"Host": "evil.example"})
    assert status == 403


# --- Markings over the web ------------------------------------------------------------

@pytest.fixture
def bank_server(india):
    defined = actions.Actions.load(Ontology.load())
    actions.ensure_users(india)
    for marking in ("kyc", "fiu"):
        security.grant(india, defined, ME, ME, marking)
    for name in ("customers", "transactions", "strs"):
        mapping = mapped.Mapping.load(EXAMPLES / f"{name}.yaml", india.ontology)
        assert mapped.ingest(india, mapping, EXAMPLES / f"{name}.csv", ME)["status"] == "applied"
    for name, markings in (("asha", ["kyc"]), ("ravi", [])):
        actions.set_user(india, defined, ME, name, "analyst")
        for marking in markings:
            security.grant(india, defined, ME, name, marking)
        security.set_password(india, ME, name, PASSWORD)
    srv, app, base = start(india)
    yield base
    srv.shutdown()
    srv.server_close()
    app.store.close()


def test_each_user_sees_only_what_their_markings_allow(bank_server):
    asha, ravi = Client(bank_server), Client(bank_server)
    assert asha.sign_in("asha")[0] == 200 and ravi.sign_in("ravi")[0] == 200

    status, record = asha.call("/api/object/demobank-cust-C007")
    assert status == 200 and record["caption"] == "Imran Test Qureshi" and record["markings"] == ["kyc"]
    assert "REPORTED_IN" not in {l["schema"] for l in record["links"]}  # the STR is marked fiu
    assert ravi.call("/api/object/demobank-cust-C007")[0] == 404
    assert asha.call("/api/object/demobank-str-2026-0001")[0] == 404

    found = ravi.call("/api/search?q=Imran%20Test%20Qureshi")[1]
    assert all(not item["id"].startswith("demobank-") for item in found["items"])
    assert any(item["id"] == "demobank-cust-C007" for item in asha.call("/api/search?q=Imran%20Test%20Qureshi")[1]["items"])

    ravi_sets = {d["id"] for d in ravi.call("/api/facets")[1]["datasets"]}
    asha_sets = {d["id"]: d["markings"] for d in asha.call("/api/facets")[1]["datasets"]}
    assert not any(d.startswith("demo_bank") for d in ravi_sets)
    assert asha_sets["demo_bank_customers"] == ["kyc"] and "demo_bank_strs" not in asha_sets
    assert ravi.call("/api/session")[1]["markings"] == []

    # Both look at the same public object; the graph each gets differs only by what they may see.
    assert ravi.call("/api/object/nia-p1")[0] == 200


def test_writes_over_the_web_carry_markings(bank_server):
    asha, ravi = Client(bank_server), Client(bank_server)
    asha.sign_in("asha")
    ravi.sign_in("ravi")
    status, result = asha.call("/api/actions/add-note", {"params": {"entity": "demobank-cust-C001", "note": "met"}})
    assert status == 200 and result["markings"] == ["kyc"] and result["dataset"] == "analyst+kyc"
    status, error = asha.call("/api/actions/add-note", {"params": {"entity": "nia-p1", "note": "x"},
                                                        "markings": ["fiu"]})
    assert status == 400 and "asha does not hold fiu" in error["error"]
    asha_runs = {row["id"] for row in asha.call("/api/audit")[1]}
    ravi_runs = {row["id"] for row in ravi.call("/api/audit")[1]}
    assert result["run"] in asha_runs and result["run"] not in ravi_runs


def test_alerts_and_rules_over_the_web(bank_server):
    asha, ravi = Client(bank_server), Client(bank_server)
    asha.sign_in("asha")
    ravi.sign_in("ravi")
    definition = {"type": "Agent", "datasets": ["demo_bank_customers"]}
    status, saved = asha.call("/api/rules", {"name": "Watched customers", "definition": definition, "min_risk": 10})
    assert status == 200 and saved["saved"] == "Watched customers"
    status, report = asha.call("/api/rules/Watched%20customers/run", {})
    assert status == 200 and report["alerts"] == 5 and "would_alert" not in report
    assert ravi.call("/api/rules/Watched%20customers/run", {})[0] == 403

    status, inbox = asha.call("/api/alerts")
    assert status == 200 and [a["subject"]["id"] for a in inbox[:2]] == ["demobank-cust-C007", "demobank-cust-C004"]
    assert len(inbox) == 5 and inbox[0]["severity"] == "medium" and inbox[0]["markings"] == ["kyc"]
    assert ravi.call("/api/alerts")[1] == []

    mine = {r["name"]: r for r in asha.call("/api/rules")[1]}["Watched customers"]
    theirs = {r["name"]: r for r in ravi.call("/api/rules")[1]}["Watched customers"]
    assert mine["last"]["alerts"] == 5 and mine["open_alerts"] == 5 and mine["may_manage"]
    assert theirs["last"] == {"status": "ok", "hidden": True} and theirs["open_alerts"] == 0

    status, _ = asha.call("/api/actions/dismiss-alert", {"params": {"alert": inbox[1]["id"], "note": "Expected"}})
    assert status == 200
    assert [a["id"] for a in asha.call("/api/alerts?status=dismissed")[1]] == [inbox[1]["id"]]
    assert asha.call("/api/rules/Watched%20customers/disable", {})[1]["done"] == "disable"
    assert ravi.call("/api/run-rules", {})[0] == 403
    assert asha.call("/api/rules/Watched%20customers", method="DELETE")[0] == 200
