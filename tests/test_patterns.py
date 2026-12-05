"""Transaction patterns: typologies over the transfers a user may see."""

import getpass

import pytest

from ontology_engine import actions, cli, functions, objectsets, patterns, security

ME = getpass.getuser()


def ctx_for(store, user=ME):
    return functions.Context(security.view(store, user))


def found(ctx, entity):
    return {f.pattern: f for f in ctx.flows.findings(entity)}


def transfer(store, defined, sender, receiver, amount, day, channel="neft"):
    actions.run(store, defined, "record-transfer", {"sender": sender, "receiver": receiver, "amount": amount,
                                                    "channel": channel, "date": day}, ME)


def test_rupees_are_grouped_the_indian_way():
    assert patterns.rupees(239400) == "₹2,39,400"
    assert patterns.rupees(1000) == "₹1,000"
    assert patterns.rupees(10000000) == "₹1,00,00,000"
    assert patterns.rupees(999) == "₹999"


# --- The Demo Bank files ----------------------------------------------------------------

def test_the_demo_mule_shows_three_patterns(bank):
    imran = found(ctx_for(bank, "asha"), "demobank-cust-C007")
    assert set(imran) == {"structuring", "fan_in", "pass_through"}
    assert imran["structuring"].summary == ("5 payments in of ₹45,000 to ₹49,900 within 3 days, just under "
                                            "₹50,000, above which a cash deposit needs a PAN")
    assert imran["fan_in"].summary == "5 different senders within 3 days, ₹2,39,400 in all"
    assert imran["pass_through"].summary == ("₹2,39,400 in and ₹2,35,000 out within 3 days "
                                             "(98% of what came in went out again)")
    assert len(imran["pass_through"].transfers) == 6


def test_the_exporter_and_the_trust(bank):
    ctx = ctx_for(bank, "asha")
    assert set(found(ctx, "demobank-cust-C005")) == {"pass_through"}
    trust = found(ctx, "demobank-cust-C006")
    assert trust["npo_to_business"].summary == "A non-profit paid ₹2,00,000 to Test Exports Private Limited"
    assert found(ctx, "demobank-cust-C002") == {}  # one payment out, one in: nothing unusual


def test_accounts_and_upi_ids_count_for_their_holder(bank):
    ctx = ctx_for(bank, "asha")
    imran = ctx.flows.party("demobank-cust-C007")
    account = next(l["other_id"] for l in ctx.store.links("demobank-cust-C007")
                   if l["schema"] == "HOLDS_ACCOUNT" and l["other_schema"] == "BankAccount")
    assert ctx.flows.party(account) is imran
    result = functions.call(ctx, "transaction_patterns", account)
    assert [p["id"] for p in result["party"]] == ["demobank-cust-C007"]
    assert result["totals"] == {"in": 239400.0, "transfers_in": 5, "out": 235000.0, "transfers_out": 1,
                                "first": "2026-11-02", "last": "2026-11-04"}
    assert result["counterparties"][0]["party"][0]["id"] == "demobank-cust-C005"  # the ₹2,35,000 IMPS
    finding = next(f for f in result["findings"] if f["pattern"] == "pass_through")
    assert finding["points"] == 10 and finding["transfers"][-1]["channel"] == "imps"


def test_moving_money_between_your_own_accounts_is_not_a_transfer(bank, defined):
    ctx = ctx_for(bank, ME)
    links = ctx.store.links("demobank-cust-C007")
    upi = next(l["other_id"] for l in links if l["other_schema"] == "UpiId")
    account = next(l["other_id"] for l in links if l["other_schema"] == "BankAccount")
    transfer(bank, defined, upi, account, 200000, "2026-11-05", "upi")
    totals = functions.call(ctx_for(bank, ME), "transaction_patterns", "demobank-cust-C007")["totals"]
    assert totals["transfers_in"] == 5 and totals["transfers_out"] == 1


def test_patterns_follow_markings(bank):
    assert ctx_for(bank, "ravi").flows.parties == {}
    assert ctx_for(bank, "ravi").flows.findings("demobank-cust-C007") == []
    risk = functions.call(ctx_for(bank, "asha"), "risk_score", "demobank-cust-C007")
    assert risk["components"]["patterns"] == 30
    assert "Many senders: 5 different senders within 3 days, ₹2,39,400 in all, +10" in risk["reasons"]


# --- Each typology on its own --------------------------------------------------------------

def test_structuring_counts_only_amounts_just_under(india, defined):
    for i, amount in enumerate((49999, 45000, 44999, 50000)):
        transfer(india, defined, f"nia-p{1 + i % 2}", "nse-e1", amount, f"2026-11-0{i + 1}")
    assert "structuring" not in found(ctx_for(india), "nse-e1")  # only two just under
    transfer(india, defined, "nia-p1", "nse-e1", 47500, "2026-11-05")
    finding = found(ctx_for(india), "nse-e1")["structuring"]
    assert finding.summary.startswith("3 payments in of ₹45,000 to ₹49,999 within 5 days")


def test_fan_in_and_fan_out_need_four_parties_within_a_week(india, defined):
    people = ["nia-p1", "nia-p2", "sansad-mp1", "sansad-rel1"]
    for i, person in enumerate(people):
        transfer(india, defined, person, "nse-e1", 1000, f"2026-11-{1 + 3 * i:02d}")  # 1st to 10th: too spread out
    assert "fan_in" not in found(ctx_for(india), "nse-e1")
    for i, person in enumerate(people):
        transfer(india, defined, "nse-e2", person, 1000, f"2026-11-2{i}")
    assert found(ctx_for(india), "nse-e2")["fan_out"].summary == "4 different receivers within 4 days, ₹4,000 in all"


def test_money_that_comes_back(india, defined):
    transfer(india, defined, "nia-p1", "nia-p2", 300000, "2026-11-01")
    transfer(india, defined, "nia-p2", "nse-e2", 290000, "2026-11-03")
    assert "round_trip" not in found(ctx_for(india), "nia-p1")
    transfer(india, defined, "nse-e2", "nia-p1", 280000, "2026-11-06")
    ctx = ctx_for(india)
    for party in ("nia-p1", "nia-p2", "nse-e2"):
        assert found(ctx, party)["round_trip"].summary == "Money went round 3 parties and came back within 6 day(s)"
    # A cycle that is out of date order from every starting point is not money coming back.
    transfer(india, defined, "sansad-mp1", "sansad-rel1", 100000, "2026-11-10")
    transfer(india, defined, "sansad-rel1", "nse-e1", 100000, "2026-11-08")
    transfer(india, defined, "nse-e1", "sansad-mp1", 100000, "2026-11-12")
    ctx = ctx_for(india)
    assert not any("round_trip" in found(ctx, p) for p in ("sansad-mp1", "sansad-rel1", "nse-e1"))


# --- Where patterns show up ------------------------------------------------------------------

def test_object_sets_and_rules_can_select_by_pattern(bank, defined):
    ctx = ctx_for(bank, "asha")
    pick = lambda wanted: {i["id"] for i in objectsets.evaluate(ctx, {"type": "Agent", "patterns": wanted}, None)["items"]}
    assert pick(["fan_in"]) == {"demobank-cust-C007"}
    assert pick(["any"]) == {"demobank-cust-C005", "demobank-cust-C006", "demobank-cust-C007"}
    with pytest.raises(ValueError, match="patterns: a list of any of"):
        objectsets.evaluate(ctx, {"patterns": ["smurfing"]})
    from ontology_engine import rules
    rules.save(bank, defined, "asha", "Mules", {"type": "Agent", "patterns": ["fan_in", "pass_through"]})
    assert {a["subject"] for a in rules.run(bank, defined, "Mules")["alerts"]} == {
        "demobank-cust-C005", "demobank-cust-C007"}


def test_cli_query_by_pattern(bank, capsys):
    bank.db.commit()
    assert cli.main(["--db", str(bank.path), "--as", "asha", "sets", "query", "patterns=npo_to_business"]) == 0
    assert "Test Seva Trust [NonProfit]" in capsys.readouterr().out
