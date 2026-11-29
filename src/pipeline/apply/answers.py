"""Decide how to answer an application question from its visible wording.

Every rule maps question text → a field in your saved details. Anything
not covered returns None, and the bot reports it as "needs your attention"
instead of guessing. Legal consent boxes are never answered automatically.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from pipeline.applicant import DECLINE


@dataclass
class Answer:
    value: str          # text to type, option to pick, or "__RESUME__" for uploads
    source: str         # which saved field it came from (for the report)
    # Other ways to say the same thing when a dropdown has no option for
    # `value` — e.g. Twitch's "Open to relocation?" lists cities, not Yes/No
    alternates: list[str] = field(default_factory=list)


RESUME = "__RESUME__"

# Order matters: first match wins (e.g. "LinkedIn" before generic "website").
_RULES: list[tuple[str, str]] = [
    (r"\bresume\b|\bcv\b|curriculum vitae", "resume"),
    (r"linkedin", "linkedin"),
    (r"github", "github"),
    (r"portfolio|personal (web)?site|\bwebsite\b|other url", "website"),
    (r"preferred (first )?name|\bfirst name\b|given name", "first_name"),
    (r"\blast name\b|surname|family name", "last_name"),
    (r"^(full )?name\b|^your name|legal name", "full_name"),
    (r"e-?mail", "email"),
    (r"phone|mobile|telephone", "phone"),
    # Specific immigration questions before the generic ones
    (r"h-?1b (status|petition)|held h-?1b|h-?1b .*approved", "h1b_before"),
    # Export-control "U.S. person" status (citizen / green card / refugee /
    # asylee / none): a legal answer — only filled for U.S. citizens
    (r"u\.?s\.? citizen or national|refugee|asylee|\bu\.?s\.? person\b", "us_person"),
    (r"permanent resident.*\b(other|another)\b|\b(other|another) country.*permanent resident", "other_pr"),
    (r"security clearance|\bclearance\b", "clearance"),
    (r"\b(located|based|reside|residing|living|live|currently) in the (us|u\.s\.?|united states)\b", "in_us"),
    # Sponsorship before authorization: "authorized ... without sponsorship" is a sponsorship question
    (r"sponsor", "sponsorship"),
    (r"(legally )?authori[sz]ed to work|eligib\w* to (work|begin employment)|right to work|"
     r"work authori[sz]ation|legally eligible|(legally )?(entitled|permitted|allowed) to work", "authorized_us"),
    (r"citizenship|citizen of|export (licens|control)", "citizenship"),
    (r"visa|immigration status|work status", "visa_status"),
    (r"non-?compet|restrictive covenant|agreement that would (prevent|restrict|limit)", "noncompete"),
    (r"(future|other) (opportunit|roles?|positions?|openings)|considered for (other|future)", "future_roles"),
    (r"\b(current(ly)?|presently)\b.*\b(employee|employed)\b", "current_employer"),
    (r"^(current|present) (company|employer)\b|^(company|employer) \(current\)|current (company|employer) name",
     "current_company"),
    (r"current (job )?title|current (role|position)\b|^job title\b|most recent (job )?title", "current_title"),
    (r"background check|background screening", "background_check"),
    (r"\b(hybrid|on-?site|in-?office|in person)\b.*\b(comfortable|willing|able|open|ok)\b|"
     r"\b(comfortable|willing|able|open)\b.*\b(hybrid|on-?site|in-?office|in person)\b", "onsite_ok"),
    (r"\b(previously|ever|formerly|in the past)\b.*\b(employed|worked)\b|employment history", "past_employers"),
    (r"^country\b|country of residence|country you live|\bcountry\b(?!.*citizen)", "country"),
    (r"veteran", "veteran"),
    (r"disabilit", "disability"),
    (r"pronoun", "pronouns"),
    (r"gender|\bsex\b", "gender"),
    (r"\brace\b|ethnicit|hispanic|latino", "race"),
    (r"hear about|how did you (first )?(find|learn|hear|discover)|referr?al source|^source\b|application source", "referral_source"),
    (r"start date|available to start|earliest|notice period|when can you start", "start_date"),
    (r"relocat", "relocate"),
    (r"salary|compensation|pay (range|expectation)|desired pay", "salary"),
    (r"\bgpa\b|grade point", "gpa"),
    (r"graduat", "graduation"),
    (r"discipline|major|field of study|area of study", "major"),
    (r"\bdegree\b", "degree"),
    (r"school|university|college|institution", "school"),
    (r"\b(state|province)\b.*\b(reside|live|located|based)\b|\b(reside|live)\b.*\b(state|province)\b|"
     r"^state\b|state of residence", "state"),
    (r"location|city|where are you (based|located)|current address|address|"
     r"where (do you|will you|would you) (intend|plan|expect|be)\w* to work|work(ing)? from", "city"),
]

# Never auto-tick these — they're legal statements you should read yourself
_CONSENT = re.compile(r"\b(i agree|i consent|consent to|i certify|certify that|i acknowledge|"
                      r"acknowledge that|terms|privacy (policy|notice)|attest|accurate and complete)\b", re.I)


# Metro areas a relocation question names, and the cities that count as
# "already there" (your city on My details)
_REGIONS = {
    "bay area": ["san francisco", "oakland", "san jose", "palo alto", "mountain view", "menlo park", "berkeley",
                 "redwood city", "sunnyvale", "santa clara", "fremont", "south san francisco", "san mateo",
                 "cupertino", "foster city", "burlingame", "emeryville", "bay area", "sf"],
    "san francisco": ["san francisco", "sf", "bay area"],
    "new york": ["new york", "nyc", "brooklyn", "manhattan", "queens", "bronx", "jersey city", "hoboken", "long island city"],
    "nyc": ["new york", "nyc", "brooklyn", "manhattan", "queens", "bronx", "jersey city", "hoboken"],
    "seattle": ["seattle", "bellevue", "redmond", "kirkland"],
    "los angeles": ["los angeles", "la", "santa monica", "pasadena", "culver city", "venice", "el segundo"],
    "boston": ["boston", "cambridge", "somerville"],
    "austin": ["austin"], "chicago": ["chicago"], "denver": ["denver", "boulder"], "miami": ["miami"],
    "washington": ["washington", "arlington", "alexandria", "bethesda", "dc"], "dc": ["washington", "arlington", "dc"],
    "london": ["london"], "toronto": ["toronto"],
}


def _already_there(text: str, details: dict[str, str]) -> bool:
    """The question names a metro area and your city is in it."""
    city = (details.get("city") or "").lower()
    if not city:
        return False
    mine = city.split(",")[0].strip()
    for region, cities in _REGIONS.items():
        if re.search(rf"\b{re.escape(region)}\b", text) and (mine in cities or any(c == mine for c in cities)):
            return True
    return False


def _relocate(text: str, value: str, details: dict[str, str]) -> Answer | None:
    """Relocation questions. Already in the area the question names → the
    "I'm already in …" option when there is one (else Yes: no move needed).
    Otherwise your My details answer, with your city as the alternate for
    forms that list locations instead of Yes/No."""
    if _already_there(text, details):
        return Answer("already", "city on My details: you're in that area", alternates=["currently based", "Yes"])
    if not value:
        return None
    city = details.get("city", "")
    alts = [city, city.split(",")[0].strip()] if value == "Yes" and city else []
    return Answer(value, "relocate", alternates=alts)


def is_consent(label: str) -> bool:
    return bool(_CONSENT.search(label))


def answer_for(label: str, details: dict[str, str], company: str = "",
               saved: dict | None = None) -> Answer | None:
    """Best answer for a question, or None if we shouldn't guess.

    Your saved answers win over the rules: this company's own answers
    first, then answers you chose to use for every company."""
    from pipeline.applicant import lookup_answer, normalize_question
    text = " ".join(label.lower().replace("*", " ").split())
    if not text or is_consent(text):
        return None
    if saved:
        found = lookup_answer(saved, normalize_question(label, company), company)
        if found is not None:
            return Answer(found, "your saved answer")
    for pattern, field in _RULES:
        if not re.search(pattern, text):
            continue
        if field == "resume":
            return Answer(RESUME, "resume.pdf")
        if field == "full_name":
            name = f"{details.get('first_name', '')} {details.get('last_name', '')}".strip()
            return Answer(name, "first_name + last_name") if name else None
        if field in ("authorized_us", "sponsorship") and _other_country(text):
            return None                      # asks about working somewhere else: not your US answer
        if field == "sponsorship":
            return _sponsorship(text, details)
        if field in ("current_employer", "past_employers"):
            return _employer(text, field, details, company)
        if field in ("us_person", "clearance", "in_us", "state", "current_company", "salary"):
            return _derived(field, details, text)
        if field == "relocate":
            return _relocate(text, details.get(field, ""), details)
        value = details.get(field, "")
        if not value:
            return None
        if field == "referral_source":
            # Forms list their own sources. Jobs here come from the company's
            # own job board, so "careers page / website" is the true fallback.
            return Answer(value, field, alternates=[
                "Company careers page", "Company website", "Careers page", "Job board", "Online", "Other"])
        return Answer(value, field)
    return None


_STATES = dict(pair.split(":") for pair in (
    "AL:Alabama,AK:Alaska,AZ:Arizona,AR:Arkansas,CA:California,CO:Colorado,CT:Connecticut,"
    "DE:Delaware,DC:District of Columbia,FL:Florida,GA:Georgia,HI:Hawaii,ID:Idaho,IL:Illinois,"
    "IN:Indiana,IA:Iowa,KS:Kansas,KY:Kentucky,LA:Louisiana,ME:Maine,MD:Maryland,"
    "MA:Massachusetts,MI:Michigan,MN:Minnesota,MS:Mississippi,MO:Missouri,MT:Montana,"
    "NE:Nebraska,NV:Nevada,NH:New Hampshire,NJ:New Jersey,NM:New Mexico,NY:New York,"
    "NC:North Carolina,ND:North Dakota,OH:Ohio,OK:Oklahoma,OR:Oregon,PA:Pennsylvania,"
    "RI:Rhode Island,SC:South Carolina,SD:South Dakota,TN:Tennessee,TX:Texas,UT:Utah,"
    "VT:Vermont,VA:Virginia,WA:Washington,WV:West Virginia,WI:Wisconsin,WY:Wyoming"
).split(","))
_US = {"united states", "united states of america", "usa", "us", "u.s.", "u.s.a."}


_ELSEWHERE = re.compile(r"\b(canada|canadian|u\.?k\.?|united kingdom|britain|british|ireland|germany|german|france|"
                        r"french|netherlands|dutch|spain|italy|sweden|switzerland|poland|portugal|"
                        r"australia|new zealand|singapore|japan|india|israel|brazil|mexico|"
                        r"\beu\b|european union|europe|emea|apac|latam)\b", re.I)
_US_WORDS = re.compile(r"\b(united states|u\.?s\.?a?\b|usa)\b", re.I)


def _other_country(text: str) -> bool:
    """A work-authorization question about a country that isn't the US."""
    return bool(_ELSEWHERE.search(text)) and not _US_WORDS.search(text)


def _derived(field: str, details: dict[str, str], text: str = "") -> Answer | None:
    """Answers that follow from what you already saved."""
    citizenship = details.get("citizenship", "").strip().lower()
    country = details.get("country", "").strip().lower()
    if field == "current_company":
        raw = details.get("current_employer", "").strip()
        if not raw:
            return None
        if raw.lower() in ("none", "n/a", "no", "unemployed"):
            return Answer("N/A", "current_employer (none)", alternates=["None", "Not currently employed", "Student"])
        return Answer(raw.split(",")[0].strip(), "current_employer")
    if field == "salary":
        raw = details.get("salary", "").strip()
        if not raw:
            return None
        if re.search(r"\bote\b|on target earnings|commission|bonus", text):
            return None                  # pay beyond base is yours to decide
        nums = [int(n.replace(",", "")) for n in re.findall(r"\d[\d,]{3,}", raw)]
        if len(nums) >= 2 and re.search(r"\b(begin|beginning|start|from|minimum|min|low(er|est)?|bottom)\b", text):
            return Answer(f"${nums[0]}" if "no commas" in text else f"${nums[0]:,}", "salary (low end)")
        if len(nums) >= 2 and re.search(r"\b(end|to|maximum|max|high(er|est)?|top|upper)\b", text):
            return Answer(f"${nums[-1]}" if "no commas" in text else f"${nums[-1]:,}", "salary (high end)")
        if nums and re.search(r"no commas|number(s)? only|numeric|digits", text):
            return Answer(f"${nums[0]}", "salary")
        return Answer(raw, "salary")
    if field == "in_us":
        if not country:
            return None
        return Answer("Yes" if country in _US else "No", "country")
    if field == "clearance":
        # Clearances are only granted to U.S. citizens
        if citizenship and not any(c.strip() in _US for c in citizenship.split(",")):
            return Answer("No", "citizenship (clearances need U.S. citizenship)")
        return None
    if field == "state":
        # From "City, ST" on My details: "New York, NY" → "New York" (or "NY")
        parts = [p.strip() for p in details.get("city", "").split(",")]
        if len(parts) < 2 or not parts[1]:
            return None
        abbr = parts[1].upper()
        name = _STATES.get(abbr)
        if name:
            return Answer(name, "city (state)", alternates=[abbr])
        return Answer(parts[1], "city (state)")
    if field == "us_person":
        if citizenship and any(c.strip() in _US for c in citizenship.split(",")):
            return Answer("U.S. citizen or national", "citizenship")
        return None            # green card / refugee / "none of the above": yours to pick
    return None


def _employer(text: str, field: str, details: dict[str, str], company: str) -> Answer | None:
    """"Are you a current <X> employee?" / "Have you previously worked for <X>?"
    Yes only if X (or this company) is in your saved employers."""
    if not re.match(r"(are|have|do|did|were|is)\b", text) and "employment history" not in text:
        return None                      # "Where are you currently employed?" wants a name
    raw = details.get(field, "").strip()
    if not raw:
        return None                      # unknown — ask rather than guess
    names = [n.strip().lower() for n in raw.split(",")
             if n.strip() and n.strip().lower() not in ("none", "n/a", "no")]
    mentioned = [n for n in names if re.search(rf"\b{re.escape(n)}\b", text)]
    is_this_company = company and any(n == company.lower() for n in names)
    return Answer("Yes" if mentioned or is_this_company else "No", field)


def _sponsorship(text: str, details: dict[str, str]) -> Answer | None:
    now, future = details.get("sponsorship_now", ""), details.get("sponsorship_future", "")
    asks_future = "future" in text
    asks_now = bool(re.search(r"\bnow\b|current|currently|today", text))
    if asks_future or not asks_now:
        # "now or in the future" (or unspecified) → Yes if either is Yes
        if not (now or future):
            return None
        value = "Yes" if "Yes" in (now, future) else "No"
        return Answer(value, "sponsorship_now/future")
    return Answer(now, "sponsorship_now") if now else None


# ── Matching an answer to a dropdown / radio option ────────────────────

_DECLINE_OPT = re.compile(r"decline|do not wish|don.t wish|prefer not|not to (answer|disclose|say)|"
                          r"choose not|rather not", re.I)


_NEGATED = re.compile(r"\b(not|never|haven.t|hasn.t|don.t|doesn.t|didn.t|am not|isn.t|wasn.t|weren.t)\b", re.I)


_NUM = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)?\s*$", re.I)


def _range_option(answer: str, opts: list[str]) -> str | None:
    """A number against options that are ranges: "0–2 years", "3-4", "5 to 10",
    "10+", "Less than 1", "More than 10"."""
    m = _NUM.match(answer)
    if not m:
        return None
    n = float(m.group(1))
    for o in opts:
        t = o.lower().replace("–", "-").replace("—", "-")
        pair = re.search(r"(\d+(?:\.\d+)?)\s*(?:-|to)\s*(\d+(?:\.\d+)?)", t)
        if pair and float(pair.group(1)) <= n <= float(pair.group(2)):
            return o
        plus = re.search(r"(\d+(?:\.\d+)?)\s*\+|(?:more|greater|over|above)\s+than\s+(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s+or\s+more", t)
        if plus and n >= float(next(g for g in plus.groups() if g)):
            return o
        less = re.search(r"(?:less|fewer|under)\s+than\s+(\d+(?:\.\d+)?)|under\s+(\d+(?:\.\d+)?)", t)
        if less and n < float(next(g for g in less.groups() if g)):
            return o
    return None


def pick_option(answer: str, options: list[str]) -> str | None:
    """Choose the option that means `answer`. None if nothing fits safely."""
    opts = [o for o in options if o and o.strip() and not re.fullmatch(r"(select|choose)\b.*|-+|—.*", o.strip(), re.I)]
    a = answer.strip().lower()
    if not a or not opts:
        return None
    if a == DECLINE.lower() or _DECLINE_OPT.search(a):
        return next((o for o in opts if _DECLINE_OPT.search(o)), None)
    for o in opts:                                   # exact
        if o.strip().lower() == a:
            return o
    if a in ("yes", "no"):                           # "Yes, I am authorized…"
        lead = next((o for o in opts if re.match(rf"\s*{a}\b", o, re.I)), None)
        if lead:
            return lead
        # Options written as statements: "I have not previously been employed
        # at Affirm" / "I have previously…". Only when the negative one is
        # unambiguous: exactly one negated option, or one plain one.
        neg = [o for o in opts if _NEGATED.search(o)]
        pos = [o for o in opts if not _NEGATED.search(o) and not _DECLINE_OPT.search(o)]
        if a == "no" and len(neg) == 1:
            return neg[0]
        if a == "yes" and len(pos) == 1 and neg:
            return pos[0]
        return None
    rng = _range_option(a, opts)                       # "3.5" → "3–4 years"
    if rng:
        return rng
    # The answer inside an option: the shortest such option is the closest
    # ("United States" → "United States +1", not "United States Minor
    # Outlying Islands +1", wherever they sit in the list)
    holders = [o for o in opts if a in o.strip().lower()]
    if holders:
        return min(holders, key=len)
    # An option inside the answer: the longest one says the most
    inside = [o for o in opts if len(o.strip()) > 2 and o.strip().lower() in a]
    if inside:
        return max(inside, key=len)
    return None
