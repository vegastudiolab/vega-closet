#!/usr/bin/env python3
# STATED INTERESTS (taste.direction.interests) — niche things a user told us they hunt for, which a
# brand wall and title-mined searches never find. Shared by the conductor (what to search, what to
# keep) and the feed builder (what to tag, lift and let past the brand wall).
# Charles 2026-12-14, his words: rare band tees (rock, rap, metal, technology, gaming) with quality
# control; archive tops defined LOOSELY — Givenchy / Raf / Rick pieces count without a season in the
# title; anything 5+ years old is pre-archive; vintage D&G and the powerhouses of the 2000s.
# Titles lead. Grailed's free search carries no descriptions, so nothing here reads them.
import re
from datetime import date

def norm(s): return (s or "").strip().lower()
YEAR_NOW = date.today().year
PRE_ARCHIVE_YEARS = 5      # 5+ years old = pre-archive
ARCHIVE_YEARS = 10         # 10+ years old = archive

# ---------------- band / tech / gaming tees ----------------
TEE_QUERIES = {
    "rock":       ["vintage band tee", "90s tour tee", "vintage rock tee"],
    "metal":      ["vintage metal tee", "vintage metal band tour"],
    "rap":        ["vintage rap tee", "90s rap tee"],
    "technology": ["vintage computer tee", "vintage apple computer tee", "vintage microsoft tee", "90s software promo tee"],
    "gaming":     ["vintage video game tee", "vintage nintendo tee", "vintage playstation tee", "vintage sega tee"],
}
_TEE_ERA  = re.compile(r"\b(?:19[6-9]\d|200\d)\b|(?<![\w$])'?[6-9]0'?s\b|\b00'?s\b|\by2k\b|(?<![\w$])'(?:[6-9]\d|0\d)\b|windows ?(?:3\.1|95|98|2000|xp)|\bn64\b|nintendo 64|\bps[12]\b|playstation ?[12]\b|dreamcast|super nintendo|\bsnes\b|genesis", re.I)
_TEE_TAG  = re.compile(r"\bgiant\b|brockum|winterland|screen stars|tultex|all sport|murina|blue grape|wild oats|single[- ]stitch|tennessee river|liquid blue|nice man|hanes beefy|fruit of the loom|\bfotl\b|signal sport|stedman|oneita|spring ?ford|changes tag|tee jays|sportswear tag", re.I)
_TEE_FAKE = re.compile(r"re-?print|re-?issue|\brepro\b|reproduction|\bmodern\b|\bretro\b|bootleg style|vintage[- ]style|\b(?:punk|rock|metal|band|rap|grunge) style\b|\bstyle tee\b|inspired|\bcustom\b|\bremake\b|new print|\b20(?:1\d|2\d)\b|\bnew with tags\b|\bnwt\b|deadstock reprint", re.I)
_TEE_JUNK = re.compile(r"gildan|shein|temu|hollister|abercrombie|american eagle|aeropostale|\bh&m\b|\bzara\b|hot topic|spencer'?s|walmart|\btarget\b|amazon|old navy|forever 21|pacsun|urban outfitters|fashion nova", re.I)
_TEE_OFF  = re.compile(r"\bnba\b|\bnfl\b|\bmlb\b|\bnhl\b|nascar|looney|disney|simpsons|harley|wrestling|\bwwf\b|\bwwe\b|\bmovie\b|\bfilm\b|cartoon|anime|snoopy|garfield|football|baseball|basketball|hockey|racing|\bbeer\b|marlboro|\bcamel\b|bike week|motorcycle|biker|\bcar\b|oldtimer|alfa romeo|\bford\b|chevy|corvette|truck|fishing|hunting|\bgolf\b|church|jesus|\barmy\b|\busmc\b|marathon|\bcollege\b|university", re.I)
# a tee is judged as a tee: a fashion or sportswear label with "rap" or "band" stuffed in its title is not one
_TEE_LABEL = re.compile(r"nike|adidas|\bpolo\b|ralph lauren|champion|carhartt|stussy|supreme|rocawear|sean john|fubu|ecko|tommy|reebok|puma|levi|dickies|north face|patagonia|harley", re.I)
_TEE_GARMENT = re.compile(r"\btee\b|t-?shirt|\bshirt\b|long ?sleeve|\bls\b|sweatshirt|crewneck|hoodie|raglan|jersey", re.I)
_TEE_KIND = (("gaming-tee", re.compile(r"nintendo|playstation|\bps[12]\b|\bsega\b|xbox|game ?boy|gamecube|dreamcast|atari|video ?game|arcade|pokemon|zelda|mario\b|sonic the|final fantasy|mortal kombat|street fighter|tekken|\bdoom\b|quake|halo\b|e3\b|blizzard|warcraft|namco|capcom|konami", re.I)),
             ("tech-tee",   re.compile(r"\bapple\b|macintosh|\bmac ?os\b|microsoft|windows ?(?:95|98|xp|nt)|\bibm\b|intel\b|netscape|\baol\b|sun microsystems|\bcisco\b|oracle|\bcompaq\b|\bdell\b|silicon|software|computer|\bcomdex\b|\bdot[- ]?com\b|internet|\byahoo\b|google|linux|\bnasa\b|hewlett|\bhp\b|adobe|\bsgi\b|motorola|nokia", re.I)),
             ("rap-tee",    re.compile(r"rap tees?\b|rap tee\b|tupac|2pac|biggie|notorious|wu[- ]?tang|\bnas\b|\bsnoop\b|dr\.? dre|outkast|eminem|jay[- ]?z|\bdmx\b|bone thugs|cypress hill|public enemy|ice cube|\bnwa\b|master p|no limit|cash money|death row|bad boy|fugees|lauryn|missy|aaliyah|\bugk\b|three 6|lil wayne|50 cent|a tribe|de la soul|beastie", re.I)))

def tee_tag(title, brand="", price=None, category="tops"):
    """Quality control on a vintage tee, title first. Returns band-tee / rap-tee / tech-tee /
    gaming-tee when it passes, else None. Pass = a tee, with era proof (a year up to 2009, a decade,
    or a period maker's tag / single stitch), no reprint language, no blank or mall brand, $40+."""
    t = (title or "") + " " + (brand or "")
    if norm(category) not in ("tops", ""): return None
    if not (_TEE_GARMENT.search(t) or re.search(r"band tees|rap tees", brand or "", re.I)): return None
    if not (_TEE_ERA.search(t) or _TEE_TAG.search(t)): return None
    if _TEE_FAKE.search(t) or _TEE_JUNK.search(t): return None
    if _TEE_LABEL.search(brand or "") or is_house(brand, ARCHIVE_HOUSES): return None
    if price is not None and float(price or 0) < 40: return None
    off = bool(_TEE_OFF.search(t))
    for tag, rx in _TEE_KIND:
        if rx.search(t) and not (off and tag == "rap-tee"): return tag      # "90s NBA rap tee" is a sports tee
    if off: return None
    if re.search(r"\bband\b|concert|\brock\b|\bmetal\b|punk|grunge|hardcore|\balbum\b|world tour|\btour (?:tee|shirt|t-?shirt)|band tees", t, re.I): return "band-tee"
    return None

# ---------------- archive (loose) ----------------
# the houses archive talk is about, beyond a user's own loved list; includes the 2000s powerhouses
ARCHIVE_HOUSES = ["number (n)ine", "undercover", "yohji yamamoto", "comme des garcons", "comme des garçons", "helmut lang",
    "issey miyake", "hysteric glamour", "if six was nine", "le grande bleu", "dior homme", "dior", "dolce & gabbana", "d&g",
    "gucci", "prada", "versace", "gianni versace", "versace jeans couture", "versus", "roberto cavalli", "just cavalli", "dsquared2",
    "giorgio armani", "emporio armani", "jean paul gaultier", "john galliano", "galliano", "costume national", "miu miu",
    "burberry prorsum", "yves saint laurent", "saint laurent", "givenchy", "raf simons", "rick owens", "maison margiela",
    "martin margiela", "balenciaga", "junya watanabe", "vivienne westwood", "alexander mcqueen", "julius", "ann demeulemeester",
    "dries van noten", "carol christian poell", "louis vuitton", "fendi", "moschino", "iceberg", "diesel", "kapital", "jil sander",
    "neil barrett", "cp company", "c.p. company", "stone island", "walter van beirendonck", "w&lt", "takahiromiyashita", "20471120", "beauty beast"]
POWERHOUSES_2000S = ["D&G", "Dolce & Gabbana", "Gucci Tom Ford", "Dior Homme", "Prada", "Versace", "Roberto Cavalli", "Just Cavalli",
                     "Dsquared2", "Armani", "John Galliano", "Jean Paul Gaultier", "Moschino", "Fendi", "Diesel", "Iceberg"]
_GENERIC_BRAND = re.compile(r"^(?:vintage|other|japanese brand|streetwear|archival clothing|avant garde|band tees|rap tees|designer|unbranded|the unbranded brand|custom|handmade)(?: ×.*)?$", re.I)
# closed labels, designer tenures and named collections: these date a piece with no year in the title.
# This is how an unlabeled Givenchy / Raf / Rick piece still reads as archive.
_ERA_NAMES = re.compile(
    r"(?<![a-z])d\s?&\s?g(?![a-z])|dior homme|tom ford|tisci|riccardo|hedi|slimane|prada sport|red tab|linea rossa vintage|rive gauche|prorsum|"
    r"ghesqui[eè]re|gianni|jeans couture|\bversus\b|raf by raf|martin margiela|artisanal|\bline 10\b|"
    r"rottweiler|birds of paradise|\bbambi\b|madonna print|\bshark print|"                                   # givenchy by tisci
    r"riot riot|virginia creeper|\bconsumed\b|\bcloser\b|history of my world|\bkollaps\b|radioactivity|peter saville|"
    r"new order|sterling ruby|mapplethorpe|poltergeist|isolated heroes|black palms|"                         # raf simons
    r"dustulator|exploder|\blimo\b|\bcrust\b|\bgleam\b|\bplinth\b|\bnaska\b|\bvicious\b|\bfaun\b|\bsphinx\b|cyclops|walrus|mastodon|"
    r"sisyphus|\bbabel\b|\blarry\b|tecuatl|performa|phlegethon|gethsemane|fogachine|\bstrobe\b|\bedfu\b|\bluxor\b|porterville|"
    r"\bmoody\b|\bglitter\b|\bisland\b ss|scorpio rising|"                                                    # rick owens
    r"number \(n\)ine|\bn\(n\)\b", re.I)
_ERA_WORDS = re.compile(r"\barchiv(?:e|al)\b|\brunway\b|\bmainline\b|\bsample\b|\bvintage\b|(?<![\w$])'?[89]0'?s\b|\b00'?s\b|\b2000'?s\b|\by2k\b|\b1990'?s\b", re.I)
_SEASON = re.compile(r"\b(?:ss|fw|aw|a/w|s/s|f/w|spring|fall|autumn|winter|summer|resort|pre-?fall)\s?[- ']?((?:19|20)\d{2}|\d{2})\b", re.I)
_YEAR = re.compile(r"\b(19[89]\d|20[0-2]\d)\b")

# no-name sellers stuffing house names into a title: "xtl erd vetements style wax coated stack jeans"
_KNOCK = re.compile(r"^\W*(?:xtl|otl|ztl|zx|xz|zt|xt)\b|\b(?:style|inspired|type)\b", re.I)
_NONAME = re.compile(r"^(?:vintage|other|japanese brand|jean|streetwear|designer|unbranded|the unbranded brand|custom|handmade|avant garde|archival clothing)(?: ×.*)?$", re.I)
def knockoff_listing(title, brand):
    return bool(_NONAME.match(norm(brand)) and _KNOCK.search(title or ""))

def piece_year(title):
    """Newest collection year named in the title, or None."""
    ys = []
    for m in _SEASON.finditer(title or ""):
        v = m.group(1); y = int(v) if len(v) == 4 else (2000 + int(v) if int(v) <= YEAR_NOW % 100 else 1900 + int(v))
        ys.append(y)
    ys += [int(y) for y in _YEAR.findall(title or "")]
    ys = [y for y in ys if 1980 <= y <= YEAR_NOW]
    return max(ys) if ys else None

def is_house(brand, houses):
    nb = norm(brand)
    if not nb or _GENERIC_BRAND.match(nb): return False
    return any(h == nb or (len(h) > 3 and h in nb) for h in houses)

def archive_tag(title, brand, houses, era=None, styles=None):
    """Loose archive read on a piece from a named house. Returns:
       'archive'       dated 10+ years back, a closed label / designer era / named collection, a decade,
                       or the photo model reads it as 90s / y2k / archival
       'pre-archive'   dated 5 to 10 years back
       'archive-check' right house, nothing dating it yet (the photo read decides later)
       None            not a house on the list, or dated inside the last 5 years."""
    if not is_house(brand, houses): return None
    t = (title or "") + " " + (brand or "")
    y = piece_year(title)
    if y is not None:
        age = YEAR_NOW - y
        if age >= ARCHIVE_YEARS: return "archive"
        if age >= PRE_ARCHIVE_YEARS: return "pre-archive"
        return None
    if _ERA_NAMES.search(t) or _ERA_WORDS.search(title or ""): return "archive"
    e = norm(era if isinstance(era, str) else (era[0] if isinstance(era, list) and era else ""))
    e = e.strip('[]"\' ')
    if e in ("y2k", "90s", "80s", "older", "archival-designer", "vintage"): return "archive"
    if e == "contemporary": return None
    if any(norm(s) == "vintage" for s in (styles or [])): return "archive"
    return "archive-check"

def archive_queries(loved, day=None, n=14):
    """House + era searches, rotated by day so every house gets its turn. 2000s powerhouses first."""
    pool = []
    for h in POWERHOUSES_2000S: pool += [f"{h} vintage", f"{h} 2000s"]
    for h in ["Givenchy", "Raf Simons", "Rick Owens", "Number (N)ine", "Undercover", "Helmut Lang", "Yohji Yamamoto",
              "Comme des Garcons", "Issey Miyake", "Hysteric Glamour", "Maison Margiela", "Balenciaga", "Yves Saint Laurent",
              "Vivienne Westwood", "Junya Watanabe", "Alexander McQueen", "Dries Van Noten", "Stone Island", "Jil Sander"]:
        pool += [f"{h} archive", f"{h} vintage"]
    fixed = ["D&G vintage", "Dolce & Gabbana vintage"]           # his named favourite: every scan
    pool = [q for q in pool if q not in fixed]; n -= len(fixed)
    k = (day if day is not None else date.today().toordinal()) * n % len(pool)
    return fixed + [pool[(k + i) % len(pool)] for i in range(n)]

def tee_queries(genres):
    out = []
    for g in genres or []: out += TEE_QUERIES.get(norm(g), [])
    return list(dict.fromkeys(out))

def houses_for(taste_payload):
    loved = [norm(b) for b in ((taste_payload.get("brands") or {}).get("loved") or []) if b]
    extra = [norm(b) for b in (((taste_payload.get("direction") or {}).get("interests") or {}).get("archive") or {}).get("houses_extra") or []]
    loved = [b for b in loved if not _TEE_LABEL.search(b)]          # sportswear he loves is not an archive house
    return sorted(set(loved) | set(ARCHIVE_HOUSES) | set(extra))

INTEREST_TAGS = ("band-tee", "rap-tee", "tech-tee", "gaming-tee", "archive", "pre-archive")
def tag_for(row, interests, houses):
    """The interest tag for a catalog row, or None. interests = taste.direction.interests."""
    if not interests: return None
    cat = norm(row.get("category")); title = row.get("title") or ""; brand = row.get("brand") or ""
    if interests.get("band_tees") and cat == "tops":
        t = tee_tag(title, brand, row.get("price"), cat)
        if t:
            want = {norm(g) for g in interests["band_tees"]}
            ok = {"band-tee": want & {"rock", "metal"}, "rap-tee": want & {"rap"}, "tech-tee": want & {"technology"}, "gaming-tee": want & {"gaming"}}
            if ok.get(t): return t
    if "archive" in interests and cat in ("tops", "bottoms", "outerwear"):
        a = archive_tag(title, brand, houses, era=(row.get("attrs") or {}).get("era"))
        if a in ("archive", "pre-archive"): return a
    return None
