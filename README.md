# Ontology engine · India

A graph engine for counter-terrorism financing (CTF) and financial
intelligence work in India, modelled on Palantir Foundry's Ontology. It
models people, organizations, money (bank accounts, UPI IDs, crypto
wallets, transfers), Indian identifiers, places, lists and investigation
cases as one typed graph. Every fact records which source said it, how
confident we are, and when it was true. Analysts change the graph only
through actions that are checked, permissioned and logged.

It loads India's own lists next to the US and UN ones:

| Dataset | What it is | Records |
|---|---|---|
| `in_mha_banned` | MHA's UAPA lists: First Schedule terrorist organisations, Fourth Schedule individual terrorists, section 3 unlawful associations | 46 + 80 + 25 |
| `in_nia_wanted` | NIA Most Wanted, each with the NIA case (RC number) they are wanted in | 494 people, 208 cases |
| `in_nse_debarred` | Entities debarred or warned by SEBI and the stock exchanges, most with a PAN | 14,440 |
| `in_sansad` | Members of the Lok Sabha and Rajya Sabha (politically exposed persons), their terms and relatives | 2,673 members, 5,727 relatives |
| `ofac_sdn`, `un_sc` | US Treasury OFAC SDN list and UN Security Council Consolidated List (terrorism programs) | 3,400 and 473 |

The India datasets come from [OpenSanctions](https://www.opensanctions.org/),
which transcribes the official lists daily. Its data is free for
non-commercial use under CC BY-NC 4.0; commercial use needs a licence from
OpenSanctions.

## How it maps to Palantir's Ontology

| Palantir | Here |
|---|---|
| Object types and properties | Entity types in [`ontology.yaml`](ontology_engine/ontology.yaml), with inheritance. Every value carries its source, confidence and dates. |
| Link types | Relationships in `ontology.yaml`, with the types each end may be. |
| Value types | `pan`, `gstin`, `cin`, `ifsc`, `upi` ([`india.py`](ontology_engine/india.py)): formats and check digits. |
| Interfaces | Abstract types such as Agent, Identifier, Location and FinancialInstrument, whose properties and links every subtype shares. |
| Action types | [`actions.yaml`](ontology_engine/actions.yaml): parameters, minimum role, submission criteria and edits. Applied atomically, logged, revertible. |
| Functions | [`functions.py`](ontology_engine/functions.py): risk score, exposure, PEP status, identifier checks, shared identifiers, transaction patterns, case summary. Also used as action criteria. |
| Object sets | [`objectsets.py`](ontology_engine/objectsets.py): saved, named queries re-evaluated against current data. |
| Roles | viewer < analyst < supervisor < admin; each action names the lowest role that may run it. Loading a mapped file needs a supervisor. |
| Markings | `kyc`, `fiu`, `le_sensitive` ([`security.py`](ontology_engine/security.py)): a user sees a dataset only if they hold all its markings. What actions write inherits the markings of what they touch. |
| Sign-in and checkpoints | Passwords (PBKDF2), expiring sessions, lockout, and a security log of sign-ins and every role and marking change. |
| Automate (objects added to an object set) | Alert rules ([`rules.py`](ontology_engine/rules.py)): a watched object set, optionally with a minimum risk score. Each new arrival raises an Alert through an action. Rules run after every load, on a schedule or on demand. |
| Inbox workflow (Workshop) | The web app's Alerts page: dismiss an alert with a reason, or escalate it to a case. |
| Object Explorer and Object Views | The web app (`serve`): search and filters, one page per object, actions in place. |
| Ontology Manager | The web app's Ontology page and `schema` / `actions` / `fn` commands (read-only; definitions live in YAML). |
| Backing datasources (Pipeline Builder's ontology outputs) | Mappings ([`ingest/mapped.py`](ontology_engine/ingest/mapped.py)): a YAML file that turns each row of a CSV, such as a bank's customer file, into objects, identifiers and links. |
| Data expectations | Checks in each mapping: unique keys, rejected rows, invalid values, references to unknown objects, a snapshot much smaller than the last. If one fails, nothing is written. |
| Data lineage | Each load records its file's and mapping's SHA-256 and who ran it. `lineage ID` traces every fact to its run, file and row, or to the action that wrote it. |

## Quick start

Needs Python 3.12+ and PyYAML (`py -m pip install pyyaml pytest`). The
commands use the Windows `py` launcher; on Linux or macOS, use `python3`.

Load the US and UN lists:

```bash
py -m ontology_engine fetch-ofac
```

```bash
py -m ontology_engine ingest-ofac
```

```bash
py -m ontology_engine fetch-un
```

```bash
py -m ontology_engine ingest-un
```

Load India's lists, states and union territories:

```bash
py -m ontology_engine fetch-opensanctions
```

```bash
py -m ontology_engine ingest-opensanctions
```

Propose matches between India's lists and the others, for review:

```bash
py -m ontology_engine propose-matches --left in_mha_banned --right ofac_sdn
```

```bash
py -m ontology_engine propose-matches --left in_nia_wanted --right in_mha_banned
```

Load a bank's customer file, transactions and STR register, through
mappings. The Demo Bank files in `examples/demo_bank/` are fictional. They
are marked `kyc` and `fiu`, so whoever loads them must hold both. Your login
becomes the admin on first use, and an admin can grant themselves markings:

```bash
py -m ontology_engine markings grant YOUR_LOGIN kyc
```

```bash
py -m ontology_engine markings grant YOUR_LOGIN fiu
```

```bash
py -m ontology_engine ingest-csv examples/demo_bank/customers.yaml examples/demo_bank/customers.csv
```

```bash
py -m ontology_engine ingest-csv examples/demo_bank/transactions.yaml examples/demo_bank/transactions.csv
```

```bash
py -m ontology_engine ingest-csv examples/demo_bank/strs.yaml examples/demo_bank/strs.csv
```

Set a password for the web app, then open it at http://localhost:8765:

```bash
py -m ontology_engine passwd YOUR_LOGIN
```

```bash
py -m ontology_engine serve
```

From the command line:

```bash
py -m ontology_engine search "Dawood Ibrahim"
```

```bash
py -m ontology_engine fn risk_score mha-Q553191
```

```bash
py -m ontology_engine sets query list_kinds=debarment state=GJ type=Company
```

```bash
py -m ontology_engine act open-case "title=UPI layering ring" priority=high agency=FIU-IND
```

Other commands: `schema [Type]`, `stats`, `show ID`, `network ID --hops N`,
`path ID ID`, `exposure ID`, `matches`, `decide`, `actions [NAME]`, `audit`,
`revert RUN`, `users [NAME ROLE]`, `fn [NAME ID]`,
`sets query|save|show|list|delete`, `ingest-csv MAPPING FILE [--dry-run]`,
`runs [DATASET]`, `lineage ID`, `markings [grant|revoke|mark|unmark]`,
`passwd NAME`, `security-log`, `rules [add|run|show|enable|disable|delete]`,
`alerts`. Add `-h` to any command for its options.
The database is `data/ctf.db` (change it with `--db`). Act and read as
someone else, with their role and markings, with `--as NAME`.

By default `ingest-ofac` keeps the terrorism programs (SDGT, SDT, FTO): about
3,400 of OFAC's 19,500 entries. It also keeps every entry they are linked to,
even under other programs. Use `--programs all` for everything. Likewise,
`ingest-un` keeps the Al-Qaida and Taliban lists: 473 of the UN's 1,007
entries. Use `--lists all` for everything. `fetch-opensanctions` and
`ingest-opensanctions` take any OpenSanctions dataset names, such as
`eu_fsf` or `gb_fcdo_sanctions`; with none, they load the four India datasets.

Run the tests with `py -m pytest`. They use small fictional exports, defined
in `tests/conftest.py`.

## The India layer

### Identifiers that link records by themselves

Indian identifiers encode structure, and each becomes a node with the same id
from every source. Two records that share one are connected without any
matching step.

| Identifier | What the engine reads from it |
|---|---|
| PAN `ABCPE1234F` | 4th letter: holder type (P individual, C company, F firm, T trust, ...). 5th: the surname's or name's initial. |
| GSTIN `27ABCPE1234F1Z5` | State (first two digits), the holder's PAN (linked automatically), check character (verified). |
| CIN `U85300DL2015NPL123456` | Listed or not, NIC industry, state, year, class. `NPL` is a section 8 non-profit. |
| IFSC `HDFC0001234` | Bank and branch: accounts link to a BankBranch, which links to its bank. |
| UPI ID `name@okhdfcbank` | Payment app and bank behind the handle. |
| Aadhaar | Verhoeff check digit. Stored only as a keyed hash and its last four digits (see Privacy). |
| Mobile | Normalized to +91, so `098765 43210` and `+91 98765 43210` are one node. |

The SEBI/NSE list gives 11,700 entities as "LegalEntity" with only a name and
a PAN. The importer types them from the PAN's holder code: 9,161 people,
2,128 companies and 438 other organizations.

### Places

All 36 states and union territories are Region nodes with their ISO 3166-2
and GST codes. Free-text addresses from Indian sources are placed in the
state they name ("Bhopal, Madhya Pradesh"), skipping foreign namesakes
("Lahore, Punjab, Pakistan"). GSTINs and CINs link to their state. So
`state=GJ` finds everyone with an address, GSTIN or CIN in Gujarat.

### Cases, wanted lists and PEPs

- **NIA cases.** Case numbers in NIA notices (RC-02/2016/NIA/KOC) become
  CriminalCase nodes. People wanted in the same case are two links apart.
- **Politically exposed persons.** Each term of office is its own
  HOLDS_POSITION link with dates. Relatives are linked with FAMILY_OF.
  `pep_status` reports PEP or RCA (relative or close associate) status.
- **Kinds of list.** Every list has a `list_kind`: sanctions, terrorist
  designation, unlawful association, wanted, debarment or regulatory
  warning. A listing that has ended, such as a lapsed debarment, stays on
  record but no longer counts as exposure.

### Matching India's lists to the others

OpenSanctions records which entries on other lists describe the same entity.
For Dawood Ibrahim's MHA entry it names `ofac-9758` and `unsc-112138`. These
are kept as `external_id`s, and the UN importer records each entry's
`unsc-` DATAID the same way. When two records share one, the match proposal
gets strong evidence ("another source links them"). It still waits for a
supervisor to confirm it.

On the current lists, MHA against OFAC gives 55 proposals, 25 of them at
0.95 or above, and NIA against MHA gives 57, 38 at 0.95 or above. A
cross-reference also lets a contained name through, so NIA's "Lakhbir Singh
Rode" now meets MHA's "Lakhbir Singh", and NIA's "Masood Azhar" meets the
UN's "Mohammed Masood Azhar Alvi". Some lists
group differently. MHA lists Harkat-ul-Mujahideen, Harkat-ul-Ansar and HuJI
as one organisation; OFAC and the UN list them separately. That MHA entry
therefore matches several records, and the ambiguity check holds each pair
for one-by-one review.

## Loading your own files

A bank's customer file, its transactions or its STR register load through a
**mapping**: a YAML file that says what each row describes. No importer
code is needed. Each row goes through the same validation as everything else:
PAN formats, GSTIN and Aadhaar check digits, property types, allowed link
ends. The full format is in the docstring of
[`ingest/mapped.py`](ontology_engine/ingest/mapped.py). Complete examples are in
[`examples/demo_bank/`](examples/demo_bank).

```yaml
dataset: {id: demo_bank_customers, title: Demo Bank customer master, snapshot: true}
record_id: "cust {customer_id}"
required: [customer_id, full_name]
objects:
  customer:
    id: "demobank-cust-{customer_id}"
    type: {column: constitution, map: {Individual: Person, Private Limited: Company, Trust: NonProfit}}
    type_from_pan: pan            # when the constitution is blank, the PAN's 4th letter decides
    properties:
      name: full_name
      birth_date: {column: dob, date: "%d-%m-%Y"}
    identifiers:
      pan: pan
      aadhaar: aadhaar
      phone: mobile
      bank_account: {column: account_number, ifsc: ifsc}
    address: address
expectations:
  unique: [customer_id]
  max_rejected_rows: 1%
  max_shrink: 20%
```

What a mapping can say:
- **Objects.** A row can describe several objects:
  - records with their own id and type (a customer, an STR);
  - shared identifiers (an account, a UPI ID, a branch);
  - references to objects already loaded (`ref:`), such as the customer an
    STR is about.
- **Links** between them, with a key, dates and properties. A transfer's
  `from: [debit_vpa, debit_account]` takes whichever the row has.
- **Values.** A column, a template (`"{first} {last}"`) or a fixed value,
  with `map:`, `default:`, `date:` and `split:`.
- **Snapshot or incremental.** A snapshot file restates the whole dataset,
  as a customer master does, so a customer missing from the next file stops
  being current. It is kept as history. An incremental file only adds, as a
  month of transactions does. Reloading it changes nothing, because each
  transfer's id comes from its UTR.

Because accounts, UPI IDs, PANs and phones are shared nodes, the files join
up by themselves:
- a transfer reaches the customers who hold the accounts at each end;
- an STR raises its subject's `risk_score`;
- a customer whose PAN is also on the SEBI/NSE debarment list is two links
  from the debarred entity.

In the Demo Bank files:
- two customers share a mobile number and an address;
- a proprietorship trades on its owner's PAN;
- a trust and a customer receiving a burst of UPI payments both pay into the
  same exporter. `transaction_patterns` finds structuring, fan-in and
  pass-through on that customer, pass-through on the exporter, and a
  non-profit paying a business (see "Transaction patterns").

**Checks.** Rows that cannot be used are rejected and counted, with their line
numbers. Examples are an empty required column, an unknown type, or a
transfer with no receiver. Invalid values are dropped and counted, such as a
PAN with the wrong shape or an Aadhaar failing its check digit. Then the
mapping's expectations decide whether the file is accepted:

| Check | Default | Fails when |
|---|---|---|
| `min_rows` | 1 | Fewer rows are accepted |
| `unique: [columns]` | none | A key repeats within the file. Empty keys are ignored. |
| `max_rejected_rows` | 1% | More rows are rejected |
| `max_invalid_values` | none | More values are dropped |
| `max_unresolved_refs` | none | More rows point at objects not in the database |
| `max_shrink` | 50%, snapshots only | The file is this much smaller than the last accepted one, so it would retire that many records. Usually the file was cut short. |

Limits are a count (`3`) or a share of the rows read (`"2%"`); `null` turns a
default off. If any check fails, nothing is written. The run is still logged,
with the reasons. Use `--dry-run` to see the full report without writing.

**Lineage.** Each load's report (`runs`) records:
- the file's path, size and SHA-256;
- the mapping and its SHA-256;
- who ran it;
- every check's result.

Each fact keeps its row's record id. `lineage ID` shows, for every fact and
link of an object, the run, file and row it came from. For facts an analyst
wrote, it shows the action.

**Who may load.** Loading a file needs the supervisor role, because it
changes what everyone sees. A mapping cannot write to another importer's
dataset (such as `ofac_sdn`). Two mappings cannot share a snapshot dataset,
since loading one would retire the other's records.

## Actions, roles and the audit log

Analysts change the graph only through action types defined in
[`actions.yaml`](ontology_engine/actions.yaml):

| Action | Role | What it does |
|---|---|---|
| open-case, add-case-subject, set-case-status | analyst | Work an investigation |
| close-case, reopen-case | supervisor | Closing needs a closure note |
| record-report | analyst, holding `fiu` | An FIU-IND report: STR, CTR, CBWTR, NTR or CCR. What it writes is marked `fiu`. |
| record-transfer | analyst | UPI, NEFT, RTGS, IMPS, hawala, cash and more, with a confidence |
| create-entity, add-identifier, link-entities, add-note | analyst | Add what a source does not have, e.g. a bank's customer |
| confirm-match, reject-match | supervisor | Entity-resolution decisions |
| raise-alert, dismiss-alert, escalate-alert | analyst | Alerts: raised by rules or by hand, dismissed with a reason, or escalated to a case with the alert as evidence |

Running an action:
1. checks the user's role,
2. works out the markings of what it will write (see "Markings and
   sign-in") and checks the user holds them,
3. validates every parameter: objects must exist, be visible to the user and
   be of the right type, and PANs, GSTINs, dates and enums must be valid,
4. runs its submission criteria, e.g. "the case is open",
5. applies its edits in one transaction.

What it writes goes to the `analyst` dataset, or to a marked one such as
`analyst+kyc`. Each statement's record id is the run id. Every submission is
logged in `action_runs` with its markings, including rejected ones with the
reason, e.g. "close-case needs the supervisor role or above; asha is
analyst".

A supervisor can revert a run. Its statements are removed, and values it
replaced (such as a case's earlier status) are restored. Reverting is refused
while a later run builds on what it created.

The first person to use a database becomes its admin, who adds users with
`users NAME ROLE`.

## Markings and sign-in

**Markings** decide who sees what, as Foundry's markings do. They are
defined in [`actions.yaml`](ontology_engine/actions.yaml):

| Marking | For |
|---|---|
| `kyc` | Customer due-diligence records from reporting entities: identity, accounts, transactions |
| `fiu` | FIU-IND reports and what is derived from them; confidential under PMLA |
| `le_sensitive` | Investigation detail not to be shared beyond the agencies working the case |

A dataset carries markings, and a user holds markings. You see a dataset
only if you hold every marking on it. That applies to admins too. Datasets
with no markings, such as the public lists, are visible to everyone.

Every fact is a statement from one dataset, so the rule applies everywhere
at once:
- object pages, search and the graph;
- functions, so `risk_score` counts only STRs you may see;
- exposure, paths and the match queue;
- lineage, ingest runs and the audit log.

An object no visible statement says exists is not there for you: its page
says "No object", the same as for an id that doesn't exist. Links to it
disappear. A node that a marked and a public source share, such as a phone
number, shows only the public facts, and its name and type are worked out
from those alone.

**Where markings come from:**
- **Mapped files.** A mapping marks its dataset with `dataset: markings: [kyc]`.
  The loader must hold the markings. A later load can add markings but not
  drop them.
- **Actions.** What an action writes inherits the markings of every object
  it touches. A note on a `kyc` customer is marked `kyc`, and so is a case
  opened about them. An action type can add its own markings
  (`record-report` adds `fiu`), and the user can add more that they hold
  (`act ... --mark le_sensitive`, or the checkboxes on the web form). The
  user must hold all of them, so nobody writes what they could not read back.
- **Admins.** `markings mark DATASET MARKING` marks any dataset. Removing a
  marking (`markings unmark`) needs an admin who holds it.

```bash
py -m ontology_engine markings
```

```bash
py -m ontology_engine markings grant asha kyc
```

**Sign-in.** The web app needs a name and password. An admin sets them on
the command line; users can change their own:

```bash
py -m ontology_engine passwd asha
```

How it works:
- **Passwords** are stored as PBKDF2-SHA256 hashes with a random salt.
- **Sessions** use an HttpOnly, SameSite=Strict cookie. The database keeps
  only a hash of the session token.
- **Expiry.** A session ends after an hour idle, or twelve hours in all.
  Setting a password ends that user's other sessions.
- **Lockout.** Five failed attempts in a row lock an account for fifteen
  minutes. The error message is the same for an unknown name and a wrong
  password.
- **Security log.** These go to `security-log` (admins only): sign-ins,
  failures, lockouts, sign-outs, password changes, role changes, markings
  granted and revoked, datasets marked and unmarked.

**The command line** is not signed in. `--as NAME` picks whose role and
markings apply, and the default is your computer login. Anyone who can run
it can read the database file directly anyway. So protect `data/ctf.db`
(and `data/pii.key`) with the operating system's file permissions, or disk
encryption, and keep the web app as the way others reach the data.

## Alert rules

An alert rule watches a search and raises an alert for each object that
newly matches it, like Foundry Automate's "objects added to an object set".
For example, bank customers whose risk score reaches 40:

```bash
py -m ontology_engine rules add "Risky customers" type=Agent datasets=demo_bank_customers --min-risk 40
```

```bash
py -m ontology_engine rules run --dry-run
```

**What a rule is:**
- An object set definition: the same filters as `sets`, such as `type`,
  `datasets`, `exposed`, `near`, `state` and `props`, or `set=NAME` to
  follow a saved set.
- Optionally `--min-risk N`, which keeps only objects whose `risk_score`
  reaches N.
- A severity: `auto` (the risk score's band) or a fixed one.
- At most `--max-alerts` alerts per run (default 50). The riskiest come
  first; the rest wait for the next run.

**How runs work:**
- Each run compares the set with the last run. Each object that has newly
  entered gets an Alert object, with the risk score and its reasons.
- An object that leaves the set and comes back raises a new alert.
- `--from-now` records who is already in the set without alerting, so only
  later arrivals raise alerts. Watching the NIA wanted list from now takes
  about two seconds.

**When rules run:**
- after every load (`ingest-*`, unless `--no-rules`), since new data is what
  brings objects into a set;
- with `rules run`;
- from the web app's Alerts page.

To run them on a schedule, use Windows Task Scheduler, for example hourly:

```powershell
schtasks /Create /TN "Ontology engine rules" /SC HOURLY /TR "py -m ontology_engine --db C:\path\to\data\ctf.db rules run"
```

**Ownership and markings.** A rule runs as its owner, an analyst or above,
and sees only what the owner's markings allow. Its alerts are raised
through the `raise-alert` action, so each is in the audit log under the
owner's name.

Each alert carries every marking of the data its owner can see. An object's
membership and risk score can rest on any of that data. A supervisor's rule
may alert on a customer only because of an STR (marked `fiu`); that alert
must not tell a `kyc`-only analyst that the STR exists. To alert analysts
who hold fewer markings, let one of them own the rule.

Others see a rule exists, but its last run's counts only if they hold at
least the owner's markings. Only the owner or a supervisor can run, change,
disable or delete a rule. Rules never watch alerts.

**Alerts** are ontology objects (type `Alert`, linked to their object by
`ALERT_ON`). `alerts` lists the open ones you can see, most severe first.
Analysts dismiss one with a reason (`dismiss-alert`), or escalate it
(`escalate-alert`). Escalating opens a case with the object as subject and
the alert as evidence. Both inherit the alert's markings like any action.

## Functions

| Function | On | Returns |
|---|---|---|
| `risk_score` | people, organizations, accounts | 0 to 100, with a reason for every point. Listing (by kind), exposure through up to 3 links (discounted by distance and path confidence), PEP status, STRs, identifier warnings, transaction patterns (up to +30). |
| `transaction_patterns` | people, organizations, accounts | Money in and out across the holder's accounts and UPI IDs, main counterparties, and the patterns found, each with its transfers |
| `exposure` | anything | Listed objects nearby, with the path to each |
| `designations` | anything | Every list the object is on, across merged records, active or ended |
| `identifier_checks` | people, organizations | PAN holder type against the record's type, PAN initial, more than one PAN, a PAN shared with other records, section 8 companies |
| `shared_identifiers` | people, organizations | Other records using the same PAN, phone, UPI ID, account or street address |
| `pep_status` | people | Offices held, and relatives in office |
| `case_summary` | cases | Status, subjects ranked by risk, evidence, history from the audit log |

The score ranks what to look at first. It decides nothing by itself.

## Transaction patterns

[`patterns.py`](ontology_engine/patterns.py) looks for money-laundering and
terrorist-financing typologies in the transfers you may see:

| Pattern | Fires when (defaults) | Points |
|---|---|---|
| `structuring` | 3 or more transfers within 10% under ₹50,000, ₹2,00,000 or ₹10,00,000, within 7 days, in or out | 10 |
| `fan_in` | 4 or more different senders within 7 days: a collection account, typical of mules | 10 |
| `fan_out` | 4 or more different receivers within 7 days | 5 |
| `pass_through` | ₹1,00,000 or more in, and 80% of it out again, within 3 days | 10 |
| `round_trip` | money comes back to where it started through up to 4 parties within 30 days, each step on or after the last | 15 |
| `npo_to_business` | a non-profit pays ₹1,00,000 or more to businesses (FATF Recommendation 8) | 10 |

Why those thresholds:
- **₹50,000:** above it, a cash deposit needs a PAN.
- **₹2,00,000:** the most cash one person may receive from another in a day.
- **₹10,00,000:** above it, cash transactions are reported to FIU-IND.

All the thresholds are constants at the top of `patterns.py`.

**Grouped by holder.** Patterns belong to people and organizations, so
each account, UPI ID or wallet counts for its holder, and so does the
account a UPI ID pays into:
- Money that reaches someone's UPI ID and leaves from their bank account is
  theirs on both sides.
- Moving money between their own accounts is not a transfer to anyone.
- An outside payer's UPI ID with no known holder is a party of its own.

**Where patterns show up:**
- `risk_score` adds each pattern's points, up to +30, with the pattern as
  the reason.
- `transaction_patterns` shows the totals, counterparties and the transfers
  behind each pattern.
- The object set filter `patterns` selects by pattern, e.g.
  `sets query patterns=fan_in`, or `patterns=any`.
- Alert rules can watch patterns, e.g.
  `rules add "Mules" type=Agent patterns=fan_in,pass_through`.
- Explore has a "Transaction pattern" filter, so Watch can turn it into a
  rule.

Only transfers you may see count, so an analyst without `kyc` sees no
pattern in bank transactions. A pattern is a reason to look, not a finding.
The thresholds are crude, and transfers in other currencies count only for
fan-in, fan-out and round trips.

## Object sets

A saved query, re-evaluated each time it is used. Filters:
- `type`, `search`, `datasets` and `list_kinds`
- `state`: Indian state or UT code
- `near`: within N links of an object
- `exposed`: within N links of any listed object
- `patterns`: showing transaction patterns, e.g. `fan_in`, or `any`
- `props`: property values
- `ids`: a fixed list

For example, `type=Company list_kinds=debarment state=GJ`, or
`type=Person exposed=1` for everyone one link from a listed object. Save one
from any search in the web app, or with `sets save NAME key=value ...`.

## The web app

`serve` starts a local web app with no dependencies beyond the standard
library. Pages:
- **Explore:** search names, PANs, GSTINs, UPI IDs or mobile numbers, and
  filter by type, list, source, state and distance from a listed object.
  **Watch** turns the current search into an alert rule.
- **Alerts:** the open alerts you can see, most severe first, with Dismiss
  and Escalate, and every rule with its last run. Owners and supervisors
  can run a rule now.
- **Object pages:** the list stamps, facts tagged with their sources, links,
  a neighbourhood graph, function results, and the actions that apply.
- **Cases** and **Match review.**
- **Audit log,** with revert.
- **Ontology:** every type, link, action, function, value type, role and
  marking.

Everyone signs in. The top bar shows who you are, your role and the
markings you hold. Marked objects and sources carry their markings as red
badges. Each set of visible datasets gets its own cached graph, which costs
about 0.3 seconds more to build than the full one on the current lists.

## Privacy and security

- **Aadhaar.** Numbers are validated, then reduced to a keyed hash (the node
  id) and the last four digits. The full number is never stored, not even in
  the audit log. The key is in `data/pii.key`, created on first use, or the
  `ONTOLOGY_PII_KEY` environment variable. Without the key, the same number
  cannot be matched again, so back the key up.
- **Loaded files.** The same applies to Aadhaar numbers in a mapped file,
  including in the run report's samples of rejected values. The database
  keeps only the file's path and SHA-256, not the file itself. The file
  still holds the full numbers, so keep it where only those who need it can
  read it.
- **Sign-in and markings.** See "Markings and sign-in". The web app listens
  on this computer only (127.0.0.1) by default. It refuses requests carrying
  another site's Origin or another host name, and sends a strict Content
  Security Policy.
- **Plain HTTP.** The server speaks plain HTTP. Before others reach it over
  a network, put an HTTPS proxy in front of it. Start it with
  `serve --host ... --https` so session cookies are sent only over HTTPS.
- **Licences.** OpenSanctions data is CC BY-NC 4.0. Official MHA, NIA and
  SEBI publications are the authoritative versions.

## The ontology

[`ontology_engine/ontology.yaml`](ontology_engine/ontology.yaml) is the
single definition of entity types, their properties, and which relationships
may connect which types. Everything written to the store is checked against
it. Run `py -m ontology_engine schema` for an overview.

| Area | Types | Key relationships |
|---|---|---|
| Agents | Person, Organization (Company, NonProfit, FinancialInstitution, BankBranch, MoneyServiceBusiness, ArmedGroup, GovernmentBody) | MEMBER_OF, LEADER_OF, DIRECTOR_OF, ACTS_FOR, OWNS, BENEFICIAL_OWNER_OF, ASSOCIATE_OF, FAMILY_OF, LINKED_TO |
| Money | BankAccount, UpiId, CryptoWallet | HOLDS_ACCOUNT, LINKED_ACCOUNT, ACCOUNT_AT, BRANCH_OF, CONTROLS_WALLET, TRANSFERRED_TO, FUNDED |
| Identifiers | PAN, GSTIN, CIN, Aadhaar, IdentityDocument, Email, Phone, Website, SocialMediaAccount, IPAddress, Device | HAS_IDENTIFIER, DERIVED_FROM, COMMUNICATES_WITH |
| Places | Country, Region (incl. Indian states and UTs), City, Address | LOCATED_IN, HAS_ADDRESS, BASED_IN, OPERATES_IN, BORN_IN, NATIONAL_OF, REGISTERED_IN |
| Assets | Vessel, Aircraft | OWNS, OPERATES |
| Public office | Position | HOLDS_POSITION |
| Investigation | Case, Report (FIU-IND), CriminalCase (e.g. NIA), Alert | CASE_SUBJECT, CASE_EVIDENCE, REPORTED_IN, FILED_BY, ACCUSED_IN, ALERT_ON |
| Events | Incident | PARTICIPATED_IN, CLAIMED_RESPONSIBILITY, OCCURRED_AT |
| Designations | SanctionsProgram (any list, with its `list_kind`) | DESIGNATED_UNDER |
| Resolution | (any) | SAME_AS |

Design rules:

- **Identifiers are nodes, not properties.** A passport number, crypto
  address, phone number or website gets the same id from every source, after
  normalization (`model.identifier_id`). Two records that share one are
  therefore connected, with no matching step needed. For example, a bank
  customer whose phone number appears on the SDN list is two hops from the
  designated entity.
- **"Terrorist" is a claim, not a type.** Designations are `DESIGNATED_UNDER`
  edges to a sanctions program. How a source describes an agent goes in
  `classification`.
- **Hubs are not traveled through.** Countries, regions, cities, sanctions
  programs, banks, public offices, cases and FIU reports are marked
  `pass_through: false`. Graph searches can
  reach them but not pass through them, so two people born in the same
  country, or listed under the same program, do not appear connected.

## How facts are stored

The store (`store.py`, SQLite) holds **statements**: a subject, a property,
a value, the dataset and source record it came from, a confidence, when it
was true in the world (`valid_from`/`valid_to`), and when our sources asserted
it (`first_seen`/`last_seen`). That an entity or edge exists at all is itself
a statement, so links have provenance too. The `entities` and `edges` tables
are indexes over the statements, for fast traversal.

Uncertain facts carry lower confidence. Two examples from OFAC: "nationality
possibly Palestinian" becomes a `NATIONAL_OF` edge at 0.5. A "Linked To:"
name that only fuzzily matches an entry is stored at the match score.
Exposure paths report the product of their edge confidences.

A dataset is either a **snapshot**, which restates everything on each run
(as a sanctions list does), or **incremental**, such as analyst notes. When a
snapshot run leaves a statement out, for example because an entry was
delisted, that statement stops being current. It is kept for history but no
longer used by searches.

## The OFAC importer

`ingest/ofac.py` reads OFAC's legacy CSV export (`SDN.CSV`, `ADD.CSV`,
`ALT.CSV`) and turns its free-text remarks into structure:

- aliases and former names
- birth dates and date ranges
- places of birth (city, then country)
- nationalities
- around 50 kinds of identity and company-registration documents
- crypto wallets, emails, phones and websites
- vessel and aircraft details
- addresses (address, then city, then country or region)
- `Linked To:`, aircraft operator and vessel owner references, resolved to
  the entries they name

A role such as "Financial Officer of X" becomes a `MEMBER_OF` link with that
role. Remarks that no rule recognizes are kept as `notes`, and the run report
counts them, which shows which rule to add next.

## The UN importer

`ingest/un.py` reads the UN Security Council Consolidated List XML. It gives
birth dates, places, documents and addresses as separate fields, so it needs
less parsing than OFAC's export. It also adds things OFAC's export lacks:
- **Listing dates:** stored as the `valid_from` of `DESIGNATED_UNDER`.
- **Provinces:** a city links to its province, and the province to its country.
- **Alias quality:** "Low" quality aliases, often common nicknames, become
  `weak_alias`. They are shown but never used for matching.

Both importers build places and documents through `ingest/builder.py`. So
the same city, address or passport from either list gets the same node. 105
documents and 124 birth cities are shared this way, connecting UN and OFAC
records before any matching.

## Matching records across lists

Most people and groups on the UN terrorism lists are also on OFAC's. Before
analysis can combine what the two lists say, someone has to decide which
records are the same. `resolve.py` proposes those pairs and leaves the
decision to an analyst:

```bash
py -m ontology_engine propose-matches
```

```bash
py -m ontology_engine matches --limit 20
```

```bash
py -m ontology_engine decide confirm un-QDi.080 ofac-7264
```

A pair becomes a candidate in one of three ways, comparing every name and
alias of the two records:

| Route | Starting score |
|---|---|
| Names at least 0.85 similar | The similarity |
| People only: every word of one name is in the other, and the records share a birth year, document, cross-reference or street address | 0.85 |
| Names at least 0.80 similar, and the records share a document, full birth date or cross-reference | The similarity |

The second route exists because lists add middle names and patronymics that
others leave out. "Hamza bin Laden" and "Hamza Usama Muhammad bin Laden" are
only 0.67 similar as whole names. The shorter name needs two distinctive
words, not counting titles such as Haji, Hafiz or Mullah. Without something
shared beyond the name, "Amir Khan" would match every longer name that
contains it. Groups are left out, because a group whose name contains
another's is usually a branch ("Islamic State West Africa Province"). The
third route keeps a spelling difference from hiding a shared passport or
birth date: "Abd Allah Mohamed Ragab" and "Abdullah Muhammad Rajab" are 0.81
similar. A 1 January birth date does not count for it, since lists use that
date when only the year is known.

Other evidence then moves the score up or down, and each step is listed so
the analyst can see why:

| Evidence | Effect |
|---|---|
| Same identity document number | +0.15 (strong) |
| Another source links them (e.g. an OpenSanctions referent) | +0.15 (strong) |
| Same full birth date | +0.05 (strong) |
| Same street address | +0.05 (strong for groups, weak for people) |
| Same birth year | +0.02 (weak) |
| Birth dates on both, no year in common | −0.30 |
| A nationality in common | +0.03 (weak) |
| Nationalities on both, none in common | −0.05 |

Without strong evidence, some matches are capped, because some names prove
little on their own:

| Case | Cap |
|---|---|
| A person matched on name alone | 0.85 |
| A group matched through an alias | 0.85 |
| An inexact name | 0.80 |
| A name with one distinctive word ("Abu Anas") | 0.75 |

The alias cap exists because lists file related groups under each other's
names. OFAC lists "al-Jamaah al-Islamiyah" as an alias of the Lebanese Muslim
Brotherhood, a different group from Indonesia's Jemaah Islamiyah.

A proposal needs a final score of 0.75, with one exception. Lists often
disagree on birth dates, through typos, estimates and transposed digits, and
a birth conflict alone pulls an exact name match down to 0.70. So a pair whose
names match exactly, with two distinctive words, is still proposed down to
0.65, at the bottom of the queue, marked "kept for review". OFAC gives Iyad Ag
Ghali's birth year as 1954 and the UN as 1958; for Salim Julkipli the lists
say 1967 and 1976. The exception applies only at the default threshold:
`propose-matches --min-score 0.9` still means 0.9.

One more check runs after scoring. A record that reaches the top band (0.95)
with two records of the other list is ambiguous, because confirming both
would merge those two records as well. Both proposals are capped at 0.9 and
need review one by one. A pair an analyst has rejected no longer counts.

This caught a real case. OFAC lists the Revival of Islamic Heritage Society
twice: its Kuwait headquarters (ofac-10923) and its Pakistan and Afghanistan
offices (ofac-7149). The UN lists only the offices, under the same name, so
un-QDe.070 matches only ofac-7149.

On a fresh queue the current lists give 400 proposals:
- **288 at 0.95 or above.** Nearly all are people with a matching document,
  birth date or address, or groups whose primary names match.
- **42 between 0.85 and 0.95.** These are groups matched through an alias,
  the two ambiguous Revival of Islamic Heritage Society pairs, and people
  whose shorter name is contained in the other with the same birth date
  (Emilie König, Noor Wali Mehsud).
- **70 below 0.85.** These are inexact or very short names, contained names
  backed only by a birth year (Hamza bin Laden), and six exact names kept
  despite a birth conflict.

Before the second and third routes and the exact-name exception, the queue
had 383 proposals. The 17 added pairs were found by testing the
nomenklatura and Splink matching libraries against this queue.

`decide confirm --min-score 0.95` confirms the whole top band in one step.
Review the rest one by one.

Nothing merges until a proposal is confirmed. Confirming writes a `SAME_AS`
link to the `resolutions` dataset, signed with the analyst's name (`--by`,
default your login). Rejecting a confirmed pair removes the link again; the
queue keeps who decided and when. Running `propose-matches` again refreshes
scores but keeps decisions.

Once confirmed, every command treats the two records as one, shown with both
ids, for example `(ofac-7264 = un-QDi.080)`:
- **`search`** lists a merged record once, at its best-scoring name.
- **`show`** combines both records' facts and links. When the facts come from
  more than one list, each one is tagged with its sources. `[ofac_sdn, un_sc]`
  means both lists give it; `[un_sc]` means only the UN does.
- **`network`, `path` and `exposure`** traverse the merged node, which takes
  the most specific type the records agree on.

The 288 confirmed matches give 226 OFAC records facts that only the UN list
had:
- 223 addresses
- 138 identity documents
- 130 birthplaces
- 51 nationalities
- 1,126 aliases

A merged record's exposure also shows both designations, for example
"designated under OFAC SDGT, UN Al-Qaida". Because the two lists mostly
describe the same entities, merging adds few new connections *between*
different designated entities. The gain is in what is known about each one.

## Layout

```
ontology_engine/
  ontology.yaml   the ontology: types, properties, links, value types
  actions.yaml    action types and roles
  schema.py       loads the ontology; validates entities, edges and values
  india.py        Indian identifiers, states and UTs, NIA case numbers
  model.py        Node, Link, Dataset; deterministic ids
  store.py        statement store with provenance; users, audit log, object sets
  names.py        name normalization and fuzzy matching
  countries.py    country names to ISO codes
  graph.py        network, path and exposure queries
  resolve.py      cross-list match proposals and analyst decisions
  actions.py      running, auditing and reverting actions
  functions.py    risk score, exposure, PEP status, identifier checks, ...
  objectsets.py   saved queries
  lineage.py      ingest run history; which run, file and row each fact came from
  security.py     markings, per-user views, passwords, sessions, the security log
  rules.py        alert rules: watched object sets that raise alerts as their owner
  patterns.py     transaction typologies: structuring, fan-in/out, pass-through, round trips
  cli.py          command line
  ingest/
    builder.py    shared node building: places, documents, Indian identifiers
    ofac.py       OFAC SDN importer
    un.py         UN Security Council list importer
    opensanctions.py  OpenSanctions (FtM) importer: India's lists and others
    mapped.py     CSV files through YAML mappings, with checks and lineage
  web/
    server.py     JSON API and static files (standard library only)
    static/       the single-page app
examples/demo_bank/  fictional bank files and their mappings
tests/            pytest suite with fictional fixtures
data/             downloads, the database and the Aadhaar key (not source code)
```

## Known gaps and next steps

- **Single sign-on.** Accounts are local, with passwords. An agency's
  identity provider (SAML or OpenID Connect) and multi-factor sign-in would
  replace them; until then, a proxy that does both can sit in front.
- **Separation of duties.** An admin can grant any marking, including to
  themselves. It is logged, but a deployment may want a second person to
  approve grants.
- **Other file formats.** Mapped loads read CSV. Excel files and FIU-IND's
  FINnet XML reports need converting to CSV first, or a reader of their own.
- **More typologies.** The patterns are rule-based, with fixed thresholds.
  Not yet covered:
  - comparison with a customer's own history or declared business (turnover
    "out of line with the profile");
  - layering chains across more than one bank's data;
  - trade-based laundering;
  - velocity and time-of-day patterns.

  Thresholds per customer type, set by each bank, would cut false alarms.
- **Alert notifications.** Alerts wait in the Alerts page. They are not yet
  sent by email or SMS, and a rule's only effect is raising alerts; it does
  not run other actions.
- **Finer alert markings.** A rule's alerts carry all of its owner's
  markings. Tracing which data each alert actually rests on would let some
  of them reach analysts who hold fewer.
- **Districts.** States and UTs are built in; the Local Government Directory's
  districts and PIN codes would place addresses more finely.
- **Address matching.** Addresses are matched only after normalizing case
  and punctuation. OFAC lists the Trust Company Complex in Majuro in several
  spellings, so it appears as eight address nodes. Geocoding or a
  token-based address key would merge them. In a trial, a word-set key with
  80% overlap merged all eight, but only once house, unit and P.O. box
  numbers had to agree; without that rule it merged different units in one
  building.
- **Original-script names.** Arabic-script and Devanagari names match only
  names in the same script. Transliteration would let them match Latin
  spellings.
- **Relationships in narrative text.** The UN list's comments describe links
  such as "leader of X" in free text. They are kept as notes, not links.
- **Duplicates within one list.** Matching compares two datasets; it does not
  yet look for the same person listed twice in one list.
- **Scale.** SQLite and an in-memory graph handle the current 54,000 nodes,
  rebuilding the graph in about 2 seconds after each change. Real transaction
  volumes need a graph database and incremental updates.

## Licence

The code is released under the [MIT License](LICENSE).

The lists it downloads are not part of this repository, and each keeps its
own terms:
- **OFAC SDN:** a US government work, in the public domain.
- **UN Security Council Consolidated List:** the UN's terms of use.
- **OpenSanctions datasets** (India's lists): CC BY-NC 4.0. Free for
  non-commercial use with attribution; commercial use needs a licence from
  OpenSanctions.

The Demo Bank files and the test fixtures are fictional. Names, PANs,
accounts and phone numbers are invented, and the Aadhaar numbers are UIDAI's
published test numbers.

This is an independent project. It is not affiliated with or endorsed by
Palantir Technologies, OpenSanctions or any Indian government agency.
Palantir and Foundry are trademarks of Palantir Technologies Inc., named
here only to compare concepts.

It is a research prototype, not a certified AML/CFT screening system. Match
proposals and risk scores are leads for an analyst to check, not findings
about any person.
