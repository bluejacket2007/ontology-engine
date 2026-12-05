"""Country names to ISO 3166-1 alpha-2 codes, including the spellings OFAC uses."""

from __future__ import annotations

import re
import unicodedata

COUNTRIES = {
    "af": "Afghanistan", "al": "Albania", "dz": "Algeria", "as": "American Samoa",
    "ad": "Andorra", "ao": "Angola", "ai": "Anguilla", "ag": "Antigua and Barbuda",
    "ar": "Argentina", "am": "Armenia", "aw": "Aruba", "au": "Australia", "at": "Austria",
    "az": "Azerbaijan", "bs": "Bahamas", "bh": "Bahrain", "bd": "Bangladesh",
    "bb": "Barbados", "by": "Belarus", "be": "Belgium", "bz": "Belize", "bj": "Benin",
    "bm": "Bermuda", "bt": "Bhutan", "bo": "Bolivia", "ba": "Bosnia and Herzegovina",
    "bw": "Botswana", "br": "Brazil", "vg": "British Virgin Islands", "bn": "Brunei",
    "bg": "Bulgaria", "bf": "Burkina Faso", "bi": "Burundi", "cv": "Cabo Verde",
    "kh": "Cambodia", "cm": "Cameroon", "ca": "Canada", "ky": "Cayman Islands",
    "cf": "Central African Republic", "td": "Chad", "cl": "Chile", "cn": "China",
    "co": "Colombia", "km": "Comoros", "cg": "Republic of the Congo",
    "cd": "Democratic Republic of the Congo", "ck": "Cook Islands", "cr": "Costa Rica",
    "ci": "Cote d'Ivoire", "hr": "Croatia", "cu": "Cuba", "cw": "Curacao", "cy": "Cyprus",
    "cz": "Czechia", "dk": "Denmark", "dj": "Djibouti", "dm": "Dominica",
    "do": "Dominican Republic", "ec": "Ecuador", "eg": "Egypt", "sv": "El Salvador",
    "gq": "Equatorial Guinea", "er": "Eritrea", "ee": "Estonia", "sz": "Eswatini",
    "et": "Ethiopia", "fj": "Fiji", "fi": "Finland", "fr": "France", "gf": "French Guiana",
    "pf": "French Polynesia", "ga": "Gabon", "gm": "Gambia", "ge": "Georgia",
    "de": "Germany", "gh": "Ghana", "gi": "Gibraltar", "gr": "Greece", "gl": "Greenland",
    "gd": "Grenada", "gp": "Guadeloupe", "gu": "Guam", "gt": "Guatemala", "gg": "Guernsey",
    "gn": "Guinea", "gw": "Guinea-Bissau", "gy": "Guyana", "ht": "Haiti", "va": "Holy See",
    "hn": "Honduras", "hk": "Hong Kong", "hu": "Hungary", "is": "Iceland", "in": "India",
    "id": "Indonesia", "ir": "Iran", "iq": "Iraq", "ie": "Ireland", "im": "Isle of Man",
    "il": "Israel", "it": "Italy", "jm": "Jamaica", "jp": "Japan", "je": "Jersey",
    "jo": "Jordan", "kz": "Kazakhstan", "ke": "Kenya", "ki": "Kiribati",
    "kp": "North Korea", "kr": "South Korea", "xk": "Kosovo", "kw": "Kuwait",
    "kg": "Kyrgyzstan", "la": "Laos", "lv": "Latvia", "lb": "Lebanon", "ls": "Lesotho",
    "lr": "Liberia", "ly": "Libya", "li": "Liechtenstein", "lt": "Lithuania",
    "lu": "Luxembourg", "mo": "Macau", "mg": "Madagascar", "mw": "Malawi", "my": "Malaysia",
    "mv": "Maldives", "ml": "Mali", "mt": "Malta", "mh": "Marshall Islands",
    "mq": "Martinique", "mr": "Mauritania", "mu": "Mauritius", "yt": "Mayotte",
    "mx": "Mexico", "fm": "Micronesia", "md": "Moldova", "mc": "Monaco", "mn": "Mongolia",
    "me": "Montenegro", "ms": "Montserrat", "ma": "Morocco", "mz": "Mozambique",
    "mm": "Myanmar", "na": "Namibia", "nr": "Nauru", "np": "Nepal", "nl": "Netherlands",
    "nc": "New Caledonia", "nz": "New Zealand", "ni": "Nicaragua", "ne": "Niger",
    "ng": "Nigeria", "mk": "North Macedonia", "no": "Norway", "om": "Oman",
    "pk": "Pakistan", "pw": "Palau", "ps": "Palestine", "pa": "Panama",
    "pg": "Papua New Guinea", "py": "Paraguay", "pe": "Peru", "ph": "Philippines",
    "pl": "Poland", "pt": "Portugal", "pr": "Puerto Rico", "qa": "Qatar", "re": "Reunion",
    "ro": "Romania", "ru": "Russia", "rw": "Rwanda", "kn": "Saint Kitts and Nevis",
    "lc": "Saint Lucia", "vc": "Saint Vincent and the Grenadines", "ws": "Samoa",
    "sm": "San Marino", "st": "Sao Tome and Principe", "sa": "Saudi Arabia",
    "sn": "Senegal", "rs": "Serbia", "sc": "Seychelles", "sl": "Sierra Leone",
    "sg": "Singapore", "sx": "Sint Maarten", "sk": "Slovakia", "si": "Slovenia",
    "sb": "Solomon Islands", "so": "Somalia", "za": "South Africa", "ss": "South Sudan",
    "es": "Spain", "lk": "Sri Lanka", "sd": "Sudan", "sr": "Suriname", "se": "Sweden",
    "ch": "Switzerland", "sy": "Syria", "tw": "Taiwan", "tj": "Tajikistan",
    "tz": "Tanzania", "th": "Thailand", "tl": "Timor-Leste", "tg": "Togo", "to": "Tonga",
    "tt": "Trinidad and Tobago", "tn": "Tunisia", "tr": "Turkey", "tm": "Turkmenistan",
    "tc": "Turks and Caicos Islands", "tv": "Tuvalu", "ug": "Uganda", "ua": "Ukraine",
    "ae": "United Arab Emirates", "gb": "United Kingdom", "us": "United States",
    "uy": "Uruguay", "uz": "Uzbekistan", "vu": "Vanuatu", "ve": "Venezuela",
    "vn": "Vietnam", "vi": "US Virgin Islands", "eh": "Western Sahara", "ye": "Yemen",
    "zm": "Zambia", "zw": "Zimbabwe",
}

ALIASES = {
    "bahamas, the": "bs", "burma": "mm", "cape verde": "cv",
    "congo, republic of the": "cg", "congo": "cg",
    "congo, democratic republic of the": "cd", "drc": "cd",
    "cote d ivoire": "ci", "ivory coast": "ci", "czech republic": "cz", "swaziland": "sz",
    "the gambia": "gm", "gambia, the": "gm", "vatican": "va",
    "korea, north": "kp", "democratic people's republic of korea": "kp",
    "korea, south": "kr", "republic of korea": "kr", "lao": "la", "macao": "mo",
    "man, isle of": "im", "macedonia": "mk", "north macedonia, the republic of": "mk",
    "palestinian": "ps", "palestinian territories": "ps", "palestinian territory": "ps",
    "occupied palestinian territory": "ps", "russian federation": "ru",
    "syrian arab republic": "sy", "turkiye": "tr", "uae": "ae", "uk": "gb",
    "great britain": "gb", "usa": "us", "united states of america": "us", "viet nam": "vn",
    "virgin islands, british": "vg", "virgin islands, u.s.": "vi",
    "iran, islamic republic of": "ir", "east timor": "tl", "brunei darussalam": "bn",
    # UN spellings. Parenthesized qualifiers such as "Iran (Islamic Republic
    # of)" are stripped by lookup().
    "united republic of tanzania": "tz", "lao people's democratic republic": "la",
    "republic of moldova": "md", "state of palestine": "ps",
    "united kingdom of great britain and northern ireland": "gb",
    "republic of north macedonia": "mk", "the former yugoslav republic of macedonia": "mk",
    "kyrgyz republic": "kg", "slovak republic": "sk",
    "china, hong kong special administrative region": "hk",
    "china, macao special administrative region": "mo",
}

# Named regions OFAC lists in place of a country, with the country they are in
# where that is not disputed.
REGIONS = {
    "west bank": "ps", "gaza": "ps", "gaza strip": "ps", "north gaza": "ps",
    "northern gaza": "ps", "crimea": "ua", "northern mali": "ml", "kashmir": None,
    "jammu and kashmir": None, "kafia kingi": None,
    "commonwealth of independent states": None,
}


def _key(name: str) -> str:
    text = unicodedata.normalize("NFKD", name)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", text.replace("’", "'")).strip().lower()


_LOOKUP = {_key(name): code for code, name in COUNTRIES.items()} | ALIASES


def lookup(name: str) -> str | None:
    """ISO code for a country name, or None."""
    key = _key(name)
    for candidate in (key, re.sub(r"\s*\(.*?\)", "", key).strip()):
        code = _LOOKUP.get(candidate) or _LOOKUP.get(candidate.removeprefix("the "))
        if code:
            return code
    return None


def region_country(name: str) -> tuple[bool, str | None]:
    """Whether `name` is a known region, and the country it is in."""
    key = _key(name)
    return key in REGIONS, REGIONS.get(key)
