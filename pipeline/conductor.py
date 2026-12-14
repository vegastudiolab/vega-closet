#!/usr/bin/env python3
# Vega Closet cloud conductor. Runs in GitHub Actions (daily cron + on-demand dispatch).
# Reads the loved brands from Supabase, scrapes the three sources over plain HTTPS
# (Apify + Firecrawl REST, no MCP), applies Charles's size / no-blazer / no-accessory
# rules, and INSERTS only genuinely-new pieces into catalog. build_feed_cloud.py then
# rebuilds every user's feed. Secrets come from env (GitHub Actions secrets).
#
#   env: SUPABASE_URL, SUPABASE_SECRET_KEY, APIFY_TOKEN, FIRECRAWL_KEY
#        SOURCES (default "grailed,therealreal,ssense"), MAX_PER_BRAND (40),
#        BRANDS_PER_RUN (24)  -> rotates through the loved list to keep runs cheap
import os, sys, json, time, re, random, urllib.request, urllib.error, urllib.parse
from datetime import date
import taste_model, interests
from collections import Counter

# ---------- config (env, with local .env fallback) ----------
def _loadenv():
    if os.environ.get("SUPABASE_URL"): return
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, ".env"), os.path.join(here, "..", "..", "cloud", ".env")):
        if os.path.exists(p):
            for line in open(p):
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1); os.environ.setdefault(k, v)
            return
_loadenv()
SB_URL   = os.environ["SUPABASE_URL"].rstrip("/")
SB_SECRET= os.environ["SUPABASE_SECRET_KEY"]
APIFY    = os.environ.get("APIFY_TOKEN", "")
FIRE     = os.environ.get("FIRECRAWL_KEY", "")
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
BRIGHTDATA     = os.environ.get("BRIGHTDATA_TOKEN", "")   # optional TRR fallback (Bright Data Web Unlocker) if Firecrawl-stealth gets blocked
SOURCES  = [s.strip() for s in os.environ.get("SOURCES", "grailed,therealreal,ssense").split(",") if s.strip()]
MAX_PER_BRAND = int(os.environ.get("MAX_PER_BRAND", "40"))
BRANDS_PER_RUN= int(os.environ.get("BRANDS_PER_RUN", "24"))
MIN_NEW  = int(os.environ.get("MIN_NEW", "0"))   # keep pulling fresh grailed brands until at least this many new (0 = off)
QUERY    = os.environ.get("QUERY", "").strip()  # optional keyword/style/color search term (passes to Algolia)
CATEGORY = os.environ.get("CATEGORY", "").strip().lower()  # optional single category: outerwear|tops|bottoms|footwear|accessories
import time as _time
_T0 = _time.time()
FIRECRAWL_CALLS = [0]   # scraper-cost counters for the Nucleus run record
APIFY_CALLS = [0]
import threading as _thr
_CNT_LOCK = _thr.Lock()
def _count(c):
    with _CNT_LOCK: c[0] += 1
# every Firecrawl call funnels through this gate, so sources/genders/brands can run concurrently
# without tripping the plan's concurrency limit (8 was already the proven TRR fan-out)
FIRECRAWL_SEM = _thr.BoundedSemaphore(int(os.environ.get("FIRECRAWL_CONCURRENCY", "8")))
NO_VISION = os.environ.get("NO_VISION", "").strip().lower() in ("1", "true", "yes")  # raw scan: skip taste rating, tag items "unrated"
TODAY = date.today().isoformat()

def http(method, url, body=None, headers=None, timeout=120):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"}
    if headers: h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
            return r.status, (json.loads(raw) if raw[:1] in ("[", "{") else raw)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try: return e.code, json.loads(raw)
        except Exception: return e.code, raw
    except Exception as e:
        return 0, str(e)

def sb(method, path, body=None, extra=None):
    h = {"apikey": SB_SECRET, "Authorization": "Bearer " + SB_SECRET}
    if extra: h.update(extra)
    return http(method, SB_URL + path, body, h)

def norm(s): return (s or "").strip().lower()

# ---------- filters (mirror ingest.py + the scraper size rules) ----------
# dresses/skirts join for womenswear; they simply never appear on men's items.
CATS = ("outerwear", "bottoms", "tops", "footwear", "dresses", "skirts")
GENDER = os.environ.get("GENDER", "").strip().lower()   # scan scope: men | women | '' (both, daily)
# accessories are OPT-IN: only an explicit accessories scan pulls them (97% are "one size" —
# letting them into every scan would flood the feed). Everything routes through ALLOWED_CATS.
ALLOWED_CATS = ("accessories",) if os.environ.get("CATEGORY", "").strip().lower() == "accessories" else CATS
def infer_cat(title, default="tops"):
    t = norm(title)
    if re.search(r"\bskirt\b", t): return "skirts"      # before the dress check: a "midi skirt" is a skirt
    # bare midi/maxi/bodycon are NOT dress evidence ("Maxi Jeans" exists) — require dress/gown
    if re.search(r"\bdress\b|\bgown\b", t) and not re.search(r"dress shirt|dress pant|dress shoe", t): return "dresses"
    # \bcoats?\b not bare "coat": "Coated Jeans" must not become outerwear
    if re.search(r"jacket|bomber|\bcoats?\b|overcoat|peacoat|raincoat|parka|puffer|trench|vest|cardigan|anorak|blazer|overshirt|shearling|hoodie.*zip", t): return "outerwear"
    # "short sleeve" is tops evidence in its own right (many tee titles carry no tee/shirt word);
    # must run before the bottoms tokens or "Denim Short-Sleeve" reads as denim=bottoms
    if re.search(r"short[- ]?sleeve", t) and not re.search(r"\bshorts\b", t): return "tops"
    # word-level bottoms tokens: bare "short"/"cargo"/"denim" mis-filed Short Sleeve tees, cargo
    # jackets and denim shirts as bottoms — require the plural/garment form or a safe neighborhood
    if re.search(r"pant|jean|trouser|chino|slack|culotte|\bjorts?\b|\bcargos\b|\bshorts\b|\bbottoms\b|\bbell.?bottoms?\b|\bflares\b|jogger|sweatpant|\bdenims?\b(?!\s*(?:jacket|shirt|overshirt|vest|coat|chore))|legging", t): return "bottoms"
    if re.search(r"tee|t-shirt|shirt|hoodie|sweater|knit|polo|tank|longsleeve|long sleeve|turtleneck|sweatshirt|jumper|blouse|top\b|cami", t): return "tops"
    if re.search(r"boot|sneaker|shoe|loafer|sandal|mule|derby|trainer|heel|pump|flat\b", t): return "footwear"
    if re.search(r"hat|cap|bag|wallet|belt|sunglass|jewel|scarf|glove|sock|phone case|keychain", t): return None
    return default   # no garment word at all — callers that need real evidence pass default=None

# gender detection — TAG each item (we used to DROP women's; now we keep + label so women can shop).
_WOMENS_RX = re.compile(r"\bwomen'?s?\b|\bladies\b|\bfemme\b|\bwmns\b", re.I)  # no bare girl/boy tokens:
_MENS_RX   = re.compile(r"\bmen'?s?\b|\bhomme\b|\bmens\b", re.I)               # graphic-tee motifs ("Naked Girls Logo") and brands (Girls Don't Cry, Boy London) are not departments
def infer_gender(title, cat=None, hint=None):
    # TITLE FIRST: an explicit "Women's ..." beats the department hint — sellers mislist across
    # departments constantly (the old hint-first order made the title check dead code and let
    # women's pieces into men's feeds tagged men).
    t = title or ""
    if _WOMENS_RX.search(t): return "women"
    if _MENS_RX.search(t): return "men"
    if cat in ("dresses", "skirts"): return "women"     # menswear doesn't stock these
    if hint in ("men", "women", "unisex"): return hint  # source department / URL taxonomy
    return "men"

_BLZ  = re.compile(r"blazer|sport ?coat|suit jacket|\bsuit\b|tuxedo|dinner jacket|two[- ]?button|double[- ]?breasted|single[- ]?breasted|peak lapel|notch lapel|pinstripe", re.I)
_KEEP = re.compile(r"padded|deconstruct|distress|rivet|asymmetric|cargo|tech|nylon|leather|denim|fleece|hood|work|bomber|track|puffer|anorak|coach|moto|biker|quilt", re.I)
def is_blazer(title):
    return bool(_BLZ.search(title or "") and not _KEEP.search(title or ""))

# Sizes are DATA (taste.payload.sizes per user), not code. The conductor scrapes the UNION of all
# users' sizes — the shared catalog must fit anyone; the feed builder then hard-filters per user.
# UNION_SIZES is populated in main() from every taste row; these defaults keep dev/tests working.
# gender-keyed so the shared catalog fits both; per-user hard filter still runs in build_feed_cloud.
# 'men' defaults = Charles; 'women' defaults are broad operator defaults until women users set theirs.
UNION_SIZES = {
    "men": {
        "tops":  {"l","xl","xxl","52","54","56"},
        "outerwear": set(),                                   # empty -> falls back to tops
        "waist": {"36","37","38"},
        "shoes": {"14","14.5","15","47","48"},
        "dresses": set(), "skirts": set(),
        "exceptions": [{"brand":"balenciaga","category":"footwear","add":{"13","13.5","46"}}],
    },
    "women": {
        "tops":  {"xs","s","m","l","36","38","40","42","0","2","4","6","8"},
        "outerwear": set(),
        "waist": {"24","25","26","27","28","29","30","0","2","4","6","8","xs","s","m"},
        "shoes": {"5","6","7","8","9","10","11","35","36","37","38","39","40","41"},
        "dresses": {"xs","s","m","l","0","2","4","6","8","10","36","38","40","42"},
        "skirts":  {"xs","s","m","l","24","25","26","27","28","0","2","4","6","8"},
        "exceptions": [],
    },
}

def _size_re(tokens):
    return re.compile(r"\b(" + "|".join(re.escape(t) for t in sorted(tokens, key=len, reverse=True)) + r")\b") if tokens else None

def in_size(cat, s, brand="", gender="men"):
    U = UNION_SIZES.get(gender or "men", UNION_SIZES["men"])
    s = norm(s)
    if cat == "accessories":
        if not s or "one size" in s or s in ("os", "o/s"): return True
        rx = _size_re(U["waist"] | {"90", "95"})
        return bool(rx and rx.search(s))
    if not s: return False
    if cat == "footwear":
        toks = set(U["shoes"])
        for ex in U.get("exceptions", []):
            if ex.get("category") == "footwear" and norm(ex.get("brand","")) in norm(brand):
                toks |= set(ex.get("add") or [])
        rx = _size_re(toks)
        return bool(rx and rx.search(s))
    if cat == "dresses": rx = _size_re(U["dresses"] or U["tops"]); return bool(rx and rx.search(s))
    if cat == "skirts":  rx = _size_re(U["skirts"] or U["waist"]); return bool(rx and rx.search(s))
    if cat == "bottoms":
        rx = _size_re(U["waist"] | {t for t in U["tops"] if not t.replace('.','').isdigit() or float(t) > 44})
        return bool(rx and rx.search(s))
    if cat == "outerwear":                                            # jackets size separately from shirts
        rx = _size_re(U.get("outerwear") or U["tops"]); return bool(rx and rx.search(s))
    rx = _size_re(U["tops"])
    return bool(rx and rx.search(s))

def load_union_sizes(taste_rows):
    """Union users' payload.sizes PER GENDER — a women's 4 must never widen the men's pool.
    Genders with no sized users keep the operator defaults."""
    global UNION_SIZES
    fresh = {}
    for t in taste_rows:
        p = t.get("payload") or {}
        sz = p.get("sizes") or {}
        if not sz: continue
        g = norm(p.get("gender")) or "men"
        if g not in ("men", "women"): g = "men"
        u = fresh.setdefault(g, {"tops": set(), "outerwear": set(), "waist": set(), "shoes": set(),
                                 "dresses": set(), "skirts": set(), "exceptions": []})
        for k in ("tops", "waist", "shoes", "dresses", "skirts"):
            u[k] |= {norm(x) for x in (sz.get(k) or [])}
        u["outerwear"] |= {norm(x) for x in (sz.get("outerwear") or sz.get("tops") or [])}   # no jacket list -> their tops sizes apply
        for ex in (sz.get("exceptions") or []):
            u["exceptions"].append({"brand": ex.get("brand",""), "category": ex.get("category",""),
                                    "add": {norm(x) for x in (ex.get("add") or [])}})
    for g, u in fresh.items():
        UNION_SIZES[g] = u
        print(f"size union [{g}]: tops {sorted(u['tops'])} waist {sorted(u['waist'])} shoes {sorted(u['shoes'])}")

# ---------- seasonal rotation (rank-time only — stored scores stay pure vision) ----------
# Charles travels LA + builds wardrobe year-round: LIGHT jackets stay welcome in summer,
# only heavy winterwear steps back. Explicit category scans bypass all of this.
SEASONS = {12:"winter",1:"winter",2:"winter",3:"spring",4:"spring",5:"spring",
           6:"summer",7:"summer",8:"summer",9:"fall",10:"fall",11:"fall"}
SEASON_WEIGHTS = {
    "summer": {"tops":0.40,"bottoms":0.25,"outerwear":0.20,"footwear":0.15},
    "spring": {"tops":0.35,"bottoms":0.25,"outerwear":0.25,"footwear":0.15},
    "fall":   {"outerwear":0.35,"tops":0.30,"bottoms":0.20,"footwear":0.15},
    "winter": {"outerwear":0.40,"tops":0.25,"bottoms":0.20,"footwear":0.15},
}
_HEAVY = re.compile(r"shearling|puffer|parka|\bdown\b|\bfur\b|overcoat|heavy ?wool|fleece|quilted", re.I)
_LIGHT = re.compile(r"\blight|windbreaker|coach|track|nylon|denim jacket|shirt jacket|overshirt|\bvest\b|mesh|linen|short ?sleeve|\btank\b|\btee\b", re.I)
def season_adj(it):
    if SEASONS[date.today().month] not in ("summer","spring"): return 0.0
    t = (it.get("title") or "") + " " + " ".join(it.get("reasons") or [])
    if _HEAVY.search(t): return -0.08
    if _LIGHT.search(t): return 0.04
    return 0.0
def season_allocate(rows, n):
    # cap to n with per-category slots so one category can't swallow the whole scan
    season = SEASONS[date.today().month]
    w = SEASON_WEIGHTS[season]
    rank = lambda r: -((r.get("_s1", r.get("base_score") or 0)) + season_adj(r))   # stage-1 taste score when fitted
    by = {}
    for r in rows: by.setdefault(r.get("category"), []).append(r)
    for lst in by.values(): lst.sort(key=rank)
    picked_ids, picked = set(), []
    for c, lst in by.items():
        for r in lst[:max(1, round(n * w.get(c, 0.10)))]:
            picked.append(r); picked_ids.add(id(r))
    picked.sort(key=rank)
    picked = picked[:n]; picked_ids = {id(r) for r in picked}
    if len(picked) < n:                                            # thin categories -> backfill with global best
        rest = sorted((r for r in rows if id(r) not in picked_ids), key=rank)
        picked += rest[:n - len(picked)]
    print(f"seasonal allocation ({season}): " + ", ".join(
        f"{c}:{sum(1 for r in picked if r.get('category')==c)}" for c in sorted(by)))
    return picked

_TAGS = ["leather","wide-leg","wide leg","bootcut","flared","cargo","denim","oversized","boxy",
         "longline","draped","shearling","fur","nylon","tech","padded","quilted","distressed",
         "graphic","knit","hoodie","bomber","trench","parka","moto","biker","satin","mesh","patchwork","rivet"]
def tags_from(title):
    t = norm(title); out = [w for w in _TAGS if w in t]
    for c in ("black","white","cream","grey","gray","olive","brown","beige","navy"):
        if c in t: out.append(c)
    return out[:6]

def base_score(brand, tags, loved):
    s = 0.5
    if norm(brand) in loved: s += 0.2
    s += min(0.03 * len(tags), 0.15)
    return round(min(s, 0.9), 3)

def brand_matches(text, loved_raw):
    """word-boundary match so 'erl' != 'Berluti'. returns the canonical loved brand or None."""
    t = norm(text)
    for b in loved_raw:
        nb = norm(b)
        if len(nb) <= 4:
            if re.search(r"\b" + re.escape(nb) + r"\b", t): return b
        elif nb in t: return b
    return None

# ---------- source scrapers ----------
def apify_run(actor, inp, memory=1024, wait=280):
    _count(APIFY_CALLS)
    st, run = http("POST", f"https://api.apify.com/v2/acts/{actor}/runs?token={APIFY}&memory={memory}", inp)
    if st in (402, 429):
        print(f"  APIFY CAP/LIMIT ({st}) — stopping this source, keeping what we have"); return None
    if st not in (200, 201) or not isinstance(run, dict):
        print(f"  apify start failed {st}: {str(run)[:160]}"); return []
    rid = run["data"]["id"]; dsid = run["data"]["defaultDatasetId"]
    t0 = time.time()
    while time.time() - t0 < wait:
        st, r = http("GET", f"https://api.apify.com/v2/actor-runs/{rid}?token={APIFY}")
        stt = r["data"]["status"] if st == 200 and isinstance(r, dict) else "?"
        if stt in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"): break
        time.sleep(6)
    st, items = http("GET", f"https://api.apify.com/v2/datasets/{dsid}/items?token={APIFY}&clean=true&format=json")
    return items if isinstance(items, list) else []

# Grailed via ITS OWN Algolia search API — direct, server-side filtered by designer+size+condition, no proxy, effectively free.
GRAILED_APP  = "MNRWEFSS2Q"
GRAILED_KEY  = os.environ.get("GRAILED_KEY", "c89dbaddf15fe70e1941a109bf7c2a3d")   # public search key; self-heals on 403
def grailed_size_facet(gender="men"):
    # built from the live size union for this gender; in_size refines per item, builder per USER.
    U = UNION_SIZES.get(gender or "men", UNION_SIZES["men"])
    toks = set(U["tops"]) | set(U["waist"]) | set(U["shoes"]) | set(U.get("dresses") or set()) | set(U.get("skirts") or set())
    for ex in U.get("exceptions", []):
        toks |= set(ex.get("add") or [])
    return ["size:" + t for t in sorted(toks)]

def grailed_size_facet_acc(gender="men"):
    U = UNION_SIZES.get(gender or "men", UNION_SIZES["men"])
    return ["size:one size"] + ["size:" + t for t in sorted(U["waist"])]                 # accessories: 97% one-size; belts by waist

def _grailed_refresh_key():
    global GRAILED_KEY
    if not FIRE: return
    st, r = http("POST", "https://api.firecrawl.dev/v2/scrape",
                 {"url":"https://www.grailed.com/shop","formats":["rawHtml"],"proxy":"stealth"},
                 {"Authorization":"Bearer "+FIRE}, timeout=180)
    raw = ((r.get("data") or {}).get("rawHtml") or "") if isinstance(r, dict) else ""
    m = re.search(r'public_search_key["\s:]{1,6}([0-9a-f]{32})', raw)
    if m: GRAILED_KEY = m.group(1); print("  grailed search key refreshed")

def grailed_algolia(facet, page=0, hpp=100, retried=False, query=""):
    q = urllib.parse.quote(query or QUERY)
    body = {"params": "query=%s&hitsPerPage=%d&page=%d&facetFilters=%s" % (q, hpp, page, urllib.parse.quote(json.dumps(facet)))}
    st, r = http("POST", "https://%s-dsn.algolia.net/1/indexes/Listing_by_date_added_production/query" % GRAILED_APP.lower(),
                 body, {"x-algolia-application-id": GRAILED_APP, "x-algolia-api-key": GRAILED_KEY})
    if st in (401, 403) and not retried:                          # key rotated -> re-harvest via Firecrawl + retry once
        _grailed_refresh_key(); return grailed_algolia(facet, page, hpp, retried=True)
    return r if isinstance(r, dict) else {}

def _grailed_facet_search(q, retried=False):
    body = {"params": "facetQuery=%s&maxFacetHits=5" % urllib.parse.quote(q)}
    st, r = http("POST", "https://%s-dsn.algolia.net/1/indexes/Listing_by_date_added_production/facets/designers.name/query" % GRAILED_APP.lower(),
                 body, {"x-algolia-application-id": GRAILED_APP, "x-algolia-api-key": GRAILED_KEY})
    if st in (401, 403) and not retried:
        _grailed_refresh_key(); return _grailed_facet_search(q, retried=True)
    return [fh.get("value") for fh in (r.get("facetHits") or [])] if isinstance(r, dict) else []

def grailed_canon_brands(raw_list):
    # canonicalize user-typed brand names against grailed's own designer index. Handles the
    # missing-comma case ("thug club adidas") by greedy longest-span matching per word group.
    out, missed = [], []
    for seg in raw_list:
        vals = _grailed_facet_search(seg)
        exact = next((v for v in vals if norm(v) == norm(seg)), None)
        if exact: out.append(exact); continue
        # partial name -> top designer that starts with it ("bottega" -> "Bottega Veneta")
        pfx = next((v for v in vals if norm(v).startswith(norm(seg))), None)
        if pfx: print(f"  grailed: '{seg}' -> '{pfx}'"); out.append(pfx); continue
        toks = seg.split(); i = 0; matched_any = False
        while i < len(toks):
            hit = None
            for j in range(len(toks), i, -1):                     # longest span first
                span = " ".join(toks[i:j])
                vals = _grailed_facet_search(span)
                hit = next((v for v in vals if norm(v) == norm(span)), None)
                if hit: i = j; break
            if hit: out.append(hit); matched_any = True
            else: i += 1
        if not matched_any: missed.append(seg)
    if missed: print(f"  grailed: no designer match for {missed} — dropped from this scan")
    return out

def scrape_grailed(brands, loved, gender="men"):
    if len(brands) > 30:
        # keyword scans search the whole wall: Algolia returns nothing past ~30 OR'd designers in
        # one facet group (measured 2026-09-25), so chunk and merge
        out, seen_ids = [], set()
        for i in range(0, len(brands), 30):
            for h in scrape_grailed(brands[i:i+30], loved, gender):
                if h["id"] not in seen_ids: seen_ids.add(h["id"]); out.append(h)
        print(f"  grailed {gender}: {len(out)} listings across {len(brands)} brands in {(len(brands) + 29) // 30} chunks")
        return out
    dept = "womenswear" if gender == "women" else "menswear"
    sizes = grailed_size_facet_acc(gender) if CATEGORY == "accessories" else grailed_size_facet(gender)
    facet = [["designers.name:" + b for b in brands], sizes, ["condition:is_new", "condition:is_gently_used"], ["department:" + dept]]
    if CATEGORY: facet.append(["category:" + CATEGORY])           # grailed's category facet uses our exact five names
    out = []
    for page in range(3):                                         # newest ~300 across his brands in his sizes
        r = grailed_algolia(facet, page=page, hpp=100)
        hits = r.get("hits") or []
        for h in hits:
            if h.get("sold"): continue
            cond = {"is_new":"new","is_gently_used":"gently used"}.get(norm(h.get("condition")))
            if not cond: continue
            iid = str(h.get("id") or h.get("objectID") or "")
            dn = h.get("designer_names") or ((h.get("designers") or [{}])[0] or {}).get("name") or ""
            title = h.get("title", "") or ""
            gcat = h.get("category")                              # trust grailed's own label; fall back to title inference
            out.append({"url":"https://www.grailed.com/listings/"+iid, "id":iid, "platform":"grailed",
                        "brand":dn, "title":title, "category":(gcat if gcat in ALLOWED_CATS else infer_cat(title)), "price":h.get("price"),
                        "size":h.get("size",""), "condition":cond, "gender":gender,
                        "image":((h.get("cover_photo") or {}).get("url") or "").split("?")[0]})
        if len(hits) < 100: break
    print(f"  grailed {gender}: {len(out)} listings across {len(brands)} brand(s), via Algolia (no Apify)")
    return out

# The RealReal via ITS OWN GraphQL API, through Firecrawl stealth (clears TRR's PerimeterX wall), Bright Data fallback.
# Filters SERVER-SIDE by designer + size, so we fetch only his brands in his sizes instead of scraping whole
# categories and discarding ~95%. This is what took TRR off the (maxed) Apify plan — ~30-50x less volume.
TRR_QUERY = ("query P($first:Int,$after:String,$where:ProductFilters,$sortBy:SortBy,$currency:Currencies){"
             "products(first:$first,after:$after,where:$where,sortBy:$sortBy,currency:$currency){"
             "totalCount pageInfo{endCursor hasNextPage} edges{node{id sku name url "
             "brandUnion{...on Designer{name} ...on Artist{name}} price{final{usdCents}} images{url} "
             "attributes{type values} condition availability}}}}")
TRR_TAXCAT = {"men/clothing/outerwear":"outerwear", "men/clothing/sweaters-sweatshirts":"tops",
              "men/clothing/shirts":"tops", "men/clothing/pants":"bottoms", "men/clothing/jeans":"bottoms",
              "men/shoes":"footwear"}
TRR_TAXCAT_W = {"women/clothing/coats-and-jackets":"outerwear", "women/clothing/sweaters":"tops",
                "women/clothing/tops":"tops", "women/clothing/pants":"bottoms", "women/clothing/jeans":"bottoms",
                "women/clothing/dresses":"dresses", "women/clothing/skirts":"skirts", "women/shoes":"footwear"}
# TRR product URLs carry the item's REAL taxonomy (/products/<gender>/clothing/<cat>/slug) and the
# GraphQL API does NOT reliably honor taxonsPermalink (audit 2026-08-04: jeans and women's skirts came
# back from a men's-shirts request and were stored as men's tops). The URL is ground truth — always
# derive category + gender from it; the requested taxon is only the fallback when the URL won't parse.
TRR_UNAVAILABLE = []    # (url, availability) for listings a scan saw as not AVAILABLE — never stored; marked sold if already held
TRR_URL_RX  = re.compile(r"/products/(men|women)/(?:clothing/)?([a-z0-9-]+)/")
TRR_URL_CAT = {"jeans":"bottoms","pants":"bottoms","shorts":"bottoms","shirts":"tops","t-shirts":"tops",
               "sweaters-sweatshirts":"tops","sweaters":"tops","tops":"tops","knitwear":"tops",
               "outerwear":"outerwear","coats-and-jackets":"outerwear","jackets":"outerwear","coats":"outerwear",
               "shoes":"footwear","sneakers":"footwear","boots":"footwear","dresses":"dresses","skirts":"skirts"}

def _trr_json(raw):
    i = (raw or "").find('{"data"')
    if i < 0: return None
    try: return json.loads(raw[i:raw.rfind('}')+1])
    except Exception:
        try: return json.loads(raw[i:])
        except Exception: return None

def trr_graphql(variables):
    url = "https://api.therealreal.com/graphql?query=" + urllib.parse.quote(TRR_QUERY) + "&variables=" + urllib.parse.quote(json.dumps(variables))
    _count(FIRECRAWL_CALLS)
    with FIRECRAWL_SEM:
        st, r = http("POST", "https://api.firecrawl.dev/v2/scrape",                 # Firecrawl stealth clears TRR's PerimeterX wall
                     {"url": url, "formats": ["rawHtml"], "proxy": "stealth", "maxAge": 0},
                     {"Authorization": "Bearer " + FIRE}, timeout=180)
    data = (r.get("data") or {}) if isinstance(r, dict) else {}
    sc = (data.get("metadata") or {}).get("statusCode")
    payload = _trr_json(data.get("rawHtml") or "") if sc == 200 else None
    if payload is None and BRIGHTDATA:                                              # fallback: Bright Data Web Unlocker (only if configured)
        st2, r2 = http("POST", "https://api.brightdata.com/request",
                       {"zone": os.environ.get("BRIGHTDATA_ZONE", "web_unlocker1"), "url": url, "format": "raw"},
                       {"Authorization": "Bearer " + BRIGHTDATA}, timeout=180)
        payload = _trr_json(r2 if isinstance(r2, str) else json.dumps(r2))
    return ((payload or {}).get("data") or {}).get("products") if payload else None

def _trr_taxon(taxon, cat, slugs, loved_raw, gender):
    out = []; sold = 0
    buckets = {"taxonsPermalink": [taxon], "designerSlug": slugs}
    if gender == "men" and cat in ("outerwear", "tops"): buckets["clothingSize"] = ["27", "28", "29"]   # men L/XL/XXL server-side; women filtered client-side
    after = None
    for _page in range(2):                                     # newest 2 pages/category = the fresh delta
        v = {"first": 120, "currency": "USD", "sortBy": "NEWEST", "where": {"buckets": buckets}}
        if after: v["after"] = after
        pr = trr_graphql(v)
        if not pr:
            print(f"  trr {taxon}: blocked/empty"); break
        for e in pr.get("edges", []):
            n = e.get("node") or {}
            url = (n.get("url") or "").split("?")[0]
            if (n.get("availability") or "AVAILABLE") != "AVAILABLE":      # sold / on hold (Charles 2026-09-23): never store
                TRR_UNAVAILABLE.append((url, n.get("availability"))); sold += 1; continue
            brand = (n.get("brandUnion") or {}).get("name") or ""
            # category + gender from the item's OWN URL taxonomy (TRR ignores the taxon filter);
            # gender attribute is the secondary signal (usually absent), scan scope the last resort.
            um = TRR_URL_RX.search(url)
            ucat = TRR_URL_CAT.get(um.group(2)) if um else None
            gattr = " ".join(str(x) for a in (n.get("attributes") or []) if str(a.get("type","")).upper()=="GENDER" for x in (a.get("values") or [])).lower()
            gfall = "women" if ("women" in gattr or gattr == "female") else ("men" if ("men" in gattr or gattr == "male") else gender)
            g = um.group(1) if um else gfall
            sizeparts = [str(x) for a in (n.get("attributes") or []) if a.get("type") in ("CLOTHING_SIZE","SHOE_SIZE","MENS_WAIST","WOMENS_SIZE","DRESS_SIZE") for x in (a.get("values") or [])]
            price = None
            try: price = (((n.get("price") or {}).get("final") or {}).get("usdCents") or 0) / 100 or None
            except Exception: pass
            imgs = n.get("images") or []
            out.append({"url": url, "id": str(n.get("id") or n.get("sku") or ""),
                        "platform": "therealreal", "brand": brand_matches(brand, loved_raw) or brand,
                        "title": n.get("name", ""), "category": ucat or cat, "price": price, "size": " ".join(sizeparts),
                        "condition": n.get("condition") or "gently used", "gender": g,
                        "image": ((imgs[0].get("url", "") if imgs and isinstance(imgs[0], dict) else "") or "").split("?")[0]})
        pi = pr.get("pageInfo") or {}
        after = pi.get("endCursor")
        if not pi.get("hasNextPage"): break
    off = sum(1 for r in out if r.get("category") != cat or r.get("gender") != gender)
    print(f"  trr {taxon}: {len(out)} items" + (f" ({off} off-taxon, retagged from URL)" if off else "") + (f" ({sold} not available, skipped)" if sold else ""))
    return out

def scrape_trr(loved, loved_raw, gender="men"):
    slugs = [s for s in (re.sub(r"[^a-z0-9]+", "-", norm(b)).strip("-") for b in loved_raw) if s]  # loved brands -> TRR designer slugs
    src = TRR_TAXCAT_W if gender == "women" else TRR_TAXCAT
    taxcat = {t: c for t, c in src.items() if not CATEGORY or c == CATEGORY}   # category scan -> only matching taxons
    # the taxons are independent — run them concurrently (each was 30-90s through the stealth proxy)
    from concurrent.futures import ThreadPoolExecutor
    out = []
    with ThreadPoolExecutor(max_workers=max(1, len(taxcat))) as ex:
        for part in ex.map(lambda tc: _trr_taxon(tc[0], tc[1], slugs, loved_raw, gender), taxcat.items()):
            out += part
    return out

def firecrawl_scrape(url, schema, proxy="auto", wait=9000, return_meta=False):
    _count(FIRECRAWL_CALLS)
    with FIRECRAWL_SEM:
        st, r = http("POST", "https://api.firecrawl.dev/v2/scrape",
                     {"url":url,"formats":[{"type":"json","schema":schema}],"waitFor":wait,"proxy":proxy,"maxAge":0},
                     {"Authorization":"Bearer "+FIRE}, timeout=180)
    if st != 200 or not isinstance(r, dict): return None
    data = r.get("data") or {}
    return data if return_meta else data.get("json")   # return_meta -> full data (json + metadata og:image)

def scrape_ssense(brands, loved_raw, existing=None, per_brand=6, gender="men"):
    # SSENSE needs the stealth proxy + a proper JSON Schema, or the extraction comes back empty.
    LIST = {"type":"object","properties":{"products":{"type":"array","items":{"type":"object","properties":{
        "name":{"type":"string"},"price":{"type":"number"},"url":{"type":"string"},"image":{"type":"string"}}}}}}
    SIZE = {"type":"object","properties":{"name":{"type":"string"},
        "sizesAvailable":{"type":"array","items":{"type":"string"}},"image":{"type":"string"}}}
    existing = existing or set()
    seg = "women" if gender == "women" else "men"
    def _brand(b):                                                # one brand: listing + per-product size pages
        res = []
        slug = re.sub(r"[^a-z0-9]+","-",norm(b)).strip("-")
        data = firecrawl_scrape(f"https://www.ssense.com/en-us/{seg}/designers/{slug}", LIST, proxy="stealth", wait=12000)
        prods = (data or {}).get("products") or []
        fresh = 0
        for p in prods:
            if fresh >= per_brand: break
            title = p.get("name",""); cat = infer_cat(title)
            if cat not in ALLOWED_CATS: continue
            if CATEGORY and cat != CATEGORY: continue             # category scan: skip before the pricey product-page scrape
            purl = (p.get("url") or "").split("?")[0]
            if not purl: continue
            if purl in existing: continue                         # already cataloged: the per-product stealth scrape was the credit leak
            fresh += 1
            szdata = firecrawl_scrape(purl, SIZE, proxy="stealth", wait=9000, return_meta=True) or {}   # json (sizes) + metadata (og:image)
            sizes = " ".join((szdata.get("json") or {}).get("sizesAvailable") or [])
            if not in_size(cat, sizes, b, gender): continue
            meta = szdata.get("metadata") or {}
            og = meta.get("ogImage") or meta.get("og:image") or ""
            if isinstance(og, list): og = og[0] if og else ""
            def _valid(u):                                                                # only a real, full ssense image (not a truncated/placeholder url)
                u = (u or "").split("?")[0]
                return u if (u.startswith("http") and ("res.cloudinary.com/ssenseweb/image/upload/" in u or re.search(r"ssensemedia\.com/images/w_\d", u))) else None
            img = _valid(og) or _valid((szdata.get("json") or {}).get("image")) or _valid(p.get("image"))
            if not img: continue                                                          # no usable image -> skip the item entirely
            m = re.search(r"(\d+)$", purl)
            res.append({"url":purl,"id":(m.group(1) if m else purl),"platform":"ssense","brand":b,
                        "title":title,"category":cat,"price":p.get("price"),"size":sizes,
                        "condition":"new","gender":gender,"image":img})
        return res
    from concurrent.futures import ThreadPoolExecutor
    out = []
    with ThreadPoolExecutor(max_workers=8) as ex:                 # brands in parallel; Firecrawl gate bounds the fan-out
        for part in ex.map(_brand, brands[:8]): out += part     # light pass to control credits
    return out

# ---------- rank a new piece by his EYE (Claude vision vs the stored taste rubric) ----------
def vision_score(image_url, brief):
    if not (ANTHROPIC_KEY and brief and image_url): return None
    prompt = ("You are ranking one fashion piece for a single collector. Their visual taste rubric:\n"
              + (brief.get("brief","")) + "\n\nLOVED signals: " + "; ".join(brief.get("lovedSignals", []))
              + "\nPASSED signals: " + "; ".join(brief.get("passedSignals", []))
              + "\n\nLook at the photo and score how strongly THIS piece matches his taste. "
                "0.90-1.00 quintessentially him; 0.65-0.85 clearly his lane; 0.40-0.60 plausible; "
                "0.15-0.35 leans passed; 0.00-0.15 not him. Also give 3-6 short visual tags. Call the score tool.")
    body = {"model": "claude-haiku-4-5-20251001", "max_tokens": 400,
            "tools": [{"name": "score", "description": "Record taste-fit score and visual tags.",
                       "input_schema": {"type": "object", "properties": {
                           "visualFit": {"type": "number"}, "tags": {"type": "array", "items": {"type": "string"}}},
                           "required": ["visualFit", "tags"]}}],
            "tool_choice": {"type": "tool", "name": "score"},
            "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "url", "url": image_url}},
                {"type": "text", "text": prompt}]}]}
    st, r = http("POST", "https://api.anthropic.com/v1/messages", body,
                 {"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01"}, timeout=60)
    if st != 200 or not isinstance(r, dict): return None
    for block in r.get("content", []):
        if block.get("type") == "tool_use":
            inp = block.get("input") or {}
            vf = inp.get("visualFit")
            if isinstance(vf, (int, float)): return (float(vf), inp.get("tags") or [])
    return None

# ---------- main ----------
_PK = {"catalog": "url", "signals": "url", "user_scores": "url", "taste": "user_id", "feeds": "user_id"}  # stable paging: Range windows without ORDER BY overlap/skip rows as the heap changes (2026-09-23 incident)
def fetch_all(table, select):
    rows=[]; start=0; step=1000; tries=0
    while True:
        st,part = sb("GET", f"/rest/v1/{table}?select={select}&order={_PK.get(table, 'url')}", None, {"Range-Unit":"items","Range":f"{start}-{start+step-1}"})
        if st not in (200,206) or not isinstance(part, list):
            if tries < 3 and (st == 0 or st >= 500):          # transient outage: retry, don't scan against a partial catalog
                tries += 1; print(f"  fetch {table} {st} — retry {tries}"); _time.sleep(5 * 2 ** tries); continue
            print("fetch fail", table, st); sys.exit(1)       # a partial `existing` set would re-insert + re-attribute known items
        tries = 0
        rows += part
        if len(part) < step: break
        start += step
    return rows

# sources mislabel accessories as clothing ("Leather Belt" under tops) — retag by title
_KIDS = re.compile(r"\b(?:boys|girls)['’](?=\s)|\bkids?\b|\btoddler\b|\binfant\b|\byouth\b(?= ?(?:size|xs|s|m|l|xl)\b)|\bboys'? (?:size|swim|tee|hoodie|jacket|pants|shorts)\b|\bgirls'? (?:size|swim|dress)\b", re.I)
_JKT  = re.compile(r"\b(?:track|coach|bomber|denim|leather|puffer|shirt|work|chore|trucker|varsity|harrington) jackets?\b|\bwindbreaker\b|\banorak\b", re.I)
_ACC = re.compile(r"\b(belt|wallet|card ?holder|scarf|beanie|keychain|sunglasses|bracelet|necklace|ring|earring)s?\b", re.I)
_ACC_NOT = re.compile(r"belted|belt(ed)?[- ]bag|ring[- ]?(collar|zip)", re.I)

def filter_new(found, known, loved):
    rows = []; newurls = set()
    for it in found:
        url = it.get("url")
        if not url or not it.get("brand") or not str(it.get("image","")).startswith("http"): continue  # reject data:/placeholder images
        if url in known or url in newurls: continue                # only genuinely new
        title = it.get("title") or ""
        if _KIDS.search(title): continue                            # children's sizes never fit anyone here
        if _ACC.search(title) and not _ACC_NOT.search(title):
            it["category"] = "accessories"                          # belts etc. tagged as tops -> retag, then gate below
        if it["category"] == "tops" and _JKT.search(title):
            it["category"] = "outerwear"                            # sources file track/coach jackets under tops
        cat = it["category"]
        if cat not in ALLOWED_CATS: continue
        # gender: trust the scraper's tag; firm it up from the title (catches source cross-leaks)
        it["gender"] = infer_gender(title, cat, it.get("gender"))
        if not in_size(cat, it.get("size"), it.get("brand"), it["gender"]): continue
        if it["gender"] == "men" and is_blazer(it.get("title")): continue   # blazer rule is a menswear preference
        newurls.add(url)
        tags = tags_from(it["title"])
        rows.append({**it, "reasons": tags, "base_score": base_score(it["brand"], tags, loved),
                     "sz": size_bucket(it), "first_seen": TODAY, "last_seen": TODAY})
    return rows, newurls

def trr_probe():
    """One-off schema discovery for TRR's GraphQL (dispatch conductor with trr_probe=1). Introspects
    the Product type + root queries, then asks for candidate availability fields — validation
    errors name every unknown field at once, so whatever is NOT in the error list exists."""
    def call(q, variables=None):
        url = "https://api.therealreal.com/graphql?query=" + urllib.parse.quote(q) + ("&variables=" + urllib.parse.quote(json.dumps(variables)) if variables else "")
        _count(FIRECRAWL_CALLS)
        st, r = http("POST", "https://api.firecrawl.dev/v2/scrape", {"url": url, "formats": ["rawHtml"], "proxy": "stealth", "maxAge": 0},
                     {"Authorization": "Bearer " + FIRE}, timeout=180)
        data = (r.get("data") or {}) if isinstance(r, dict) else {}
        raw = re.sub(r"<[^>]+>", "", data.get("rawHtml") or "")
        return st, (data.get("metadata") or {}).get("statusCode"), raw
    st, sc, raw = call('query{__type(name:"Product"){fields{name type{name kind ofType{name kind}}}} __schema{queryType{fields{name}}}}')
    print(f"PROBE introspection: firecrawl {st}, page {sc}, {len(raw)} chars\n{raw[:12000]}\n")
    # probe 4: v3 showed no bulk SKU/id filter but a root product(slug: String!) query. Does it return
    # availability, and can GraphQL ALIASES batch many lookups per call (the nightly re-check budget)?
    # 15 newest + 15 oldest stored listings, so the SOLD vocabulary shows up too.
    from collections import Counter
    rows_n = sb("GET", "/rest/v1/catalog?select=url&platform=eq.therealreal&order=first_seen.desc&limit=15")[1]
    rows_o = sb("GET", "/rest/v1/catalog?select=url&platform=eq.therealreal&order=first_seen.asc&limit=15")[1]
    urls = [r["url"] for r in (rows_n if isinstance(rows_n, list) else []) + (rows_o if isinstance(rows_o, list) else [])]
    slugs_ = [u.rstrip("/").rsplit("/", 1)[-1] for u in urls]
    st, sc, raw = call('query P($s:String!){product(slug:$s){id sku url availability}}', {"s": slugs_[0]})
    print(f"PROBE product(slug) single [{slugs_[0]}]: page {sc}\n{raw[:600]}\n")
    q = "query{" + " ".join(f'p{i}: product(slug:"{sl}"){{sku availability}}' for i, sl in enumerate(slugs_)) + "}"
    st, sc, raw = call(q)
    j = _trr_json(raw)
    if j and j.get("data"):
        vals = Counter(json.dumps((v or {}).get("availability") if isinstance(v, dict) else v) for v in j["data"].values())
        print(f"PROBE aliased batch of {len(slugs_)}: OK -> {dict(vals)}")
        for k, v in list(j["data"].items())[:30]:
            print(f"   {k}: {json.dumps(v)[:90]}")
    else:
        print(f"PROBE aliased batch of {len(slugs_)}: page {sc}\n{raw[:900]}")

def main():
    if os.environ.get("TRR_PROBE"):
        trr_probe(); return
    # ALL users' taste rows: loved brands and sizes are UNIONED (the shared catalog serves everyone);
    # tasteWeights for scan-cap ranking still come from the first row (fine at small N — it only
    # affects which candidates a manual scan keeps, and scans are per-person anyway).
    st, taste_rows = sb("GET", "/rest/v1/taste?select=user_id,payload")
    taste_rows = taste_rows if isinstance(taste_rows, list) else []
    payload = (taste_rows or [{}])[0].get("payload", {}) or {}
    # manual scan from the app: the requester is the newest conductor_dispatches row. Rank the scan
    # cap by THEIR taste and tell the rebuild step to rebuild only their feed (11 min -> ~1 min).
    requester = None
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        st_d, disp = sb("GET", "/rest/v1/conductor_dispatches?select=user_id,created_at&order=created_at.desc&limit=1")
        if st_d == 200 and isinstance(disp, list) and disp:
            from datetime import datetime, timezone
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(disp[0]["created_at"].replace("Z", "+00:00"))).total_seconds()
            if age < 1800: requester = disp[0]["user_id"]
    if requester:
        p_req = next(((t.get("payload") or {}) for t in taste_rows if t.get("user_id") == requester), None)
        if p_req: payload = p_req
        if os.environ.get("GITHUB_ENV"):
            with open(os.environ["GITHUB_ENV"], "a") as fh: fh.write(f"REBUILD_USER={requester}\n")
        print(f"manual scan for user {requester[:8]}: ranked by their taste, rebuild scoped to them")
    # scope (audit 2026-10-14): a MANUAL scan is one person's scan — their brands, their sizes.
    # The cross-user union sent 38 of the 47 denim jackets a search stored straight to
    # size-retirement, and half of the 24 random brands weren't even theirs. The nightly keeps
    # the union so the shared catalog serves everyone.
    scope_rows = [t for t in taste_rows if t.get("user_id") == requester] if requester else taste_rows
    if requester and not any(((t.get("payload") or {}).get("sizes") and (t.get("payload") or {}).get("brands", {}).get("loved")) for t in scope_rows):
        scope_rows = taste_rows                       # mid-onboarding requester: nothing to scope by yet
    loved_raw, seen_b = [], set()
    for t in scope_rows:
        for b in ((t.get("payload") or {}).get("brands", {}) or {}).get("loved", []):
            if norm(b) not in seen_b:
                seen_b.add(norm(b)); loved_raw.append(b)
    loved = set(norm(b) for b in loved_raw)
    load_union_sizes(scope_rows)
    if scope_rows is not taste_rows: print(f"  scope: {len(loved_raw)} loved brands + sizes of user {requester[:8]} only")
    if not loved_raw:
        print("no loved brands found — aborting"); return
    # brands: explicit override (on-demand / testing) OR a rotating slice to bound daily cost
    override = os.environ.get("BRANDS", "").strip()
    if override:
        # canonicalize what he typed against grailed's designer index (fixes case, typos,
        # and missing commas like "thug club adidas" -> Thug Club + Adidas)
        typed = [b.strip() for b in override.split(",") if b.strip()]
        todays = grailed_canon_brands(typed)
        print(f"brand override: {typed} -> {todays}")
        if not todays:
            print("none of the requested brands exist on grailed — aborting instead of scanning randoms"); return
    elif QUERY:
        todays = list(loved_raw)                      # a keyword search covers the WHOLE wall (Algolia is free; chunked below), not a random 24
    else:
        n = min(BRANDS_PER_RUN, len(loved_raw))
        todays = random.sample(loved_raw, n)          # random slice each run so repeat scans hit fresh brands
    print(f"loved brands: {len(loved_raw)} | this run scrapes {len(todays)}: {todays[:6]}{'...' if len(todays)>6 else ''}" + (f" | query: {QUERY!r}" if QUERY else ""))
    print(f"sources: {SOURCES} | max/brand: {MAX_PER_BRAND}")

    existing = set(r["url"] for r in fetch_all("catalog", "url"))
    print(f"catalog has {len(existing)} urls")

    # deep-gated brands (computed by build_feed_cloud from his live signals): the paid sources
    # sample them once a week instead of daily; grailed is free so it keeps them at full cadence
    import zlib
    deep = set((payload.get("signals", {}) or {}).get("brandLanes", {}).get("deepGatedBrands") or [])
    doy = date.today().timetuple().tm_yday
    def weekly_slot(b): return zlib.crc32(norm(b).encode()) % 7 == doy % 7
    paid_base  = todays if override else loved_raw    # a brand-specific scan stays brand-specific on EVERY source
    paid_raw   = [b for b in paid_base if norm(b) not in deep or weekly_slot(b)]
    paid_today = [b for b in todays    if norm(b) not in deep or weekly_slot(b)]
    if len(paid_raw) < len(paid_base):
        skipped = sorted(set(norm(b) for b in paid_base) - set(norm(b) for b in paid_raw))
        print(f"paid sources skip {len(skipped)} deep-gated brand(s) today (weekly slot): {skipped}")

    # scan scope: an explicit GENDER (a woman's manual scan) hits just her side; the daily run
    # (GENDER unset) scrapes BOTH so the shared catalog serves everyone. Union of users' genders
    # keeps us from scraping women's if no woman exists yet.
    user_genders = {norm((t.get("payload") or {}).get("gender")) or "men" for t in scope_rows} or {"men"}   # a manual scan scrapes the requester's side only (women's SSENSE alone was 5 of a 9-minute scan)
    genders = [GENDER] if GENDER in ("men", "women") else sorted(g for g in ("men", "women") if g in user_genders)
    print(f"scanning genders: {genders}")

    # every source x gender runs concurrently — they were sequential, ~25 min of wall clock that
    # was almost all proxy latency. Firecrawl fan-out is still bounded by FIRECRAWL_SEM.
    from concurrent.futures import ThreadPoolExecutor
    jobs = []
    for g in genders:
        if "grailed" in SOURCES:              jobs.append((f"grailed {g}", lambda g=g: scrape_grailed(todays, loved, g)))        # Grailed Algolia (no Apify)
        if "therealreal" in SOURCES and FIRE: jobs.append((f"trr {g}",     lambda g=g: scrape_trr(loved, paid_raw, g)))          # TRR GraphQL via Firecrawl
        if "ssense" in SOURCES and FIRE:      jobs.append((f"ssense {g}",  lambda g=g: scrape_ssense(paid_today, loved_raw, existing, gender=g)))
    found = []
    def _run(job):
        name, fn = job; t0 = _time.time()
        try: out = fn()
        except Exception as e: print(f"  {name} FAILED: {e}"); out = []
        print(f"  {name}: {len(out)} items in {round(_time.time() - t0)}s"); return out
    with ThreadPoolExecutor(max_workers=max(1, len(jobs))) as ex:
        for out in ex.map(_run, jobs): found += out
    print(f"scraped {len(found)} raw items")
    if "grailed" in SOURCES and not QUERY and not override and not CATEGORY:
        try: found += style_lane(taste_rows, requester)
        except Exception as e: print("  style lane failed (continuing):", e)

    # cleared stays cleared (Charles 2026-09-22): a scan re-finding a dismissed listing no longer
    # restores it. The feed builder treats clears as half-weight dislikes and hides the same piece
    # in the same size; a different size or color is a different listing and still comes through.

    rows, seen = filter_new(found, existing, loved)
    _tag = {it["url"]: it.get("_tag") for it in found if it.get("_tag")}
    if _tag:
        cnt = Counter(); kept_ = []
        for r in rows:
            t_ = _tag.get(r["url"])
            if t_:
                if cnt[t_] >= STYLE_MAX: continue
                cnt[t_] += 1; r["reasons"] = (r.get("reasons") or []) + [t_]
            r.pop("_tag", None); kept_.append(r)
        rows = kept_
        print(f"  style lane: {dict(cnt)} new pieces kept (cap {STYLE_MAX}/user)")
    for r in rows: r.pop("_tag", None)

    # TRR listings this scan saw as no-longer-available that we already hold: tag them sold
    # (reasons += "sold" — the same marker mechanism as "unrated") so no feed shows them again
    gone = sorted({u for u, _ in TRR_UNAVAILABLE if u and u in existing})
    if gone: mark_sold(gone)

    # ---- top up: keep pulling FRESH grailed brands until we reach the minimum ----
    # NEVER on a brand-specific scan: asking for thug club must not backfill with randoms —
    # coming back under target is the honest answer when the brand has nothing new.
    if MIN_NEW and "grailed" in SOURCES and len(rows) < MIN_NEW and not override:
        pool = [b for b in loved_raw if b not in todays]
        random.shuffle(pool)
        while len(rows) < MIN_NEW and pool:
            batch, pool = pool[:8], pool[8:]
            more, mu = filter_new(scrape_grailed(batch, loved), existing | seen, loved)
            rows += more; seen |= mu
            print(f"  top-up +{len(more)} -> {len(rows)}/{MIN_NEW} new")
    print(f"{len(rows)} NEW in-size items after filtering")

    # manual scans cap the insert at MIN_NEW — cap the CANDIDATES first (3x, by base score) so the
    # vision pass doesn't attribute 800 pieces to keep 50 (2026-09-23: ~6 min + ~$3 per manual scan)
    if MIN_NEW and len(rows) > 3 * MIN_NEW:
        rows.sort(key=lambda r: -(r.get("base_score") or 0))
        rows = rows[:3 * MIN_NEW]
        print(f"pre-cap: attributing the top {len(rows)} candidates by base score for a target of {MIN_NEW}")
    # ---- stage 1: ONE shared attribute look per new item. User-agnostic — every user's ranking
    # becomes arithmetic over these; replaces the old per-user vision pass at scrape time. ----
    # Lazy (audit 2026-10-14): the nightly attributed ~7,900 items a week while 908 could reach
    # Charles and 471 the other active user — the rest served feeds nobody opened. Only pieces an
    # ACTIVE user (tapped in the last 14 days) could see get the look tonight; a dormant user who
    # comes back has their reachable backlog attributed by their own rebuild.
    rows_attr = rows
    if rows and not requester:
        reach = active_reach(taste_rows)
        if reach is not None:
            rows_attr = [r for r in rows if any(p(r) for p in reach)]
            print(f"lazy attrs: {len(rows_attr)} of {len(rows)} new items can reach an active user")
    if ANTHROPIC_KEY and rows_attr:
        from concurrent.futures import ThreadPoolExecutor
        def _ax(r):
            a = taste_model.extract_attrs(ANTHROPIC_KEY, r.get("image"), r.get("title") or "")
            if a is None:
                a = taste_model.extract_attrs(ANTHROPIC_KEY, r.get("image"), r.get("title") or "")  # one retry
            if a is not None: r["attrs"] = a
        with ThreadPoolExecutor(max_workers=16) as ex:
            list(ex.map(_ax, rows_attr))
        print(f"stage-1 attributes extracted for {sum(1 for r in rows if r.get('attrs'))}/{len(rows)} new items")
    elif rows:
        print("no ANTHROPIC_API_KEY — items stored without attributes (title-based fallback ranking)")
    if NO_VISION and rows:
        # raw scan: tagged unrated -> exempt from taste lanes, feed shows newest-first
        for r in rows:
            r["reasons"] = (r.get("reasons") or []) + ["unrated"]
        print(f"raw scan — {len(rows)} new items kept unrated (personal ranking skipped)")

    # rank-time personal score (_s1) from the taste weights the feed builder fits and publishes.
    # NOT stored — base_score stays user-neutral; _s1 is stripped before insert.
    tw = (payload.get("signals", {}) or {}).get("tasteWeights") or {}
    brates = (payload.get("signals", {}) or {}).get("brandRates") or {}
    if tw and not NO_VISION:
        lanes_ = (payload.get("signals", {}) or {}).get("brandLanes", {}) or {}
        gated_lanes = set(lanes_.get("gatedCombos") or []); deep_lanes = {norm(b) for b in (lanes_.get("deepGatedBrands") or [])}
        for r in rows:
            a = r.get("attrs")
            if a:
                br = brates.get((r.get("brand") or "").lower(), 0.25)
                r["_s1"] = taste_model.predict(tw, taste_model.featurize(a, r.get("brand"), r.get("price"), r.get("category"), br))
                # the feed gates these lanes (brand x category he passes on) unless they rank in his top
                # band — the scan cap must know that too, or it spends its slots on pieces the feed hides
                # (2026-10-14: 21 of 50 stored pieces never reached the feed)
                if f"{norm(r.get('brand'))}|{norm(r.get('category'))}" in gated_lanes or norm(r.get("brand")) in deep_lanes:
                    r["_s1"] *= 0.5

    # MIN_NEW is a TARGET, not just a floor: the top-up loop pulls brands until we reach it,
    # and here we cap at exactly N — his best N by taste, or the newest N on a raw scan.
    if MIN_NEW and len(rows) > MIN_NEW:
        if not NO_VISION:                              # taste rank only — no seasonal slots (all-season shopper)
            rows.sort(key=lambda r: -(r.get("_s1", r.get("base_score") or 0)))
        rows = rows[:MIN_NEW]
        print(f"target {MIN_NEW}: kept {len(rows)} of what was found")

    for r in rows: r.pop("_s1", None)              # rank-time only — never stored
    # PostgREST bulk insert needs IDENTICAL keys on every row ("All object keys must match").
    # Lazy attrs leaves most rows without "attrs": 0 of ~1,900 stored every nightly 10-15..10-25.
    all_keys = set().union(*(r.keys() for r in rows)) if rows else set()
    for r in rows:
        for k in all_keys: r.setdefault(k, None)

    inserted = 0
    for i in range(0, len(rows), 500):
        part = rows[i:i+500]
        st, res = sb("POST", "/rest/v1/catalog?on_conflict=url", part, {"Prefer":"resolution=ignore-duplicates,return=minimal"})
        if st not in (200,201,204): print("insert fail", st, str(res)[:200]); break
        inserted += len(part)
        print(f"  inserted {inserted}/{len(rows)}")
    if inserted < len(rows): print(f"WARNING: only {inserted} of {len(rows)} stored — see insert fail above")
    print("CONDUCTOR DONE — new items:", inserted)
    if requester and (QUERY or CATEGORY or override):
        # results shelf: the rebuild step pins exactly these pieces at the top of the requester's
        # feed as "your search", instead of folding them into the regular feed where the diversity
        # order scatters them (2026-09-25: 7 denim jackets spread between card 5 and card 45)
        label = " ".join(x for x in (QUERY, CATEGORY, ("brands: " + override) if override else "") if x).strip()
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scan_result.json"), "w") as fh:
                json.dump({"user": requester, "query": label, "category": CATEGORY or "", "urls": [r["url"] for r in rows[:inserted]], "at": TODAY, "id": f"{TODAY}:{os.environ.get('GITHUB_RUN_ID', 'local')}"}, fh)
            print(f"  results shelf: {inserted} pieces for {label!r}")
        except Exception as e:
            print("  results shelf not written:", e)
    taste_model.write_run_record(SB_URL, SB_SECRET, "scan", {
        "sources": SOURCES, "genders": genders, "brands_scanned": len(todays),
        "found": len(found), "new": inserted, "query": QUERY or None, "requester": (requester or "")[:8] or None,
        "firecrawl_calls": FIRECRAWL_CALLS[0], "apify_calls": APIFY_CALLS[0],
        "duration_s": round(_time.time() - _T0),
    })

def active_reach(taste_rows, days=14):
    """Predicates for 'could this new item reach an ACTIVE user's feed' (gender + sizes; the brand
    wall is left open so gems stay possible). None = can't tell (no signals table access) ->
    attribute everything, like before."""
    from datetime import datetime, timezone, timedelta
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    st, rows_ = sb("GET", f"/rest/v1/signals?select=user_id&created_at=gte.{urllib.parse.quote(since)}&limit=20000")
    if st != 200 or not isinstance(rows_, list): return None
    active = {r["user_id"] for r in rows_}
    preds = []
    for t in taste_rows:
        if t.get("user_id") not in active: continue
        p = t.get("payload") or {}
        g = norm(p.get("gender")) or "men"
        sz = p.get("sizes") or {}
        if not sz:
            preds.append(lambda r, g=g: (norm(r.get("gender")) or "men") in (g, "unisex"))   # size-less users see their whole gender
            continue
        rx = {}
        for cat_, toks in (("tops", sz.get("tops")), ("outerwear", sz.get("outerwear") or sz.get("tops")), ("bottoms", sz.get("waist")),
                           ("footwear", sz.get("shoes")), ("dresses", sz.get("dresses") or sz.get("tops")), ("skirts", sz.get("skirts") or sz.get("waist"))):
            rx[cat_] = _size_re({norm(x) for x in (toks or []) if x})
        def pred(r, g=g, rx=rx):
            if (norm(r.get("gender")) or "men") not in (g, "unisex"): return False
            if r.get("category") == "accessories": return True
            x = rx.get(r.get("category")); s = norm(r.get("size"))
            return bool(x and s and x.search(s))
        preds.append(pred)
    return preds

def mark_sold(urls):
    n = 0
    for i in range(0, len(urls), 50):
        chunk = urls[i:i+50]
        st, rows_ = sb("GET", "/rest/v1/catalog?select=url,reasons&url=in.(" + ",".join(urllib.parse.quote(u, safe="") for u in chunk) + ")")
        if st != 200 or not isinstance(rows_, list): print(f"  mark_sold fetch {st}"); continue
        for r in rows_:
            rs = r.get("reasons") or []
            if "sold" in rs: continue
            st2, _ = sb("PATCH", "/rest/v1/catalog?url=eq." + urllib.parse.quote(r["url"], safe=""), {"reasons": rs + ["sold"]}, {"Prefer": "return=minimal"})
            if st2 in (200, 204): n += 1
    print(f"  marked {n} already-cataloged TRR listing(s) sold")
    return n

def size_bucket(it):
    s = norm(it.get("size")); cat = it.get("category","")
    if cat == "footwear":
        if "15" in s: return "us15"
        if "14" in s: return "us14"
        if "46" in s or "47" in s or "48" in s: return "eu46-48"
        if "13" in s: return "eu46-48"          # balenciaga eu46 normalized to us13
        return "other"
    if cat == "accessories":
        return "os"
    if cat == "bottoms":
        if "38" in s: return "w38"
        if "36" in s or "37" in s: return "w36"
        if "xxl" in s or "56" in s: return "XXL"
        if "xl" in s or "54" in s: return "XL"
        if "l" in s or "52" in s: return "L"
        return "other"
    if "xxl" in s or "2xl" in s or "56" in s: return "XXL"
    if "xl" in s or "54" in s: return "XL"
    if "l" in s or "52" in s: return "L"
    return "other"


# ---------- STYLE LANE (2026-11-12 R&D: brand-restricted scans cap the range. Style searches mined
# from a user's own likes, with NO designer filter, cleared the taste bar 31% of the time vs 10%
# for the loved-brand pool, and 309 of 394 hits came from brands outside the wall). Free: Grailed
# Algolia only. Each find is tagged "discovery:<uid8>" so THAT user's builder lets it past the
# brand wall (still subject to never-show, brand rules, sizes, gates and the taste ranking).
STYLE_QUERIES = int(os.environ.get("STYLE_QUERIES", "14"))
STYLE_MAX = int(os.environ.get("STYLE_MAX", "300"))       # new style-lane pieces per user per run (attrs cost ~$0.004 each)
_STYLE_STOP = set("the a an and of with in on for size new mens men's men women womens xl l m s xxl xs vintage authentic tags w/ by x "
                  "rare nwt bnwt brand used good great condition fits fit like".split())
_BARE_Q = {"long sleeve", "short sleeve", "zip hoodie", "polo shirt", "sleeve shirt", "zip jacket", "shirt black"}   # garment names, not a taste
STYLE_PER_CAT = int(os.environ.get("STYLE_PER_CAT", "3"))   # min searches each for bottoms + footwear
def style_queries(uid, payload, n=STYLE_QUERIES):
    from datetime import datetime, timezone, timedelta
    since = (datetime.now(timezone.utc) - timedelta(days=365)).isoformat()
    st, sg = sb("GET", f"/rest/v1/signals?select=url&user_id=eq.{uid}&action=in.(liked,carted)&created_at=gte.{urllib.parse.quote(since)}&limit=3000")
    urls_ = [r["url"] for r in sg] if st == 200 and isinstance(sg, list) else []
    titles = []
    for i in range(0, len(urls_), 50):
        st2, rr = sb("GET", "/rest/v1/catalog?select=title,brand,category&url=in.(" + ",".join(urllib.parse.quote(u, safe="") for u in urls_[i:i+50]) + ")")
        if st2 == 200 and isinstance(rr, list): titles += rr
    brands_l = {norm(b) for b in ((payload.get("brands") or {}).get("loved") or [])} | {norm(r.get("brand")) for r in titles}
    btoks = {t for b in brands_l for t in re.findall(r"[a-z]+", b)}
    bg = Counter(); bgc = {"bottoms": Counter(), "footwear": Counter()}
    for r in titles:
        w = [t for t in re.findall(r"[a-z]+", (r.get("title") or "").lower()) if t not in _STYLE_STOP and t not in btoks and len(t) > 2]
        pairs = [" ".join(p) for p in zip(w, w[1:])]
        bg.update(pairs)
        if r.get("category") in bgc: bgc[r["category"]].update(pairs)
    q = [k for k, c in bg.most_common(80) if c >= 2][:n]
    # 2026-12-10: likes skew to outerwear + tops, so mined searches were ~all jackets and shirts and the
    # lane barely looked for trousers or shoes (8 bottoms + 4 footwear likes in a month). Every user now
    # gets STYLE_PER_CAT searches each for bottoms and footwear: mined from their own likes in that
    # category first, then their stated direction, then plain defaults.
    pref0 = ((((payload.get("direction") or {}).get("silhouettes") or {}).get("prefer") or [""])[0] or "").strip()
    defaults = {"bottoms": [f"{pref0} jeans".strip(), f"{pref0} trousers".strip(), "leather pants", "straight leg denim"],
                "footwear": ["leather boots", "derby shoes", "chelsea boots", "leather sneakers"]}
    for cat_, cnt in bgc.items():
        have = sum(1 for k in q if k in cnt)
        extra = [k for k, c in cnt.most_common(40) if c >= 2 and k not in q] + [d for d in defaults[cat_] if d not in q]
        q += extra[:max(0, STYLE_PER_CAT - have)]
    if pref0: q += [f"{pref0} jeans", f"{pref0} trousers"]     # stated direction applies to bottoms too, always searched
    # stated direction (taste.direction): "slim" + the garments he likes most
    pref = (((payload.get("direction") or {}).get("silhouettes") or {}).get("prefer") or [])[:1]
    garments = [g for g in ("leather jacket", "jeans", "trousers", "bomber jacket", "knit", "shirt") if any(g.split()[0] in k for k in q)][:4]
    for p_ in pref:
        for g in garments: q.append(f"{p_} {g}")
    return list(dict.fromkeys(q))
def style_lane(taste_rows, requester=None):
    from datetime import datetime, timezone, timedelta
    since = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
    st, sr = sb("GET", f"/rest/v1/signals?select=user_id&created_at=gte.{urllib.parse.quote(since)}&limit=20000")
    active = {r["user_id"] for r in sr} if st == 200 and isinstance(sr, list) else set()
    targets = [t for t in taste_rows if (t.get("user_id") == requester if requester else t.get("user_id") in active)]
    out = []
    for t in targets:
        p = t.get("payload") or {}; uid = t["user_id"]
        g = norm(p.get("gender")) or "men"; sz = p.get("sizes") or {}
        toks = set()
        for k in ("tops", "outerwear", "waist", "shoes"): toks |= {norm(x) for x in (sz.get(k) or [])}
        for ex in (sz.get("exceptions") or []): toks |= {norm(x) for x in (ex.get("add") or [])}
        if not toks: continue
        avoid = {norm(b) for b in ((p.get("brands") or {}).get("avoid") or [])}
        facet = [["size:" + x for x in sorted(toks)], ["condition:is_new", "condition:is_gently_used"],
                 ["department:" + ("womenswear" if g == "women" else "menswear")]]
        qs = style_queries(uid, p)
        # stated interests (taste.direction.interests): their own searches, each hit held to the
        # interest's own quality bar (interests.py). Bare garment searches make room for them.
        ints = (p.get("direction") or {}).get("interests") or {}
        tee_q = interests.tee_queries(ints.get("band_tees")) if ints.get("band_tees") else []
        arch_q = interests.archive_queries(None) if "archive" in ints else []
        houses_ = interests.houses_for(p) if arch_q else []
        pants_q = [q_ for q_ in ((ints.get("pants") or {}).get("searches") or []) if q_]     # the cuts and fabrics they named, bottoms only
        if tee_q or arch_q: qs = [q_ for q_ in qs if q_ not in _BARE_Q]
        qs = list(dict.fromkeys(tee_q + arch_q + pants_q + qs))
        rxc = {c: _size_re({norm(x) for x in (v or []) if x}) for c, v in (("tops", sz.get("tops")), ("outerwear", sz.get("outerwear") or sz.get("tops")),
               ("bottoms", sz.get("waist")), ("footwear", sz.get("shoes")))}
        def fits_(cat, size):                               # this user's own per-category sizes, not the union
            x = rxc.get(cat); s_ = norm(size)
            if cat == "accessories": return True
            return bool(x and s_ and x.search(s_))
        seen_, mine = set(), []
        per_q = []
        for q in qs:
            r = grailed_algolia(facet, page=0, hpp=100, query=q)
            hits = []
            for h in (r.get("hits") or []):
                if h.get("sold"): continue
                dn = h.get("designer_names") or ((h.get("designers") or [{}])[0] or {}).get("name") or ""
                if not dn or any(a and a in norm(dn) for a in avoid): continue
                cond = {"is_new": "new", "is_gently_used": "gently used"}.get(norm(h.get("condition")))
                if not cond: continue
                iid = str(h.get("id") or h.get("objectID") or "")
                if iid in seen_: continue
                seen_.add(iid); title = h.get("title", "") or ""; gcat = h.get("category")
                if not fits_(gcat if gcat in ALLOWED_CATS else infer_cat(title), h.get("size", "")): continue
                if interests.knockoff_listing(title, dn): continue
                if q in pants_q and (gcat if gcat in ALLOWED_CATS else infer_cat(title)) != "bottoms": continue
                if q in tee_q and not interests.tee_tag(title, dn, h.get("price"), gcat if gcat in ALLOWED_CATS else infer_cat(title)): continue
                if q in arch_q and not interests.archive_tag(title, dn, houses_, styles=h.get("styles")): continue
                hits.append({"url": "https://www.grailed.com/listings/" + iid, "id": iid, "platform": "grailed", "brand": dn, "title": title,
                             "category": (gcat if gcat in ALLOWED_CATS else infer_cat(title)), "price": h.get("price"),
                             "size": h.get("size", ""), "condition": cond, "gender": g, "_tag": "discovery:" + uid[:8],
                             "image": ((h.get("cover_photo") or {}).get("url") or "").split("?")[0]})
            per_q.append(hits)
        while any(per_q):                                   # interleave queries so no single search dominates
            for hl in per_q:
                if hl: mine.append(hl.pop(0))
        print(f"  style lane {uid[:8]}: {len(qs)} searches {qs[:8]}{'...' if len(qs) > 8 else ''} -> {len(mine)} listings")
        out += mine
    return out

if __name__ == "__main__":
    main()
