#!/usr/bin/env python3
# Rebuild every user's feed from the shared catalog + their taste + their signals.
# Runs the SAME adj_score as the local build_feed.py (byte-for-byte: +0.30 loved-pin,
# NO brand penalty, style-tag +/-, soft price ceiling). Writes each user's feeds row
# and folds lasting patterns back into their taste. Config from env (Actions) or .env.
import os, sys, re, json, urllib.request, urllib.error, time as _time
from collections import Counter
from datetime import date, datetime, timezone, timedelta
import taste_model, interests
try:
    import clip_rank                 # image-similarity ranker (needs numpy); absent -> attribute model only
except Exception:
    clip_rank = None

ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
STAGE2_MAX_FRESH = 400   # ACTIVE users: this many fresh vision verdicts per rebuild (~$1.30 cap), head of the feed first
HEAD_VISION = 300        # vision re-ranks only the top of the feed (audit 2026-10-14: applied everywhere it LOWERED held-out AUC 0.672 -> 0.638; head only 0.674)
ACTIVE_DAYS = 14         # tapped within this window -> active. Dormant users get NO fresh vision calls (71% of the weekly vision bill went to feeds nobody opened); cached verdicts still apply
GEM_SHARE = 0.05         # outside-wall gems fill at most this share of the in-wall live feed (they were 17% of Charles's feed vs 5% of his likes)
PERCAT_MIN = 60          # per-category taste models need this many labeled rows (blended 50/50 with the global fit: tops AUC 0.57 -> 0.63)
TRAY_PCT = 0.5           # per category, live cards below this percentile of stage-1 fold into the "more" tray
TRAY_MIN = 20            # a category needs this many live cards before it gets a tray at all
BRAND_CAP = 0.15         # one brand may fill at most this share of a section's visible cards; the rest fold into the tray
BRAND_CAP_MIN = 3        # ...but never fewer than this many
ATTR_BACKFILL = 300      # active users: attr-less pieces in their pool attributed per rebuild (lazy attrs catch-up)
TRAY_KEEP = 8            # a section with cards never shows fewer than this many (the fold yields first)
TRAY_MAX_AGE = 14        # folded pieces older than this many days retire from the feed
SHELF_DAYS = 2           # a search shelf survives this many days of nightly rebuilds (or until the next search)
SHELF_MIN = 3            # a shelf with fewer live pieces than this is done and disappears
UPLOAD_MULT = 3          # wardrobe uploads count this many times their bucket weight (receipts/rotation 3, grails 2, looks 1), capped at the user's tap count
INTEREST_NUDGE = {"band-tee": 0.06, "rap-tee": 0.06, "tech-tee": 0.06, "gaming-tee": 0.06, "archive": 0.04, "pre-archive": 0.02}   # stated interests (taste.direction.interests): tees move about a decile, archive less (it tags 9% of tops and bottoms; his like rate on it is 27% vs 23%)
INTEREST_SHARE = 0.4     # stated-interest cards (archive, vintage tees) fill at most this share of a section's head; the rest is current pieces
DIR_NUDGE = 0.06         # taste.direction: a stated preference moves a card about one decile up or down (Charles 2026-10-15: slim in, oversized/boxy out)
FEED_MAX = int(os.environ.get("FEED_MAX", "6000"))   # un-acted cards stored per user, best first. Accounts with no sizes or
                         # brands used to store ~39k; those writes 521'd the API every night and took the database down 2026-12-12
NEARDUP_COS = 0.97        # same-photo collapse threshold (see assembly 1a)
CLIP_MIN_ROWS = 300      # image model needs this many embedded rated pieces (and 30 likes) before it ranks a user
CLIP_ON = os.environ.get("CLIP", "1").strip() != "0"   # kill switch
# 2026-12-10: keyword-stuffed "<house> style" listings. One Grailed seller ("zx ...", "otl ...") posts the
# same cheap PU jacket dozens of times, each title naming two or more houses + "style" under a generic
# brand. Not the house, not resale: never shown. Needs ALL of: the word "style", 2+ house names, and a
# generic listing brand, so a real "Rick Owens" listing or a "Prada style" one-off from a named brand passes.
KNOCKOFF_HOUSES = ["louis vuitton", "louisvuitton", "alyx", "balenciaga", "rick owens", "rickowens", "prada", "junya",
    "junyawatanabe", "undercover", "number nine", "numbernine", "raf simons", "rafsimons", "helmut lang", "helmutlang",
    "margiela", "marni", "vetements", "acne", "our legacy", "ourlegacy", "chrome hearts", "saint laurent", "dior",
    "gucci", "givenchy", "celine", "bottega", "enfants riches", "erd", "thugclub", "kapital", "martine rose", "hermes",
    "supreme", "stussy", "vlone", "offwhite", "off white", "vale", "bape", "palace", "fear of god", "gallery dept", "sp5der", "amiri", "hellstar"]
_KO_RX = re.compile(r"\b(?:" + "|".join(re.escape(h) for h in KNOCKOFF_HOUSES) + r")\b", re.I)
_GENERIC_BRANDS = {"vintage", "other", "japanese brand", "streetwear", "designer", "", "none", "unbranded", "custom"}
def knockoff(it):
    t = it.get("title") or ""
    if not re.search(r"\bstyle\b", t, re.I): return False
    if (it.get("brand") or "").strip().lower() not in _GENERIC_BRANDS: return False
    return len({m.group(0).lower().replace(" ", "") for m in _KO_RX.finditer(t)}) >= 2
DRY_RUN = bool(os.environ.get("DRY_RUN", "").strip())   # build + print, write nothing (local verification)
_KIDS = re.compile(r"\b(?:boys|girls)['’](?=\s)|\bkids?\b|\btoddler\b|\binfant\b|\byouth\b(?= ?(?:size|xs|s|m|l|xl)\b)|\bboys'? (?:size|swim|tee|hoodie|jacket|pants|shorts)\b|\bgirls'? (?:size|swim|dress|t-?shirt|tee)\b", re.I)
_JKT  = re.compile(r"\b(?:track|coach|bomber|denim|leather|puffer|shirt|work|chore|trucker|varsity|harrington) jackets?\b|\bwindbreaker\b|\banorak\b", re.I)
MATURE_TAPS = 300        # above this, the user's own fitted weights carry; below, prior + vision carry more
CLEAR_WEIGHT = 0.5       # a feed clear trains as half a pass (some clears are about size, not style)
STEAL_RATIO = 0.6        # priced at or under this share of the brand+category median = a steal
PRIOR = taste_model.load_prior()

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
URL = os.environ["SUPABASE_URL"].rstrip("/"); SECRET = os.environ["SUPABASE_SECRET_KEY"]
TODAY = date.today().isoformat()
NOW = datetime.now(timezone.utc).isoformat()

def api(method, path, body=None, extra=None):
    data = json.dumps(body).encode() if body is not None else None
    h = {"apikey": SECRET, "Authorization": "Bearer " + SECRET, "Content-Type": "application/json"}
    if extra: h.update(extra)
    r = urllib.request.Request(URL + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=120) as resp:
            raw = resp.read().decode(); return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try: return e.code, json.loads(raw)
        except Exception: return e.code, raw
    except (urllib.error.URLError, OSError) as e:          # dropped connection / timeout: same retry path as a 52x
        return 0, str(e)[:200]

def api_raw(method, path):
    """Binary GET (storage downloads)."""
    r = urllib.request.Request(URL + path, headers={"apikey": SECRET, "Authorization": "Bearer " + SECRET}, method=method)
    try:
        with urllib.request.urlopen(r, timeout=60) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception:
        return 0, None

_PK = {"catalog": "url", "signals": "url", "user_scores": "url", "taste": "user_id", "feeds": "user_id"}  # stable paging: Range windows without ORDER BY overlap/skip rows as the heap changes (2026-09-23 incident)
def fetch_all(table, select, extra_qs=""):
    rows = []; start = 0; step = 1000; tries = 0
    while True:
        st, part = api("GET", f"/rest/v1/{table}?select={select}{extra_qs}&order={_PK.get(table, 'url')}", None,
                       {"Range-Unit": "items", "Range": f"{start}-{start+step-1}"})
        if st not in (200, 206) or not isinstance(part, list):
            if tries < 3 and (st == 0 or st >= 500):          # transient (Supabase 52x outage 2026-09-23 killed a run mid-way)
                tries += 1; print(f"  fetch {table} {st} — retry {tries}"); _time.sleep(5 * 2 ** tries); continue
            print("fetch fail", table, st, str(part)[:200]); sys.exit(1)
        tries = 0
        rows += part
        if len(part) < step: break
        start += step
    return rows

def norm(s): return (s or "").strip().lower()

_SKIP = {"new","gently used","in-size","in size","value","grail","#1 brand","loved brand","deck","unrated","sold",
         "your basics brand","grailed","ssense","the realreal","therealreal",
         "xs","s","m","l","xl","xxl","xxxl","os"}
def is_style(t):
    t = norm(t)
    if not t or t in _SKIP: return False
    if re.search(r"size|waist|^us \d|^eu \d|^it \d|^uk \d", t): return False
    if t.startswith("discovery:"): return False
    return True

_ALL_SECTIONS = {
    "outerwear":  ("outerwear","leather, denim, shearling and tech, ranked"),
    "bottoms":    ("bottoms","in-size only, leather and wide-leg lead"),
    "tops":       ("tops + knits","tees, hoodies, knits, shirts"),
    "dresses":    ("dresses","in-size only, ranked to your eye"),
    "skirts":     ("skirts","in-size only, ranked to your eye"),
    "footwear":   ("footwear","in-size only, ranked to your eye"),
    "accessories":("accessories","belts in your size, plus one-size pieces — from accessories scans"),
}
# no seasonal logic anywhere (Charles 2026-09-03 / 2026-10-14: all-season shopper). Sections are
# ordered by where THIS user's likes actually land (expected likes = live cards x their like-rate
# in that category); users without history get the default order.
_DEFAULT_ORDER = ["outerwear","tops","bottoms","dresses","skirts","footwear","accessories"]
def sections_for(gender, order=None):
    # dresses/skirts only for women; men keep the original set
    keys = [k for k in (order or _DEFAULT_ORDER) if k in _ALL_SECTIONS]
    if gender != "women": keys = [k for k in keys if k not in ("dresses","skirts")]
    for k in _DEFAULT_ORDER:                      # anything the caller left out keeps its default slot
        if k not in keys and (gender == "women" or k not in ("dresses","skirts")): keys.append(k)
    return [(k,) + _ALL_SECTIONS[k] for k in keys]
_HEAVY = re.compile(r"shearling|puffer|parka|\bdown\b|\bfur\b|overcoat|heavy ?wool|fleece|quilted", re.I)
_LIGHT = re.compile(r"\blight|windbreaker|coach|track|nylon|denim jacket|shirt jacket|overshirt|\bvest\b|mesh|linen|short ?sleeve|\btank\b|\btee\b", re.I)

GATE_MIN_TAPS  = 15    # a brand-x-category combo needs this many decisions before it can be gated
GATE_MAX_RATE  = 0.10  # smoothed like-rate below this -> gated lane
GATE_VISION    = 0.70  # gated items need at least this vision score to reach the feed
GEM_OVERRIDE   = 0.85  # anything scoring this high always shows, from any brand
PRIOR_TAPS     = 8     # bayesian smoothing anchor so small samples don't over-trigger

def build_for_user(uid, taste, catalog):
    sigs = fetch_all("signals", "url,action,brand,category,reasons,price,created_at", f"&user_id=eq.{uid}")
    since = (datetime.now(timezone.utc) - timedelta(days=ACTIVE_DAYS)).isoformat()
    active_user = any((x.get("created_at") or "") >= since for x in sigs)     # tapped recently -> gets fresh AI spend
    # stated direction (taste.direction): what the user TOLD us, which beats what old photos or old
    # taps imply. Silhouettes they prefer get a nudge up, ones they've moved on from a nudge down,
    # and wardrobe photos of de-prioritized cuts lose their extra weight in the fit.
    _dir = (taste.get("direction") or {}).get("silhouettes") or {}
    prefer_sil = {norm(x) for x in (_dir.get("prefer") or []) if x}
    my_interests = (taste.get("direction") or {}).get("interests") or {}
    pants_sil = {norm(x) for x in ((my_interests.get("pants") or {}).get("silhouettes") or []) if x}   # stated pants cuts: applies to bottoms only
    my_houses = interests.houses_for(taste) if my_interests else []
    _itag_memo = {}
    def itag(row):
        """band-tee / rap-tee / tech-tee / gaming-tee / archive / pre-archive for this user, or None."""
        if not my_interests: return None
        k = (row.get("url"), bool(row.get("attrs")))
        if k not in _itag_memo: _itag_memo[k] = interests.tag_for(row, my_interests, my_houses)
        return _itag_memo[k]
    depri_sil = {norm(x) for x in (_dir.get("deprioritize") or []) if x}
    def _sil(a):
        v = taste_model._norm_one((a or {}).get("silhouette")); return norm(v) if v else ""
    liked_ids, passed_ids, carted_ids = set(), set(), set()
    liked_brands, passed_brands = Counter(), Counter()
    liked_tags, passed_tags = Counter(), Counter()
    passed_prices = []
    bc_stat = {}                                  # (brand, category) -> [liked, taps]
    for x in sigs:
        key = (norm(x.get("brand")), norm(x.get("category")))
        st = bc_stat.setdefault(key, [0, 0]); st[1] += 1
        if x["action"] == "liked":
            st[0] += 1
            liked_ids.add(x["url"]); liked_brands[norm(x.get("brand"))] += 1
            for r in x.get("reasons") or []: liked_tags[norm(r)] += 1
        elif x["action"] == "carted":
            # cart = real purchase candidate: strongest positive signal (double a love's weight)
            st[0] += 1
            carted_ids.add(x["url"]); liked_brands[norm(x.get("brand"))] += 2
            for r in x.get("reasons") or []: liked_tags[norm(r)] += 2
        else:
            passed_ids.add(x["url"]); passed_brands[norm(x.get("brand"))] += 1
            for r in x.get("reasons") or []: passed_tags[norm(r)] += 1
            if isinstance(x.get("price"), (int, float)): passed_prices.append(x["price"])
    soft = None
    if len(passed_prices) >= 4:
        passed_prices.sort(); soft = passed_prices[len(passed_prices)//4]
    dismissed = set((taste.get("signals", {}) or {}).get("dismissedUrls") or [])   # feed clears

    # ---- taste lanes: gate brand-x-category combos the signals say he passes on, never whole brands.
    # Recomputed from live signals every build, so a gated combo reopens by itself once he loves from it.
    base_rate = len(liked_ids) / max(1, len(sigs)) if sigs else 0.25
    def smoothed(l, n): return (l + PRIOR_TAPS * base_rate) / (n + PRIOR_TAPS)
    # fixed gate rate: a relative one (half the user's base rate, 12% for Charles) gated 17 lanes
    # and starved the feed to 72 cards in the 2026-10-14 dry run. Lanes just above the line (Nike
    # at 10.2%) are contained by the brand cap and the tray instead.
    gate_rate = GATE_MAX_RATE
    gated = {k for k, (l, n) in bc_stat.items() if n >= GATE_MIN_TAPS and smoothed(l, n) < gate_rate}
    # brand-overall deep gate -> the conductor samples these weekly on the PAID sources (grailed stays daily/free)
    b_stat = {}
    for (b, _), (l, n) in bc_stat.items():
        st = b_stat.setdefault(b, [0, 0]); st[0] += l; st[1] += n
    deep_gated = sorted(b for b, (l, n) in b_stat.items() if b and n >= GATE_MIN_TAPS and smoothed(l, n) < gate_rate)

    # ---- the archive: digest any new wardrobe uploads RIGHT NOW, so they shape this very build.
    # Photos -> attributes -> synthetic positive taps (receipts/rotation 3x, grails 2x, looks 1x)
    # "looks" = full outfits, multi-piece: weak in the item-level fit (noisy), strong in the brief.
    # -> and a rubric addendum for stage-2. No overnight wait: the next scan is the trigger. ----
    UPLOAD_W = {"receipts": 3, "rotation": 3, "grails": 2, "looks": 1}
    up_store = (taste.setdefault("uploads", {"digested": []}))
    seen_paths = {u["path"] for u in up_store["digested"]}
    new_uploads = []
    if ANTHROPIC_KEY:
        try:
            st_l, listing = api("POST", "/storage/v1/object/list/wardrobe",
                                {"prefix": uid, "limit": 500, "sortBy": {"column": "created_at", "order": "asc"}})
            names = []
            if st_l == 200 and isinstance(listing, list):
                # top level lists the bucket folders; walk each
                for folder in ("receipts", "grails", "looks", "rotation"):
                    st_f, objs = api("POST", "/storage/v1/object/list/wardrobe",
                                     {"prefix": f"{uid}/{folder}", "limit": 200})
                    if st_f == 200 and isinstance(objs, list):
                        names += [f"{uid}/{folder}/" + o["name"] for o in objs if o.get("name") and not o["name"].startswith(".")]
            todo = [n for n in names if n not in seen_paths][:60]    # cost cap per rebuild
            for path in todo:
                st_d, raw = api_raw("GET", "/storage/v1/object/wardrobe/" + urllib.parse.quote(path))
                if st_d != 200 or not raw: continue
                import base64
                attrs = taste_model.extract_attrs(ANTHROPIC_KEY, None, image_b64=base64.b64encode(raw).decode())
                if attrs is None: continue
                bucket = path.split("/")[1] if "/" in path else "rotation"
                new_uploads.append({"path": path, "bucket": bucket, "attrs": attrs})
            if new_uploads:
                up_store["digested"] += new_uploads
                print(f"  archive: digested {len(new_uploads)} new upload(s) into the model")
                by_bucket = {}
                for u in up_store["digested"]:
                    by_bucket.setdefault(u["bucket"], []).append(u["attrs"])
                addendum = taste_model.make_brief_addendum(ANTHROPIC_KEY, by_bucket)
                if addendum:
                    vb0 = taste.get("visualBrief")
                    if isinstance(vb0, dict):
                        base_txt = vb0.get("brief") or ""
                        vb0["brief"] = (base_txt.split("\n\n[ ARCHIVE ]")[0] + "\n\n[ ARCHIVE ]\n" + addendum).strip()
                        vb0["archiveAt"] = NOW
                    else:
                        taste["visualBrief"] = {"brief": (str(vb0).split("\n\n[ ARCHIVE ]")[0] + "\n\n[ ARCHIVE ]\n" + addendum).strip()
                                                if vb0 else "[ ARCHIVE ]\n" + addendum, "archiveAt": NOW}
        except Exception as e:
            print("  archive digest failed (continuing):", e)

    # ---- brief from taps: users who never upload still deserve stage-2 vision quality.
    # If no rubric exists (or their loves doubled since we last wrote one), synthesize it from
    # the attributes of what they LOVED/CARTED — the taps are the closet they haven't photographed.
    cat_by_url = {c["url"]: c for c in catalog}
    if ANTHROPIC_KEY:
        try:
            vb_cur = taste.get("visualBrief")
            has_brief = bool((vb_cur.get("brief") if isinstance(vb_cur, dict) else vb_cur) or "")
            loved_attrs = [cat_by_url[x["url"]]["attrs"] for x in sigs
                           if x["action"] in ("liked", "carted") and cat_by_url.get(x["url"], {}).get("attrs")]
            carted_attrs = [cat_by_url[x["url"]]["attrs"] for x in sigs
                            if x["action"] == "carted" and cat_by_url.get(x["url"], {}).get("attrs")]
            synth_at = (taste.get("meta") or {}).get("briefFromTapsN", 0)
            if len(loved_attrs) >= 10 and (not has_brief or (synth_at and len(loved_attrs) >= 2 * synth_at)):
                tap_brief = taste_model.make_brief_addendum(ANTHROPIC_KEY, {
                    "grails": carted_attrs[:20],                       # carted = strongest tapped intent
                    "receipts": [], "rotation": [],
                    "looks": loved_attrs[-40:],                        # newest loves = current direction
                })
                if tap_brief:
                    if isinstance(vb_cur, dict) and has_brief:
                        vb_cur["brief"] = (vb_cur.get("brief","").split("\n\n[ FROM YOUR TAPS ]")[0]
                                           + "\n\n[ FROM YOUR TAPS ]\n" + tap_brief).strip()
                    else:
                        taste["visualBrief"] = {"brief": "[ FROM YOUR TAPS ]\n" + tap_brief, "source": "taps"}
                    (taste.setdefault("meta", {}))["briefFromTapsN"] = len(loved_attrs)
                    print(f"  brief synthesized from {len(loved_attrs)} loved taps — stage-2 unlocked")
        except Exception as e:
            print("  brief-from-taps failed (continuing):", e)

    # ---- stage 1: fit THIS user's taste weights over the shared item attributes ----
    ugender = norm(taste.get("gender")) or "men"
    labeled = []
    for x in sigs:
        c0 = cat_by_url.get(x["url"])
        if c0 and c0.get("attrs"):
            # signal hygiene: a pass on a wrong-gender / wrong-department item was about the ITEM,
            # not the style — it must not teach the style model (audit 2026-09-03: 4% of passes)
            if x["action"] not in ("liked", "carted") and (
                (norm(c0.get("gender")) or "men") != ugender
                or (ugender == "men" and c0.get("category") in ("dresses", "skirts"))):
                continue
            if "deck" in (x.get("reasons") or []):
                # onboarding deck hid brand + price — those features would learn noise
                c0 = dict(c0); c0["price"] = None; c0["brand"] = ""
            labeled.append((1 if x["action"] in ("liked", "carted") else 0, c0))
    n_taps = len(labeled)
    # feed clears train as dislikes at CLEAR_WEIGHT (Charles 2026-09-22: "consider everything
    # disliked", tempered by "some clears are about size"). Style weights only — never brand
    # rates, so clearing a whole feed of Prada can't read as a penalty on Prada.
    acted = liked_ids | carted_ids | passed_ids
    n_clears = 0
    blind = set((taste.get("signals", {}) or {}).get("clearedUnseen") or [])     # "clear all" on cards never on screen: hidden, but no opinion
    for u in dismissed:
        if u in acted or u in blind: continue
        c0 = cat_by_url.get(u)
        if not (c0 and c0.get("attrs")): continue
        if (itag(c0) or "").endswith("-tee"): continue        # a tee he has since said he hunts for: an old bulk clear is not a dislike
        if (norm(c0.get("gender")) or "men") != ugender or (ugender == "men" and c0.get("category") in ("dresses", "skirts")):
            continue
        labeled.append((0, c0, CLEAR_WEIGHT)); n_clears += 1
    # archive uploads join the fit as weighted positives (what you own outweighs what you tap).
    # Backtest 2026-10-15 on Charles's 7 cloud uploads: at the old weights they were 0.1% of the
    # training mass (AUC 0.683); tripled, and present in the per-category fits too, AUC 0.711 and
    # 15 of 74 held-out likes in a 300-card feed (was 12). The multiplier backs off so uploads can
    # never outweigh a user's own taps.
    raw_w = sum(UPLOAD_W.get(u["bucket"], 1) for u in up_store["digested"])
    mult = UPLOAD_MULT if raw_w * UPLOAD_MULT <= max(n_taps, 40) else max(1.0, max(n_taps, 40) / max(raw_w, 1))
    n_upload_rows = 0
    for u in up_store["digested"]:
        row = {"attrs": u["attrs"], "brand": "", "price": None, "category": None, "url": "upload:" + u["path"]}
        m = 1.0 if _sil(u["attrs"]) in depri_sil else mult          # a photo of a cut they've moved on from counts once, not three times
        for _ in range(int(round(UPLOAD_W.get(u["bucket"], 1) * m))):
            labeled.append((1, row)); n_upload_rows += 1
    # prior-anchored fit: works at ANY history size — pure house-prior at 0 taps, personal as they grow
    weights, pairs = taste_model.fit_user_weights(labeled, prior=PRIOR)
    brate = taste_model.brand_rates(pairs) if pairs else (lambda b: 0.25)
    young = n_taps < MATURE_TAPS
    n_eff = n_taps + CLEAR_WEIGHT * n_clears + (len(labeled) - n_taps - n_clears)
    lam = n_eff / (n_eff + 150)
    # per-category models (audit 2026-10-14): one global fit can't tell his tops apart (held-out
    # AUC 0.57 on tops, 62% of the feed). A fit on each category's own rows, blended 50/50 with
    # the global, lifted tops to 0.63 and outerwear 0.62 -> 0.65 on the same held-out taps.
    w_cat, brate_cat = {}, {}
    for k in ("outerwear", "tops", "bottoms", "footwear", "dresses", "skirts"):
        # wardrobe uploads carry no category: what he owns speaks to every category's fit
        rows_k = [t for t in labeled if t[1].get("category") == k or str(t[1].get("url", "")).startswith("upload:")]
        if len(rows_k) >= PERCAT_MIN:
            wk, pk = taste_model.fit_user_weights(rows_k, prior=PRIOR)
            w_cat[k] = wk; brate_cat[k] = taste_model.brand_rates(pk) if pk else brate
    print(f"  stage-1 weights: {n_taps} taps + {n_clears} clears@{CLEAR_WEIGHT} + {n_upload_rows} wardrobe rows ({len(up_store['digested'])} uploads x{mult:.1f}), lambda {lam:.2f} personal ({'young' if young else 'mature'} model, {len(weights)} features) | per-category models: {sorted(w_cat)}"
          + (f" | direction: prefer {sorted(prefer_sil)}, de-prioritize {sorted(depri_sil)}" if (prefer_sil or depri_sil) else ""))

    def stage1(it):
        a = it.get("attrs")
        if not (weights and a): return None
        s = taste_model.predict(weights, taste_model.featurize(a, it.get("brand"), it.get("price"), it.get("category"), brate(it.get("brand"))))
        wk = w_cat.get(it.get("category"))
        if wk:
            fk = taste_model.featurize(a, it.get("brand"), it.get("price"), it.get("category"), brate_cat[it.get("category")](it.get("brand")))
            s = 0.5 * s + 0.5 * taste_model.predict(wk, fk)
        return s

    # like-rate per category from this user's own taps (smoothed): drives the section order and
    # the picks split. Charles 2026-10-14: bottoms 100% / outerwear 87% / tops 18% / footwear 30%,
    # while tops were 62% of the feed and 22 of the 40 picks.
    cat_tap = {}
    for x in sigs:
        k = norm(x.get("category")); st = cat_tap.setdefault(k, [0, 0]); st[1] += 1
        if x["action"] in ("liked", "carted"): st[0] += 1
    base_like = (sum(l for l, _ in cat_tap.values()) / max(1, sum(n for _, n in cat_tap.values()))) if cat_tap else 0.25
    def cat_rate(k):
        l, n = cat_tap.get(k, (0, 0)); return (l + 20 * base_like) / (n + 20)

    def adj(it):
        # taste only (audit 2026-10-14): the style-tag boosts, the soft price ceiling and the flat
        # loved-brand bonus are gone. Together they were net-neutral on held-out taps (AUC 0.655 ->
        # 0.653); the bonus alone, kept without the tag penalties, let the brand with the biggest
        # supply (Nike, 8% like-rate) crowd every section in the dry run. Brand identity already
        # lives inside the model as a smoothed like-rate. Acted pins stay (liked/carted sections).
        s1 = it.get("_s1")
        s = s1 if s1 is not None else float(it.get("base_score") or 0)
        url = it["url"]
        if url in carted_ids: s += 0.45
        elif url in liked_ids: s += 0.30
        if prefer_sil or depri_sil:
            sv = _sil(it.get("attrs"))
            if sv in prefer_sil: s += DIR_NUDGE
            elif sv in depri_sil: s -= DIR_NUDGE
        if pants_sil and it.get("category") == "bottoms" and _sil(it.get("attrs")) in pants_sil and _sil(it.get("attrs")) not in prefer_sil:
            s += DIR_NUDGE
        s += INTEREST_NUDGE.get(itag(it), 0)
        return round(s, 4)

    # THE hard promise: nothing that doesn't fit THIS user ever reaches their feed. Sizes are data
    # (taste.payload.sizes) — the shared catalog holds the union of everyone's sizes; this filter
    # cuts it down to one body. Users without sizes yet (mid-onboarding) see everything.
    ugender = norm(taste.get("gender")) or "men"          # a men user never sees women's pieces, and vice-versa
    usz = (taste.get("sizes") or {})
    def _rx(tokens):
        toks = sorted({norm(t) for t in tokens if t}, key=len, reverse=True)
        return re.compile(r"\b(" + "|".join(re.escape(t) for t in toks) + r")\b") if toks else None
    rx_tops, rx_waist = _rx(usz.get("tops") or []), _rx(usz.get("waist") or [])
    rx_outer = _rx(usz.get("outerwear") or usz.get("tops") or [])   # jackets size separately; blank = same as tops
    rx_shoes = _rx(usz.get("shoes") or [])
    rx_dress = _rx(usz.get("dresses") or usz.get("tops") or [])   # women: dress sizes; falls back to tops
    exc = [(norm(e.get("brand","")), e.get("category",""), _rx(e.get("add") or []))
           for e in (usz.get("exceptions") or [])]
    def fits_user(it):
        if not usz: return True                            # no sizes on file -> no per-user cut
        cat = it.get("category"); s = norm(it.get("size") or "")
        if cat == "accessories":
            if not s or "one size" in s or s in ("os", "o/s"): return True
            belt = _rx((usz.get("waist") or []) + ["90", "95"])
            return bool(belt and belt.search(s))
        if not s: return False
        for b, c, rx in exc:                               # brand quirks (balenciaga 46 etc.)
            if rx and c == cat and b in norm(it.get("brand") or "") and rx.search(s): return True
        if cat == "footwear": return bool(rx_shoes and rx_shoes.search(s))
        if cat in ("bottoms", "skirts"): return bool(rx_waist and rx_waist.search(s))
        if cat == "dresses":  return bool((rx_dress and rx_dress.search(s)) or (rx_tops and rx_tops.search(s)))
        if cat == "outerwear": return bool(rx_outer and rx_outer.search(s))
        return bool(rx_tops and rx_tops.search(s))         # tops

    # cleared listings stay hidden (set above; they also train at CLEAR_WEIGHT). Beyond the exact
    # listing: the same piece in the same size — cleared or passed — never re-surfaces through
    # another listing. A different size or color is a different listing and still comes through.
    def _fam(row):
        return (norm(row.get("brand")), norm(row.get("title")), norm(row.get("sz")) or norm(row.get("size")))
    blocked_fam = set()
    # Not on The RealReal (2026-12-14): its titles are generic ("Straight-Leg Jeans" is 2,178 different
    # men's listings), so one cleared pair hid every other pair from that house in that size. 2,398
    # pieces in his size that he had never been shown were hidden this way. Each TRR listing is one
    # physical piece with its own url, so there is no relist to guard against there.
    for u in dismissed | passed_ids:
        r0 = cat_by_url.get(u)
        if r0 and r0.get("platform") != "therealreal": blocked_fam.add(_fam(r0))
    n_family = 0
    n_sold = 0

    items = []
    n_size_retired = 0
    for c in catalog:
        it = dict(c); url = it["url"]
        it["isCarted"] = url in carted_ids
        it["isArchived"] = url in passed_ids
        it["isLiked"] = url in liked_ids or it["isCarted"]      # carted counts as acted/loved
        if not it["isArchived"] and not it["isLiked"] and url in dismissed:
            continue
        if not it["isArchived"] and not it["isLiked"] and it.get("platform") != "therealreal" and _fam(it) in blocked_fam:
            n_family += 1
            continue
        if not it["isArchived"] and not it["isLiked"] and "sold" in (it.get("reasons") or []):
            n_sold += 1                                    # marked sold on TRR — never live again
            continue
        ig = norm(it.get("gender")) or "men"
        if not it["isArchived"] and not it["isLiked"] and ig != "unisex" and ig != ugender:
            continue                                       # wrong gender for this user — never surface it
        if not it["isArchived"] and not it["isLiked"] and not fits_user(it):
            n_size_retired += 1
            continue
        if not it["isArchived"] and not it["isLiked"]:
            ttl = it.get("title") or ""
            if _KIDS.search(ttl): continue                 # children's pieces already in the catalog
            if it.get("category") == "tops" and _JKT.search(ttl): it["category"] = "outerwear"   # sources file track/coach jackets under tops
        it["_s1"] = stage1(it)
        it["score"] = adj(it); it["firstSeen"] = it.get("first_seen")
        items.append(it)

    # lazy attrs (audit 2026-10-14): the nightly only attributes what an ACTIVE user could see.
    # A returning user's pool may hold attr-less pieces — attribute them here, best base_score
    # first, bounded per rebuild, and share the attrs with everyone else's build tonight.
    n_backfill = 0
    if ANTHROPIC_KEY and active_user and not DRY_RUN:
        todo_a = sorted([it for it in items if not it["isArchived"] and not it["isLiked"] and not it.get("attrs")],
                        key=lambda x: -float(x.get("base_score") or 0))[:ATTR_BACKFILL]
        if todo_a:
            from concurrent.futures import ThreadPoolExecutor
            def _bf(it):
                a = taste_model.extract_attrs(ANTHROPIC_KEY, it.get("image"), it.get("title") or "")
                if a is None:
                    a = taste_model.extract_attrs(ANTHROPIC_KEY, it.get("image"), it.get("title") or "")   # one retry
                if a is not None:
                    it["attrs"] = a
                    if it["url"] in cat_by_url: cat_by_url[it["url"]]["attrs"] = a
                    api("PATCH", "/rest/v1/catalog?url=eq." + urllib.parse.quote(it["url"], safe=""), {"attrs": a}, {"Prefer": "return=minimal"})
                    it["_s1"] = stage1(it); it["score"] = adj(it)
            with ThreadPoolExecutor(max_workers=12) as ex:
                list(ex.map(_bf, todo_a))
            n_backfill = sum(1 for it in todo_a if it.get("attrs"))
            print(f"  lazy attrs: backfilled {n_backfill} of {len(todo_a)} attr-less pieces in this user's pool")

    # ---- image-similarity ranker (2026-11-13): where a piece has a CLIP fingerprint and the user has
    # enough embedded history, stage-1 becomes the image model's probability. Everything downstream
    # (gates, gems, tray, picks, direction nudge, vision on the head) keeps working on that score.
    n_clip = 0; clip_note = "off"; emb = {}
    if clip_rank is not None and CLIP_ON:
        try:
            lab_urls = {}
            for t in labeled:
                u = (t[1] or {}).get("url") or ""
                if u and not u.startswith("upload:"): lab_urls[u] = (t[0], t[2] if len(t) > 2 else 1.0)
            live_urls = [it["url"] for it in items if not it["isArchived"] and not it["isLiked"]]
            def _fetch_emb(urls):            # parallel, 100 per call; only what we will actually use
                chunks = [urls[i:i+100] for i in range(0, len(urls), 100)]
                def one(ch):
                    st_e, part = api("GET", "/rest/v1/clip_emb?select=url,e&url=in.(" + ",".join(urllib.parse.quote(u, safe="") for u in ch) + ")")
                    return part if st_e == 200 and isinstance(part, list) else []
                from concurrent.futures import ThreadPoolExecutor as _TPE   # the other import is branch-local
                with _TPE(max_workers=8) as ex:
                    for part in ex.map(one, chunks):
                        for r in part: emb[r["url"]] = r["e"]
            # 2026-11-16: users below the bar used to pull the WHOLE live pool's fingerprints (up to
            # ~290 sequential calls) before finding out they had too few likes; that took the nightly
            # rebuild from ~10 to ~50+ min and timed out Nov 14. Check the bar first, then fetch.
            n_lab_pos = sum(1 for v in lab_urls.values() if v[0] == 1)
            if len(lab_urls) >= CLIP_MIN_ROWS and n_lab_pos >= 30:
                _fetch_emb(list(lab_urls))
            tr = [u for u in lab_urls if u in emb]
            npos = sum(1 for u in tr if lab_urls[u][0] == 1)
            if len(tr) >= CLIP_MIN_ROWS and npos >= 30:
                _fetch_emb([u for u in live_urls if u not in emb])
                np_ = clip_rank.np
                X = np_.stack([clip_rank.decode(emb[u]) for u in tr])
                y = np_.array([lab_urls[u][0] for u in tr], dtype=float); wts = np_.array([lab_urls[u][1] for u in tr], dtype=float)
                beta = clip_rank.fit(X, y, wts)
                sc_urls = [u for u in live_urls if u in emb]
                if sc_urls:
                    probs = clip_rank.predict(beta, np_.stack([clip_rank.decode(emb[u]) for u in sc_urls]))
                    pm = dict(zip(sc_urls, probs.tolist()))
                    for it in items:
                        v = pm.get(it["url"])
                        if v is not None and not it["isArchived"] and not it["isLiked"]:
                            it["_s1"] = v; it["score"] = adj(it); n_clip += 1
                clip_note = f"on ({len(tr)} rated, {npos} likes)"
            else:
                clip_note = f"waiting ({len(tr)} rated embedded, {npos} likes)"
        except Exception as e:
            clip_note = f"failed: {str(e)[:80]}"
    print(f"  image model: {clip_note} | {n_clip} live pieces ranked by image")

    # gated lane: un-acted items from a gated combo/brand must rank in the user's TOP band to
    # surface (stage-1 percentile — logistic scores aren't on the old 0-1 vision scale). Legacy
    # items without attributes keep the old absolute vision gate. Unrated raw finds never gate.
    #
    # brand scope: the catalog is the UNION of every user's loved brands, so it holds brands THIS
    # user never chose (audit 2026-08-04: another user's Amiri/Casablanca surfacing for Charles).
    # Un-acted items from brands outside the user's own wall (loved list + brands they've
    # liked/carted) only surface as GEMS — top-5% of their fitted taste model — honoring
    # "don't miss a gem, judge by taste not brand" without flooding the feed with strangers.
    # Users with no loved list yet (mid-onboarding) keep the full browse. Raw scans stay exempt.
    # avoid = never show, from any source, gem or not (taste.brands.avoid). A brand only joins the
    # wall through likes after TWO of them (2026-11-12: one Amiri like put 26 Amiri cards in view).
    avoid_b = {norm(b) for b in ((taste.get("brands") or {}).get("avoid") or []) if b}
    def brand_avoided(b):
        nb = norm(b)
        return bool(nb) and any(a == nb or (len(a) > 3 and re.search(r"\b" + re.escape(a) + r"\b", nb)) for a in avoid_b)
    like_n = Counter(norm(x.get("brand")) for x in sigs if x["action"] in ("liked", "carted") and x.get("brand"))
    my_brands = {norm(b) for b in ((taste.get("brands") or {}).get("loved") or []) if b}
    my_brands |= {b for b, n in like_n.items() if n >= 2}
    my_brands -= avoid_b
    def brand_mine(b):
        nb = norm(b)
        if not nb or brand_avoided(b): return False
        if nb in my_brands: return True
        return any(len(m) > 4 and (m in nb or nb in m) for m in my_brands)  # Rick Owens ~ Rick Owens DRKSHDW
    # brand rules (taste.brands.rules): e.g. {"nike": {"apparel_min_statement": 4}} — Nike clothing
    # only when it's a statement piece or a collab; footwear judged normally (2026-11-12: 44 casual
    # vintage Nike tops in view; he passed 75 of 83 Nike pieces)
    brand_rules = {norm(k): v for k, v in (((taste.get("brands") or {}).get("rules")) or {}).items()}
    def rule_blocks(it):
        nb = norm(it.get("brand"))
        for k, r in brand_rules.items():
            if not (nb == k or re.search(r"\b" + re.escape(k) + r"\b", nb)): continue
            ttl = it.get("title") or ""
            bt = r.get("block_terms") or []
            if bt and re.search(r"\b(?:" + "|".join(re.escape(t) for t in bt) + r")\b", ttl, re.I): return True   # e.g. team kits, even as "collabs"
            if it.get("category") == "footwear": return False
            # a collab means a real partner: "Nike × Vintage" / "Nike x Other" are seller tags, not collabs
            partner = re.sub(r"\b(?:vintage|other|archive|streetwear|designer|japanese brand|made in usa|y2k)\b", "", re.sub(r"\b" + re.escape(k) + r"\b", "", nb)).strip(" ×x&,-")
            title_x = re.search(r"\s[x×]\s", ttl) and not re.search(r"\b(?:size|sz)\s*[x×]", ttl, re.I)
            if r.get("allow_collabs", True) and (partner or title_x): return False
            try: st_ = float(taste_model._norm_one((it.get("attrs") or {}).get("statement")) or (it.get("attrs") or {}).get("statement") or 0)
            except Exception: st_ = 0
            era_ = (taste_model._norm_one((it.get("attrs") or {}).get("era")) or "").lower()
            vint = bool(re.search(r"vintage|\b(?:80|90)s\b|y2k|\bvtg\b|retro", ttl, re.I)) or era_ in ("vintage", "90s", "80s", "y2k")
            need = float(r.get("vintage_min_statement", 5)) if vint else float(r.get("apparel_min_statement", 4))
            return st_ < need
        return False
    n_avoided = 0; n_knockoff = 0
    for it in items:
        if not it["isArchived"] and not it["isLiked"] and (brand_avoided(it.get("brand")) or rule_blocks(it)):
            it["_drop"] = True; n_avoided += 1
        elif not it["isArchived"] and not it["isLiked"] and knockoff(it):
            it["_drop"] = True; n_knockoff += 1
    items = [it for it in items if not it.get("_drop")]
    n_gated_out = 0
    n_foreign_out = 0
    # results shelf (manual keyword / category / brand scan): the pieces that scan stored come back
    # as their own pinned section. The conductor writes scan_result.json in the run's checkout; the
    # builder also keeps it in taste.meta.shelf for SHELF_DAYS so the nightly doesn't wipe it.
    shelf = None
    try:
        sr_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scan_result.json")
        if os.path.exists(sr_path):
            sr = json.load(open(sr_path))
            if sr.get("user") == uid and sr.get("urls"): shelf = sr
    except Exception as e:
        print("  results shelf unreadable:", e)
    if not shelf:
        kept_shelf = (taste.get("meta") or {}).get("shelf")
        if isinstance(kept_shelf, dict) and kept_shelf.get("urls") and (kept_shelf.get("at") or "") >= (date.today() - timedelta(days=SHELF_DAYS)).isoformat():
            shelf = kept_shelf
    shelf_items = []
    if shelf:
        want = set(shelf["urls"])
        matched = [it for it in items if it["url"] in want and not it["isArchived"] and not it["isLiked"]]
        if len(matched) >= SHELF_MIN:
            for it in matched: it["fromScan"] = True
            taste.setdefault("meta", {})["shelf"] = {"query": shelf.get("query"), "category": shelf.get("category") or "", "id": shelf.get("id") or (shelf.get("at") or TODAY) + ":" + str(shelf.get("query")), "urls": list(shelf["urls"])[:200], "at": shelf.get("at") or TODAY}
        else:
            (taste.get("meta") or {}).pop("shelf", None)           # the user worked through it: the shelf is done
    # thresholds PER CATEGORY (dry run 2026-10-14: one global percentile let the tops score scale
    # starve outerwear, 53 live -> 28). Each category gates, finds gems and folds its tray on its own
    # scale. Shelf pieces sit outside these pools: 43 strong denim jackets on the shelf once pushed
    # the outerwear median so high that every other outerwear card folded.
    pool_by_cat = {}
    for it in items:
        if it["_s1"] is not None and not it["isArchived"] and not it["isLiked"] and not it.get("fromScan"):
            pool_by_cat.setdefault(it.get("category"), []).append(it["_s1"])
    gate_thr, gem_thr = {}, {}
    for k, v in pool_by_cat.items():
        v.sort(); n = len(v)
        gate_thr[k] = v[int(0.88 * (n - 1))]; gem_thr[k] = v[int(0.95 * (n - 1))]
    kept, gems = [], {}
    for it in items:
        if not it["isArchived"] and not it["isLiked"] and "unrated" not in (it.get("reasons") or []):
            b, cc = norm(it.get("brand")), norm(it.get("category"))
            if my_brands and not brand_mine(it.get("brand")) and ("discovery:" + uid[:8]) not in (it.get("reasons") or []) and not (itag(it) or "").endswith("-tee"):
                v = it["_s1"]; gt = gem_thr.get(it.get("category"))
                if v is not None and gt is not None and v >= gt:
                    gems.setdefault(it.get("category"), []).append(it)      # capped below
                else:
                    n_foreign_out += 1
                continue
            if (b, cc) in gated or b in deep_gated:
                v = it["_s1"]; th = gate_thr.get(it.get("category"))
                passes = (v >= th) if (v is not None and th is not None) else (float(it.get("base_score") or 0) >= min(GATE_VISION, GEM_OVERRIDE))
                if not passes:
                    n_gated_out += 1
                    continue
        kept.append(it)
    # gems: at most GEM_SHARE of each category's in-wall live cards, best stage-1 first (audit
    # 2026-10-14: the top-5%-of-pool rule alone let strangers fill 17% of a 300-card feed; 5% of his likes come from there)
    n_gems = 0
    for k, lst in gems.items():
        n_inwall_k = sum(1 for it in kept if not it["isArchived"] and not it["isLiked"] and it.get("category") == k)
        cap = max(3, int(GEM_SHARE * n_inwall_k))
        lst.sort(key=lambda x: -(x["_s1"] or 0))
        n_foreign_out += max(0, len(lst) - cap); n_gems += min(len(lst), cap)
        kept += lst[:cap]
    items = kept
    # tray: the lower half of each category's live cards (by stage-1, this user's own scale) goes
    # behind a per-section "more" fold — still there, filterable, never a pick or a steal.
    tray_thr = {}
    for k in pool_by_cat:
        v = sorted(it["_s1"] for it in items if it["_s1"] is not None and not it["isArchived"] and not it["isLiked"] and it.get("category") == k and not it.get("fromScan"))
        if len(v) >= TRAY_MIN: tray_thr[k] = v[int(TRAY_PCT * (len(v) - 1))]
    # the newest day's pieces never fold: what a scan just brought back stays in view (2026-10-14:
    # a scan stored 50, the median fold hid half of them, and the user saw "74 after 15 minutes").
    # Folded pieces older than TRAY_MAX_AGE retire quietly so the fold can't grow without bound.
    newest_day = max((it.get("first_seen") or "" for it in items if not it["isArchived"] and not it["isLiked"]), default="")
    aged = (date.today() - timedelta(days=TRAY_MAX_AGE)).isoformat()
    n_fold_aged = 0; kept2 = []
    for it in items:
        th = tray_thr.get(it.get("category"))
        live = not it["isArchived"] and not it["isLiked"]
        fresh = live and (it.get("first_seen") or "") == newest_day
        it["tail"] = bool(live and not fresh and not it.get("fromScan") and th is not None and it["_s1"] is not None and it["_s1"] < th)
        if it["tail"] and (it.get("first_seen") or "") < aged:
            n_fold_aged += 1; continue
        kept2.append(it)
    items = kept2

    # ---- stage 2: personal vision re-rank of the visible slice. Same judgment quality as the
    # old per-item pass, but bounded: only the top N un-acted items, and each (user,item) verdict
    # is cached in user_scores so rebuilds never re-judge. This is what keeps quality vision-grade
    # while the per-user cost stays flat as the catalog and user count grow. ----
    vb = taste.get("visualBrief")
    brief = vb if isinstance(vb, str) else (vb.get("brief") if isinstance(vb, dict) and isinstance(vb.get("brief"), str) else (json.dumps(vb)[:4000] if vb else None))
    n_stage2 = 0; n_fresh = 0
    # 2026-12-10: where the image model ranks this user, the vision nudge stopped helping. Backtest
    # (cutoff 11-13, 128 held-out likes, 300-card feed): image alone 24 | + vision 0.6 (old) 19 |
    # + vision 0.15 24 (a tie, pure cost). So image-model users skip stage 2 entirely (no nudge, no
    # fresh Claude verdicts); users still below the image bar keep it. Kill switch: VISION_WITH_CLIP=1.
    skip_vision = n_clip > 0 and os.environ.get("VISION_WITH_CLIP", "").strip() != "1"
    if brief and not skip_vision:
        # verdicts judged against an older rubric are stale once the rubric changes (taste.meta.briefChangedAt):
        # they drop out of the cache and the head gets re-judged within the fresh budget
        brief_changed = (taste.get("meta") or {}).get("briefChangedAt") or ""
        cache = {r["url"]: (r.get("vfit"), r.get("tags") or []) for r in
                 fetch_all("user_scores", "url,vfit,tags,scored_at", f"&user_id=eq.{uid}")
                 if (r.get("scored_at") or "") >= brief_changed}
        unacted = [it for it in items if not it["isArchived"] and not it["isLiked"] and "unrated" not in (it.get("reasons") or [])]
        unacted.sort(key=lambda x: -x["score"])
        head = unacted[:HEAD_VISION]                # vision touches only what reaches the top of the feed
        fresh = {}
        if ANTHROPIC_KEY and active_user and not DRY_RUN:
            # ACTIVE users only: fresh verdicts for the head and the band just below it (so
            # tomorrow's head is already judged), bounded by STAGE2_MAX_FRESH, best stage-1 first.
            # Dormant users ride on cached verdicts alone — 71% of the weekly vision bill was
            # going to feeds nobody opened (audit 2026-10-14).
            todo = [it for it in unacted[:2 * HEAD_VISION] if it["url"] not in cache][:STAGE2_MAX_FRESH]
            if todo:
                from concurrent.futures import ThreadPoolExecutor
                def _vs(it):
                    res = taste_model.vision_fit(ANTHROPIC_KEY, it.get("image"), brief)
                    if res is None:
                        res = taste_model.vision_fit(ANTHROPIC_KEY, it.get("image"), brief)  # one retry
                    if res is not None: fresh[it["url"]] = res
                with ThreadPoolExecutor(max_workers=6) as ex:
                    list(ex.map(_vs, todo))
                if fresh:
                    rows_up = [{"user_id": uid, "url": u, "vfit": round(v, 3), "tags": t} for u, (v, t) in fresh.items()]
                    api("POST", "/rest/v1/user_scores?on_conflict=user_id,url", rows_up,
                        {"Prefer": "resolution=merge-duplicates,return=minimal"})
                n_fresh = len(fresh)
        # vision is strong at the very top (held-out P@50 18% vs 8% for stage-1) and noisy below
        # it (AUC 0.60 vs 0.67): nudge the head only, never the whole pool.
        vnudge = 0.6
        for it in head:
            got = fresh.get(it["url"]) or cache.get(it["url"])
            if not got or got[0] is None: continue
            vf, vtags = float(got[0]), got[1]
            it["score"] = round(it["score"] + vnudge * (vf - 0.5), 4)  # vision nudges the visible ranking
            if vtags: it["reasons"] = vtags[:5]                        # per-user why-tags (payload copy only)
            n_stage2 += 1
    for it in items: it["s1"] = it.pop("_s1", None)       # keep the pure stage-1 for diagnostics (not published)

    latest = max((it.get("firstSeen","") for it in items if not it["isArchived"]), default="")
    for it in items:
        it["isNew"] = (not it["isArchived"]) and bool(latest) and it.get("firstSeen") == latest

    def ri(it):
        return {"id":it.get("id"),"platform":it.get("platform"),"brand":it.get("brand"),"title":it.get("title"),
                "category":it.get("category"),"price":it.get("price"),"size":it.get("size"),"condition":it.get("condition"),
                "image":it.get("image"),"url":it.get("url"),"reasons":([itag(it).replace("-tee", " tee")] if itag(it) else []) + (it.get("reasons") or []),"score":it["score"],
                "sz":it.get("sz"),"isArchived":it["isArchived"],"isLiked":it["isLiked"],"isCarted":it.get("isCarted",False),"isNew":it["isNew"],
                "similar":it.get("similar",0),"pick":bool(it.get("pick")),
                "steal":bool(it.get("steal")),"stealPct":it.get("steal_pct",0),"tail":bool(it.get("tail"))}
    # ---- assembly (audit 2026-09-03): dedupe -> taste-first order with diversity -> picks ----
    # 1) collapse same brand+title+category listings: 18% of the feed was the same piece in other
    #    sizes/conditions. Best-scored survives and carries `similar` = how many it stands for.
    n_dupes = 0
    groups = {}
    for it in items:
        if it["isArchived"] or it["isLiked"]: continue
        # TRR's generic titles need the price too, or 40 different Gucci jeans collapse into one card
        groups.setdefault((norm(it.get("brand")), norm(it.get("title")), it.get("category"),
                           it.get("price") if it.get("platform") == "therealreal" else None), []).append(it)
    drop = set()
    for g in groups.values():
        if len(g) < 2: continue
        g.sort(key=lambda x: -x["score"])
        g[0]["similar"] = len(g) - 1
        for d in g[1:]: drop.add(d["url"]); n_dupes += 1
    items = [it for it in items if it["url"] not in drop]
    # 1a) same PHOTO, different title (2026-12-10): relists, the same piece posted per size ("Size L" /
    #     "Size XL"), and spam sellers who repost one jacket under new titles. Where the image model
    #     fetched fingerprints, cosine >= NEARDUP_COS collapses to the best-scored card (0.97 checked
    #     by hand on his feed: 68 merges, all the same piece; 0.93 started merging different pants).
    n_photo_dupes = 0
    if emb and clip_rank is not None:
        np_ = clip_rank.np
        live = [it for it in items if not it["isArchived"] and not it["isLiked"] and it["url"] in emb]
        if 1 < len(live) <= 12000:
            live.sort(key=lambda x: -x["score"])
            X = np_.stack([clip_rank.decode(emb[it["url"]]) for it in live]).astype(np_.float32)
            X /= np_.maximum(np_.linalg.norm(X, axis=1, keepdims=True), 1e-6)
            gone = np_.zeros(len(live), dtype=bool); drop2 = set()
            with np_.errstate(all="ignore"):
                for a in range(0, len(live), 1024):
                    S = X[a:a + 1024] @ X.T
                    for r in range(S.shape[0]):
                        j = a + r
                        if gone[j]: continue
                        hit = np_.where((S[r] >= NEARDUP_COS) & ~gone)[0]
                        hit = hit[hit > j]                         # only lower-scored cards fold into this one
                        if len(hit):
                            gone[hit] = True
                            live[j]["similar"] = live[j].get("similar", 0) + len(hit)
                            for k in hit: drop2.add(live[k]["url"])
            n_photo_dupes = len(drop2)
            items = [it for it in items if it["url"] not in drop2]
    # 1a-2) storage cap: nobody scrolls past this, and an uncapped write can sink the database
    n_over = 0
    live_c = [it for it in items if not it["isArchived"] and not it["isLiked"] and not it.get("fromScan")]
    if len(live_c) > FEED_MAX:
        live_c.sort(key=lambda x: -x["score"])
        over = {it["url"] for it in live_c[FEED_MAX:]}; n_over = len(over)
        items = [it for it in items if it["url"] not in over]
    # 1b) steals (Charles 2026-09-22): priced at or under STEAL_RATIO of what this brand+category
    #     usually lists for across the catalog (a 46k-item price index — no retail prices scraped
    #     yet), AND in the user's top half by taste. Same gender only; brand medians need >= 5 items.
    pidx = {}
    for r in catalog:
        pr = r.get("price")
        if isinstance(pr, (int, float)) and pr > 0 and (norm(r.get("gender")) or "men") == ugender:
            pidx.setdefault((norm(r.get("brand")), r.get("category")), []).append(pr)
    med = {k: sorted(v)[len(v) // 2] for k, v in pidx.items() if len(v) >= 5}
    live_un = [it for it in items if not it["isArchived"] and not it["isLiked"]]
    sc_sorted = sorted(it["score"] for it in live_un)
    sc_p50 = sc_sorted[len(sc_sorted) // 2] if sc_sorted else 0
    n_steals = 0
    for it in live_un:
        pr = it.get("price")
        if not (isinstance(pr, (int, float)) and pr > 0): continue
        ref = med.get((norm(it.get("brand")), it.get("category")))
        if ref and pr <= STEAL_RATIO * ref and it["score"] >= sc_p50 and not it.get("tail"):
            it["steal"] = True; it["steal_pct"] = int(round((1 - pr / ref) * 100)); n_steals += 1
    # 2) order by TASTE, not arrival (was: newest day first, score only broke ties). Greedy
    #    diversity: every repeat of a brand / look-cluster / source already placed costs a little,
    #    so the head of the feed spans the whole taste instead of one black-boxy-nylon cluster.
    def _cluster(it):
        a = it.get("attrs") or {}
        pal, mood = a.get("palette"), a.get("mood")
        return (a.get("silhouette"), pal[0] if isinstance(pal, list) and pal else pal,
                mood[0] if isinstance(mood, list) and mood else mood)
    def diversify(lst, head=150, window=400):
        ranked = sorted(lst, key=lambda x: -x["score"])
        pool, rest = ranked[:window], ranked[window:]      # only the top window competes for the head (was the whole pool: O(head x pool))
        out = []
        seen_b, seen_c, seen_s, seen_p = Counter(), Counter(), Counter(), Counter()
        n_int = 0
        plain_left = sum(1 for it in pool if not itag(it))
        while pool and len(out) < head:
            best, bi = None, -1
            # balance (Charles 2026-12-14: "tops are heavy archive and vintage only"): stated-interest
            # cards hold at most INTEREST_SHARE of the head while current pieces are still waiting
            hold = plain_left > 0 and n_int >= INTEREST_SHARE * (len(out) + 1)
            for i, it in enumerate(pool):
                if hold and itag(it): continue
                eff = (it["score"] - 0.05 * seen_b[norm(it.get("brand"))]
                       - 0.03 * seen_c[_cluster(it)] - 0.01 * seen_s[it.get("platform")]
                       - 0.015 * seen_p[_cluster(it)[1]])          # palette repeats: head drifted to 70% black vs 51% of likes
                if best is None or eff > best: best, bi = eff, i
            it = pool.pop(bi); out.append(it)
            if itag(it): n_int += 1
            else: plain_left -= 1
            seen_b[norm(it.get("brand"))] += 1; seen_c[_cluster(it)] += 1
            seen_s[it.get("platform")] += 1; seen_p[_cluster(it)[1]] += 1
        return out + pool + rest
    ordered = {}
    for key, _t, _s in sections_for(ugender):
        ordered[key] = diversify([i for i in items if i.get("category") == key and not i["isArchived"] and not i["isLiked"] and not i.get("fromScan")])
    # brand cap: no house fills more than BRAND_CAP of a section's visible cards (min BRAND_CAP_MIN);
    # the overflow folds into the tray. Supply is not taste — Nike alone was 15 of 18 visible
    # outerwear cards in the 2026-10-14 dry run because Grailed lists hundreds of cheap pieces.
    for key, lst in ordered.items():
        vis = [it for it in lst if not it.get("tail")]
        tot_b = Counter(norm(it.get("brand")) for it in vis)
        # cap each brand against the OTHER brands' visible cards, so its share of what remains
        # visible is BRAND_CAP (a cap on the pre-cap count let Nike keep 30 of 78 visible tops)
        seen_b = Counter()
        for it in vis:
            b = norm(it.get("brand")); seen_b[b] += 1
            cap = max(BRAND_CAP_MIN, int(BRAND_CAP / (1 - BRAND_CAP) * (len(vis) - tot_b[b])))
            if seen_b[b] > cap: it["tail"] = True; it["capped"] = True
        # floor: a section never shows fewer than TRAY_KEEP cards while it has them (after a feed
        # clear the leftover pool is thin and the fold could otherwise hide an entire section)
        n_vis = sum(1 for it in lst if not it.get("tail"))
        if 0 < n_vis < TRAY_KEEP:
            for it in sorted([it for it in lst if it.get("tail")], key=lambda x: (bool(x.get("capped")), -x["score"]))[:TRAY_KEEP - n_vis]:
                it["tail"] = False
    n_tray = sum(1 for lst in ordered.values() for it in lst if it.get("tail"))
    # 3) picks: 40 cards spread across categories by EXPECTED LIKES (live cards x this user's
    #    like-rate in the category), floor 5, filled from each section's diversified head and never
    #    from the tray. Was proportional to supply: tops were 22 of 40 picks at an 18% like-rate.
    PICKS = 40
    sizes = {k: sum(1 for it in v if not it.get("tail")) for k, v in ordered.items()}
    sizes = {k: n for k, n in sizes.items() if n}
    ev = {k: n * cat_rate(k) for k, n in sizes.items()}
    tot_ev = sum(ev.values()) or 1
    quota = {k: max(min(5, n), round(PICKS * ev[k] / tot_ev)) for k, n in sizes.items()}
    while sum(quota.values()) > PICKS:                     # trim the biggest section until it fits
        k = max(quota, key=quota.get); quota[k] -= 1
    for k, q in quota.items():
        for it in [it for it in ordered[k] if not it.get("tail")][:q]: it["pick"] = True
    # section order = this user's like-rate per category, highest first (no seasons): where a
    # card is most likely to be a love leads, however big the supply behind it
    order = sorted(ordered, key=lambda k: (-cat_rate(k), -len(ordered[k])))
    # the shelf section: best match first, no diversity spreading, never in the tray
    shelf_items = sorted([it for it in items if it.get("fromScan")], key=lambda x: -x["score"])
    for it in shelf_items: it["tail"] = False
    secout = []
    if shelf_items:
        secout.append({"key": "search", "title": "your search · " + str(shelf.get("query") or ""),
                       "subtitle": f"{len(shelf_items)} pieces your scan found in your sizes, best match first — they stay here for {SHELF_DAYS} days or until your next search",
                       "items": [ri(i) for i in shelf_items]})
    for key, title, sub in sections_for(ugender, order):
        cat = [it for it in items if it.get("category") == key]
        lik = sorted([i for i in cat if i["isLiked"] and not i["isArchived"]], key=lambda x: -x["score"])
        arc = sorted([i for i in cat if i["isArchived"]], key=lambda x: -x.get("score",0))
        secout.append({"key":key,"title":title,"subtitle":sub,"items":[ri(i) for i in ordered.get(key, []) if not i.get("fromScan")]+[ri(i) for i in lik+arc]})
    active = [it for it in items if not it["isArchived"]]
    total = sum(1 for it in active if not it["isLiked"])
    if my_interests:
        print("  stated interests in view:", dict(Counter(itag(it) for it in active if not it["isLiked"] and itag(it))),
              "| first 40 shown, tagged share:", {k: sum(1 for it in [i for i in v if not i.get("tail")][:40] if itag(it)) for k, v in ordered.items() if v},
              "| platforms:", dict(Counter(it.get("platform") for it in active if not it["isLiked"])))
    n_liked = sum(1 for it in active if it["isLiked"]); n_arch = sum(1 for it in items if it["isArchived"])
    plat = Counter(it.get("platform","?") for it in active if not it["isLiked"])
    lead = next((k for k in order if ordered.get(k)), order[0] if order else "outerwear")
    note = ("%d new to review, %d liked, %d archived. sections ordered by where your loves land: %s first. "
            "one filter bar: show (feed / picks / steals / liked / archived / all) stacks with category, size, price and source. "
            "love a piece and it moves to liked; pass it to archived.") % (total, n_liked, n_arch, lead)
    feed = {"date":TODAY,"runId":TODAY+"-cloud","scanned":len(catalog),
            "platforms":{"grailed":plat.get("grailed",0),"therealreal":plat.get("therealreal",0),"ssense":plat.get("ssense",0)},
            "note":note,"sections":secout,
            # the app filters to a category scan's category the first time it sees this shelf id,
            # independent of which page version started the scan
            "shelf": ({"id": (taste.get("meta") or {}).get("shelf", {}).get("id"), "query": shelf.get("query"),
                       "category": shelf.get("category") or ""} if shelf_items else None)}
    if DRY_RUN:
        try:
            dump = [{"url": it["url"], "cat": it.get("category"), "brand": it.get("brand"), "title": it.get("title"), "price": it.get("price"),
                     "platform": it.get("platform"), "s1": it.get("s1"), "score": it["score"], "tail": bool(it.get("tail")), "capped": bool(it.get("capped")),
                     "pick": bool(it.get("pick")), "steal": bool(it.get("steal")), "pos": i}
                    for k in order for i, it in enumerate(ordered[k])]
            json.dump(dump, open(os.environ.get("DRY_DUMP", f"/tmp/dry_{uid[:8]}.json"), "w"))
        except Exception as e:
            print("  dry dump failed:", e)
        print(f"  DRY RUN {uid[:8]}: order {order} | shelf {len(shelf_items)} | per section (live / tray / picks): " +
              ", ".join(f"{k} {len(ordered[k])}/{sum(1 for it in ordered[k] if it.get('tail'))}/{sum(1 for it in ordered[k] if it.get('pick'))}" for k in order))
        for k in order:
            vis = [it for it in ordered[k] if not it.get("tail")]
            bshare = Counter(norm(it.get("brand")) for it in vis[:30]).most_common(4)
            print(f"   {k}: visible {len(vis)} | top-30 brand share {bshare}")
            for it in vis[:10]:
                print(f"     {it['score']:+.3f}{' P' if it.get('pick') else '  '}{' $' if it.get('steal') else '  '} {(it.get('brand') or '')[:20]:20s} {(it.get('title') or '')[:56]}")
    else:
        for t_ in range(3):                                # this status went unchecked: big feeds failed silently for weeks
            st_f, err_f = api("POST", "/rest/v1/feeds?on_conflict=user_id", [{"user_id":uid,"payload":feed,"built_at":NOW}], {"Prefer":"resolution=merge-duplicates,return=minimal"})
            if 200 <= st_f < 300: break
            print(f"  feed write {uid[:8]}: HTTP {st_f} {str(err_f)[:120]}"); _time.sleep(10 * (t_ + 1))
        else: raise RuntimeError(f"feed write failed for {uid[:8]}")

    # taste write-back: promote brands liked >=3x (canonicalize), refresh tallies, never cool a brand
    loved = taste.get("brands", {}).get("loved", []); lset = {norm(x) for x in loved}; promoted = []
    for b, n in liked_brands.items():
        if n >= 3 and b and b not in lset and not brand_avoided(b):
            canon = next((it["brand"] for it in catalog if norm(it["brand"]) == b), b)
            loved.append(canon); lset.add(b); promoted.append(canon)
    s = taste.setdefault("signals", {}); s.pop("cooledBrands", None)
    # publish stage-1 weights so the conductor can rank scan results the same way
    if weights:
        s["tasteWeights"] = {k: round(v, 4) for k, v in weights.items()}
        s["brandRates"] = {b: round(brate(b), 3) for b in {norm(c0.get("brand")) for c0 in catalog if c0.get("brand")}}
    s["brandLanes"] = {
        "gatedCombos": sorted(f"{b}|{c}" for b, c in gated),
        "deepGatedBrands": deep_gated,          # conductor: weekly slot on paid sources, grailed unaffected
        "gateVision": GATE_VISION, "computedAt": NOW,
    }
    s["likedBrandTally"] = dict(liked_brands); s["passedBrandTally"] = dict(passed_brands)
    s["lovedStyleTags"] = dict((t,n) for t,n in liked_tags.most_common(60) if is_style(t))
    s["passedStyleTags"] = dict((t,n) for t,n in passed_tags.most_common(60) if is_style(t))
    if soft: s["softPriceCeilingFromPasses"] = soft
    taste.setdefault("brands", {})["loved"] = loved; taste.setdefault("meta", {})["lastUpdated"] = TODAY
    if not DRY_RUN:
        # this payload was read when the run started; a clear or a never-show made since then must survive the write
        st_t, cur = api("GET", f"/rest/v1/taste?select=payload&user_id=eq.{uid}")
        if st_t == 200 and cur:
            now_s = (cur[0]["payload"] or {}).get("signals") or {}
            for k_ in ("dismissedUrls", "clearedUnseen"):
                if now_s.get(k_): s[k_] = list(dict.fromkeys((s.get(k_) or []) + now_s[k_]))
            now_b = (cur[0]["payload"] or {}).get("brands") or {}
            if "avoid" in now_b: taste["brands"]["avoid"] = now_b["avoid"]
        api("PATCH", f"/rest/v1/taste?user_id=eq.{uid}", {"payload": taste}, {"Prefer":"return=minimal"})
    print(f"  user {uid[:8]}: {total} to review ({n_tray} in the tray{', ' + str(len(shelf_items)) + ' on the search shelf' if shelf_items else ''}), {n_liked} liked, {n_arch} archived | "
          f"stage-2 vision on {n_stage2} head items ({n_fresh} fresh{', off: image model ranks' if skip_vision else ''}) | attrs backfilled {n_backfill} | image-ranked {n_clip} | {n_gated_out} gated out across {len(gated)} combos, "
          f"deep-gated: {deep_gated} | {n_foreign_out} outside-brand-wall ({n_gems} gems kept) | {n_size_retired} size-retired | {n_dupes} dupes collapsed | {n_photo_dupes} same-photo collapsed | {n_over} over the storage cap | {n_knockoff} knockoff titles | {n_family} same-piece hidden | {n_sold} sold hidden | {n_fold_aged} fold-retired | {n_avoided} avoided/brand-rule | {n_steals} steals"
          + (f" | promoted {promoted}" if promoted else ""))

def main():
    import time as _time
    t0 = _time.time()
    catalog = fetch_all("catalog", "url,id,platform,brand,title,category,price,size,condition,image,reasons,base_score,sz,first_seen,last_seen,attrs,gender")
    users = fetch_all("taste", "user_id,payload")
    only = os.environ.get("REBUILD_USER", "").strip()     # set by the conductor on a manual scan
    if only:
        users = [u for u in users if u["user_id"] == only]
        print(f"manual scan: rebuilding only user {only[:8]} (everyone else on the nightly)")
    print(f"catalog {len(catalog)} items | {len(users)} user(s)")
    # whoever tapped most recently builds first, and one account's failure never costs the rest
    # their feed (2026-12-12: a dormant account's write sank the run before Charles's turn)
    last = {}
    if len(users) > 1:
        st, sg = api("GET", "/rest/v1/signals?select=user_id,created_at&order=created_at.desc&limit=1000")
        for r in (sg if st == 200 and isinstance(sg, list) else []): last.setdefault(r["user_id"], r["created_at"])
        users.sort(key=lambda u: last.get(u["user_id"], ""), reverse=True)
    failed = []; streak = 0
    for u in users:
        try:
            build_for_user(u["user_id"], u.get("payload") or {}, catalog); streak = 0
        except (Exception, SystemExit) as e:
            failed.append(u["user_id"][:8]); streak += 1
            print(f"  user {u['user_id'][:8]} FAILED: {type(e).__name__} {str(e)[:160]}")
            if streak >= 3: print("  3 failures in a row, the database looks down: stopping"); break
    print("REBUILD DONE" + (f" with failures: {failed}" if failed else ""))
    taste_model.write_run_record(URL, SECRET, "rebuild",
                                 {"users": len(users), "catalog": len(catalog),
                                  "failed": failed, "duration_s": round(_time.time() - t0)})
    if failed: sys.exit(1)                                 # keep the run red so the alert fires

if __name__ == "__main__":
    main()
