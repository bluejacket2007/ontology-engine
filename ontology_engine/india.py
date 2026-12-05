"""India reference data and identifier value types.

Indian identifiers carry structure that ties records together:

    PAN     ABCPE1234F       4th letter: holder type (P person, C company, ...)
    GSTIN   27ABCPE1234F1Z5  state code + the holder's PAN + check character
    CIN     U74999MH2015PTC123456  listed?, industry, state, year, company class
    IFSC    HDFC0001234      bank code + branch code
    UPI ID  name@okhdfcbank  handle of the payment app and bank
    Aadhaar 12 digits, Verhoeff check digit. Never stored: see aadhaar_token().

Each `parse_*` function returns the canonical value and what it encodes, or
raises ValueError with a reason an analyst can act on.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path


# --- States and union territories ------------------------------------------

@dataclass(frozen=True)
class State:
    code: str  # ISO 3166-2:IN code without the "IN-" prefix
    name: str
    kind: str  # "state" or "union territory"
    gst: tuple[str, ...]  # GST state codes, the first two digits of a GSTIN
    cin: tuple[str, ...]  # codes the Registrar of Companies uses inside a CIN
    aliases: tuple[str, ...] = ()

    @property
    def iso(self) -> str:
        return f"IN-{self.code}"

    @property
    def node_id(self) -> str:
        return f"region-in-{self.code.lower()}"


S, UT = "state", "union territory"
STATES = (
    State("AN", "Andaman and Nicobar Islands", UT, ("35",), ("AN",), ("Andaman and Nicobar", "Andaman")),
    State("AP", "Andhra Pradesh", S, ("37", "28"), ("AP",)),
    State("AR", "Arunachal Pradesh", S, ("12",), ("AR",)),
    State("AS", "Assam", S, ("18",), ("AS",)),
    State("BR", "Bihar", S, ("10",), ("BR",)),
    State("CH", "Chandigarh", UT, ("04",), ("CH",)),
    State("CG", "Chhattisgarh", S, ("22",), ("CT", "CG"), ("Chattisgarh",)),
    State("DH", "Dadra and Nagar Haveli and Daman and Diu", UT, ("26", "25"), ("DN", "DD"),
          ("Dadra and Nagar Haveli", "Daman and Diu")),
    State("DL", "Delhi", UT, ("07",), ("DL",), ("New Delhi", "NCT of Delhi", "National Capital Territory of Delhi")),
    State("GA", "Goa", S, ("30",), ("GA",)),
    State("GJ", "Gujarat", S, ("24",), ("GJ",)),
    State("HR", "Haryana", S, ("06",), ("HR",)),
    State("HP", "Himachal Pradesh", S, ("02",), ("HP",)),
    State("JK", "Jammu and Kashmir", UT, ("01",), ("JK",), ("J and K", "Jammu")),
    State("JH", "Jharkhand", S, ("20",), ("JH",)),
    State("KA", "Karnataka", S, ("29",), ("KA",)),
    State("KL", "Kerala", S, ("32",), ("KL",)),
    State("LA", "Ladakh", UT, ("38",), ("LA",)),
    State("LD", "Lakshadweep", UT, ("31",), ("LD",)),
    State("MP", "Madhya Pradesh", S, ("23",), ("MP",)),
    State("MH", "Maharashtra", S, ("27",), ("MH",)),
    State("MN", "Manipur", S, ("14",), ("MN",)),
    State("ML", "Meghalaya", S, ("17",), ("ML",)),
    State("MZ", "Mizoram", S, ("15",), ("MZ",)),
    State("NL", "Nagaland", S, ("13",), ("NL",)),
    State("OD", "Odisha", S, ("21",), ("OR", "OD"), ("Orissa",)),
    State("PY", "Puducherry", UT, ("34",), ("PY",), ("Pondicherry",)),
    State("PB", "Punjab", S, ("03",), ("PB",)),
    State("RJ", "Rajasthan", S, ("08",), ("RJ",)),
    State("SK", "Sikkim", S, ("11",), ("SK",)),
    State("TN", "Tamil Nadu", S, ("33",), ("TN",)),
    State("TS", "Telangana", S, ("36",), ("TG", "TS")),
    State("TR", "Tripura", S, ("16",), ("TR",)),
    State("UP", "Uttar Pradesh", S, ("09",), ("UP",)),
    State("UK", "Uttarakhand", S, ("05",), ("UR", "UT", "UK"), ("Uttaranchal",)),
    State("WB", "West Bengal", S, ("19",), ("WB",)),
)
BY_GST = {gst: state for state in STATES for gst in state.gst}
BY_CIN = {code: state for state in STATES for code in state.cin}
BY_CODE = {state.code: state for state in STATES}


def _plain(text: str) -> str:
    text = text.lower().replace("&", " and ")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


_STATE_NAMES = sorted(
    ((_plain(name), state) for state in STATES for name in (state.name, *state.aliases)),
    key=lambda pair: -len(pair[0]),
)
_STATE_RE = re.compile(r"\b(" + "|".join(re.escape(name) for name, _ in _STATE_NAMES) + r")\b")
_STATE_BY_NAME = dict(_STATE_NAMES)
# A state name followed closely by one of these is not the Indian state:
# "Lahore, Punjab, Pakistan".
_FOREIGN_AFTER = re.compile(r"^\W{0,3}(pakistan|pok|bangladesh|nepal)\b")


def find_state(text: str) -> State | None:
    """The first Indian state or union territory named in free text, such as an address."""
    plain = _plain(text)
    for match in _STATE_RE.finditer(plain):
        if _FOREIGN_AFTER.match(plain[match.end():]):
            continue
        return _STATE_BY_NAME[match.group(1)]
    return None


# --- PAN -------------------------------------------------------------------

PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
PAN_HOLDERS = {
    "P": "individual",
    "C": "company",
    "H": "hindu undivided family",
    "F": "firm",
    "A": "association of persons",
    "B": "body of individuals",
    "T": "trust",
    "L": "local authority",
    "J": "artificial juridical person",
    "G": "government",
}
# The ontology type a PAN's holder type implies.
PAN_ENTITY_TYPES = {
    "P": "Person", "C": "Company", "H": "Organization", "F": "Organization",
    "A": "Organization", "B": "Organization", "T": "Organization",
    "L": "GovernmentBody", "J": "Organization", "G": "GovernmentBody",
}


@dataclass(frozen=True)
class Pan:
    value: str
    holder_code: str

    @property
    def holder_type(self) -> str:
        return PAN_HOLDERS.get(self.holder_code, "unknown")

    @property
    def entity_type(self) -> str | None:
        return PAN_ENTITY_TYPES.get(self.holder_code)

    @property
    def name_initial(self) -> str:
        """5th character: the surname's initial for individuals, else the name's."""
        return self.value[4]


def parse_pan(value: str) -> Pan:
    text = re.sub(r"\s", "", str(value)).upper()
    if not PAN_RE.match(text):
        raise ValueError(f"{value!r} is not a PAN (five letters, four digits, one letter)")
    return Pan(text, text[3])


# --- GSTIN -----------------------------------------------------------------

GSTIN_RE = re.compile(r"^(\d{2})([A-Z]{5}\d{4}[A-Z])([1-9A-Z])([A-Z0-9])([0-9A-Z])$")
BASE36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def gstin_check_char(first14: str) -> str:
    """GSTIN check character: a Luhn mod 36 over the first 14 characters."""
    total = 0
    for i, ch in enumerate(first14):
        product = BASE36.index(ch) * (2 if i % 2 else 1)
        total += product // 36 + product % 36
    return BASE36[(36 - total % 36) % 36]


@dataclass(frozen=True)
class Gstin:
    value: str
    state_code: str
    pan: Pan
    entity_number: str

    @property
    def state(self) -> State | None:
        return BY_GST.get(self.state_code)


def parse_gstin(value: str) -> Gstin:
    text = re.sub(r"\s", "", str(value)).upper()
    match = GSTIN_RE.match(text)
    if not match:
        raise ValueError(f"{value!r} is not a GSTIN (15 characters: state code, PAN, entity, check)")
    if gstin_check_char(text[:14]) != text[14]:
        raise ValueError(f"{value!r} fails the GSTIN check character (expected {gstin_check_char(text[:14])})")
    return Gstin(text, match.group(1), parse_pan(match.group(2)), match.group(3))


# --- CIN -------------------------------------------------------------------

CIN_RE = re.compile(r"^([LU])(\d{5})([A-Z]{2})(\d{4})([A-Z]{3})(\d{6})$")
COMPANY_CLASSES = {
    "PLC": "public limited company",
    "PTC": "private limited company",
    "OPC": "one person company",
    "GOI": "central government company",
    "SGC": "state government company",
    "NPL": "not-for-profit company (section 8)",
    "FLC": "financial lease company",
    "FTC": "subsidiary of a foreign company",
    "GAP": "general association, public",
    "GAT": "general association, private",
    "ULL": "public unlimited company",
    "ULT": "private unlimited company",
}


@dataclass(frozen=True)
class Cin:
    value: str
    listed: bool
    industry_code: str  # NIC code
    state_code: str
    year: str
    company_class: str

    @property
    def state(self) -> State | None:
        return BY_CIN.get(self.state_code)

    @property
    def class_name(self) -> str:
        return COMPANY_CLASSES.get(self.company_class, self.company_class)

    @property
    def nonprofit(self) -> bool:
        return self.company_class == "NPL"


def parse_cin(value: str) -> Cin:
    text = re.sub(r"\s", "", str(value)).upper()
    match = CIN_RE.match(text)
    if not match:
        raise ValueError(f"{value!r} is not a CIN (21 characters, e.g. U74999MH2015PTC123456)")
    listed, nic, state, year, klass, _ = match.groups()
    return Cin(text, listed == "L", nic, state, year, klass)


# --- IFSC and banks --------------------------------------------------------

IFSC_RE = re.compile(r"^([A-Z]{4})0([A-Z0-9]{6})$")
BANKS = {
    "SBIN": "State Bank of India", "HDFC": "HDFC Bank", "ICIC": "ICICI Bank", "UTIB": "Axis Bank",
    "PUNB": "Punjab National Bank", "BARB": "Bank of Baroda", "CNRB": "Canara Bank",
    "UBIN": "Union Bank of India", "KKBK": "Kotak Mahindra Bank", "YESB": "Yes Bank",
    "IDIB": "Indian Bank", "BKID": "Bank of India", "IOBA": "Indian Overseas Bank",
    "MAHB": "Bank of Maharashtra", "CBIN": "Central Bank of India", "UCBA": "UCO Bank",
    "PSIB": "Punjab & Sind Bank", "INDB": "IndusInd Bank", "IDFB": "IDFC First Bank",
    "FDRL": "Federal Bank", "KARB": "Karnataka Bank", "RATN": "RBL Bank", "JAKA": "Jammu & Kashmir Bank",
    "SIBL": "South Indian Bank", "KVBL": "Karur Vysya Bank", "TMBL": "Tamilnad Mercantile Bank",
    "AUBL": "AU Small Finance Bank", "AIRP": "Airtel Payments Bank", "PYTM": "Paytm Payments Bank",
    "IPOS": "India Post Payments Bank", "FINO": "Fino Payments Bank", "DBSS": "DBS Bank India",
    "CITI": "Citibank", "HSBC": "HSBC", "SCBL": "Standard Chartered Bank",
}


@dataclass(frozen=True)
class Ifsc:
    value: str
    bank_code: str
    branch_code: str

    @property
    def bank_name(self) -> str:
        return BANKS.get(self.bank_code, f"Bank {self.bank_code}")


def parse_ifsc(value: str) -> Ifsc:
    text = re.sub(r"\s", "", str(value)).upper()
    match = IFSC_RE.match(text)
    if not match:
        raise ValueError(f"{value!r} is not an IFSC (four letters, a zero, six characters)")
    return Ifsc(text, match.group(1), match.group(2))


# --- UPI -------------------------------------------------------------------

UPI_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,255}@([a-z][a-z0-9]{1,63})$")
UPI_HANDLES = {
    "ybl": "PhonePe (Yes Bank)", "ibl": "PhonePe (ICICI Bank)", "axl": "PhonePe (Axis Bank)",
    "okaxis": "Google Pay (Axis Bank)", "okhdfcbank": "Google Pay (HDFC Bank)",
    "okicici": "Google Pay (ICICI Bank)", "oksbi": "Google Pay (State Bank of India)",
    "paytm": "Paytm", "ptyes": "Paytm (Yes Bank)", "ptaxis": "Paytm (Axis Bank)",
    "pthdfc": "Paytm (HDFC Bank)", "ptsbi": "Paytm (State Bank of India)",
    "apl": "Amazon Pay", "upi": "BHIM", "sbi": "State Bank of India", "icici": "ICICI Bank",
    "hdfcbank": "HDFC Bank", "axisbank": "Axis Bank", "kotak": "Kotak Mahindra Bank",
}


@dataclass(frozen=True)
class Upi:
    value: str
    handle: str

    @property
    def provider(self) -> str:
        return UPI_HANDLES.get(self.handle, f"@{self.handle}")


def parse_upi(value: str) -> Upi:
    text = str(value).strip().lower()
    match = UPI_RE.match(text)
    if not match:
        raise ValueError(f"{value!r} is not a UPI ID (name@handle)")
    return Upi(text, match.group(1))


# --- Aadhaar ---------------------------------------------------------------

_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9), (1, 2, 3, 4, 0, 6, 7, 8, 9, 5), (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7), (4, 0, 1, 2, 3, 9, 5, 6, 7, 8), (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2), (7, 6, 5, 9, 8, 2, 1, 0, 4, 3), (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9), (1, 5, 7, 6, 2, 8, 3, 0, 9, 4), (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7), (9, 4, 5, 3, 1, 2, 7, 6, 8, 0), (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5), (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)
_INV = (0, 4, 3, 2, 1, 5, 6, 7, 8, 9)


def verhoeff_digit(digits: str) -> str:
    """The Verhoeff check digit to append to `digits`."""
    check = 0
    for i, digit in enumerate(reversed(digits)):
        check = _D[check][_P[(i + 1) % 8][int(digit)]]
    return str(_INV[check])


def verhoeff_valid(digits: str) -> bool:
    check = 0
    for i, digit in enumerate(reversed(digits)):
        check = _D[check][_P[i % 8][int(digit)]]
    return check == 0


AADHAAR_RE = re.compile(r"^[2-9]\d{11}$")
PII_KEY_ENV = "ONTOLOGY_PII_KEY"
PII_KEY_FILE_ENV = "ONTOLOGY_PII_KEY_FILE"
DEFAULT_PII_KEY_FILE = Path("data/pii.key")


@dataclass(frozen=True)
class Aadhaar:
    token: str  # keyed hash: the same number always gives the same token
    last4: str

    @property
    def masked(self) -> str:
        return f"XXXX XXXX {self.last4}"


def pii_key() -> bytes:
    """Secret key for hashing Aadhaar numbers, from the environment or a local key file."""
    if key := os.environ.get(PII_KEY_ENV):
        return key.encode()
    path = Path(os.environ.get(PII_KEY_FILE_ENV, DEFAULT_PII_KEY_FILE))
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_hex(32), encoding="ascii")
    return path.read_text(encoding="ascii").strip().encode()


def parse_aadhaar(value: str) -> Aadhaar:
    """Validate an Aadhaar number and reduce it to a keyed token and its last four digits.

    The Aadhaar Act restricts storing full numbers, so they never reach the
    store. Two records with the same number get the same token, and so the
    same node, without the number being recoverable from the database.
    """
    digits = re.sub(r"[\s-]", "", str(value))
    if not AADHAAR_RE.match(digits):
        raise ValueError("not an Aadhaar number (12 digits, not starting with 0 or 1)")
    if not verhoeff_valid(digits):
        raise ValueError("fails the Aadhaar check digit")
    token = hmac.new(pii_key(), digits.encode(), hashlib.sha256).hexdigest()[:24]
    return Aadhaar(token, digits[-4:])


# --- Phones ----------------------------------------------------------------

def indian_mobile(value: str) -> str | None:
    """E.164 digits (91XXXXXXXXXX) for an Indian mobile number, or None."""
    digits = re.sub(r"\D", "", str(value))
    if len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
        return digits
    if len(digits) == 11 and digits.startswith("0") and digits[1] in "6789":
        return "91" + digits[1:]
    if len(digits) == 10 and digits[0] in "6789":
        return "91" + digits
    return None


# --- NIA case numbers ------------------------------------------------------

NIA_CASE_RE = re.compile(r"\bRC[-\s]?(\d{1,3})/(\d{4})/NIA/([A-Z]{2,5})\b", re.I)
NIA_BRANCHES = {
    "DLI": "New Delhi", "KOC": "Kochi", "GUW": "Guwahati", "JMU": "Jammu", "RNC": "Ranchi",
    "MUM": "Mumbai", "HYD": "Hyderabad", "JPR": "Jaipur", "RPR": "Raipur", "LKW": "Lucknow",
    "BBSR": "Bhubaneswar", "BLR": "Bengaluru", "IMP": "Imphal", "CHE": "Chennai", "KOL": "Kolkata",
    "CHD": "Chandigarh",
}


@dataclass(frozen=True)
class NiaCase:
    number: str  # canonical, e.g. RC-02/2016/NIA/KOC
    year: str
    branch_code: str

    @property
    def branch(self) -> str:
        return NIA_BRANCHES.get(self.branch_code, self.branch_code)


def find_nia_cases(text: str) -> list[NiaCase]:
    return [
        NiaCase(f"RC-{int(n):02d}/{year}/NIA/{branch.upper()}", year, branch.upper())
        for n, year, branch in NIA_CASE_RE.findall(text)
    ]


# --- Detection -------------------------------------------------------------

@dataclass(frozen=True)
class Detected:
    kind: str  # pan, gstin, cin, ifsc, upi, aadhaar, phone, email
    parsed: object = field(compare=False)


SHAPES = (  # (length without spaces, parser) to explain why a value of that shape failed
    (15, parse_gstin), (21, parse_cin), (10, parse_pan), (11, parse_ifsc), (12, parse_aadhaar),
)


def explain(value: str) -> str:
    """Why a value is not an Indian identifier, as specifically as its shape allows."""
    compact = re.sub(r"[\s-]", "", str(value))
    for length, parser in SHAPES:
        if len(compact) == length:
            try:
                parser(value)
            except ValueError as exc:
                return str(exc)
    return f"{value!r} is not a PAN, GSTIN, CIN, UPI ID, Aadhaar, Indian mobile or email"


def detect(value: str) -> Detected | None:
    """Guess which Indian identifier a value is, trying the most specific formats first."""
    text = str(value).strip()
    for kind, parser in (("gstin", parse_gstin), ("cin", parse_cin), ("pan", parse_pan),
                         ("ifsc", parse_ifsc), ("upi", parse_upi), ("aadhaar", parse_aadhaar)):
        try:
            return Detected(kind, parser(text))
        except ValueError:
            continue
    if phone := indian_mobile(text):
        return Detected("phone", phone)
    if re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", text):
        return Detected("email", text.lower())
    return None
