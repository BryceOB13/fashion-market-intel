"""Shared query/feature layer for the streetwear trend detector.

Single source of truth used by the notebook, build scripts, and the
Streamlit app. All heavy compute stays in DuckDB; callers get small
DataFrames back.

Verified archive facts (checked 2026-07-08 against open-index/arctic):
  comments:    data/comments/<year>/<month>/NNN.parquet, 2005-12 .. 2021-04
               (upload pipeline still running; 2021-05 in progress)
  submissions: data/submissions/<year>/<month>/NNN.parquet,
               2005 .. 2021, then 2023-12 .. 2026-02 (2022 .. 2023-11 not
               uploaded yet)
  columns (comments):    id, author, subreddit, body, score, created_utc,
                         created_at TIMESTAMP, body_length, link_id,
                         parent_id, distinguished, author_flair_text
  columns (submissions): id, author, subreddit, title, selftext, score,
                         created_utc, created_at TIMESTAMP, title_length,
                         num_comments, url, over_18, link_flair_text,
                         author_flair_text
  subreddit preserves display case: filter on lower(subreddit).
"""

import os
import time

import duckdb

HF_ROOT = "hf://datasets/open-index/arctic/data"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SUBSET_DIR = os.path.join(BASE_DIR, "data", "subset")
CACHE_DIR = os.path.join(BASE_DIR, "cache")

# Streetwear subreddit universe, lowercased.
SUBREDDITS = [
    "streetwear", "streetwearstartup", "malefashionadvice",
    "femalefashionadvice", "frugalmalefashion", "japanesestreetwear",
    "techwearclothing", "rawdenim", "sneakers", "repsneakers",
    "findfashion", "designerreps", "fashionreps", "streetwearph",
]

# Region-specific fashion subreddits (lowercase) -> region label. Reddit posts
# carry no geo fields, so regional read = these subs + Google Trends by-region.
# List verified 2026-07-08 (about.json subscriber counts, or archive activity
# where Reddit throttled the check). Europe/Mexico/NZ subs are dead shells and
# excluded; China is a structural blind spot (Reddit and Google both blocked).
# Regional subs are kept OUT of the core mention series: false-positive risk
# differs by region (in Brazilian Portuguese "samba" is the music/dance far
# more often than the shoe), so regions get their own dimension instead.
REGIONAL_SUBS = {
    # Japan
    "japanesestreetwear": "Japan",     # 418k, also in core universe
    "jfashion": "Japan",               # 43k
    "harajukufashion": "Japan",        # 25k
    "tokyooutfits": "Japan",           # 8k
    # Korea
    "kpopfashion": "Korea",            # 49k, celeb-adjacent but the live one
    "koreanstreetfashion": "Korea",    # 1.7k
    # Philippines
    "fashionph": "Philippines",        # 386k
    "styleph": "Philippines",          # 12k
    "streetwearph": "Philippines",     # core universe, archive-active
    # India
    "indianfashionaddicts": "India",   # 555k
    "sneakersindia": "India",          # 142k
    "indianfashion": "India",          # 103k
    "indianstreetwear": "India",       # 23k, archive-active
    "streetwearindia": "India",        # 17k, archive-active
    # Australia
    "ausfemalefashion": "Australia",   # ~182k
    "australianmfa": "Australia",      # ~82k
    # Canada
    "frugalmalefashioncdn": "Canada",  # ~147k, deal-focused purchase intent
    "sneakerscanada": "Canada",        # ~42k
    # UK (thin on Reddit; Google Trends GB carries more of the UK signal)
    "malefashionuk": "UK",             # 4.4k
    "ukstreetwear": "UK",              # ~900
    "charityshopfindsuk": "UK",        # 15k, thrift finds
    # Brazil (Portuguese; brand terms match, mind the samba homonym)
    "modamasculina": "Brazil",         # ~35k
    "modabrasil": "Brazil",            # ~34k
}

# The subset filter pulls core + regional subs. Regional subs are small, so
# they cost little on top of the core scan.
def all_subs():
    return sorted(set(SUBREDDITS) | set(REGIONAL_SUBS) | set(SIGNAL_GROUPS))


# Market-signal subs (lowercase) -> signal group. Verified against the
# archive itself 2026-07-08 (posts/month in 2024-06 and 2026-01):
#   founder     brand owners deciding what to make = what they see as sellable
#   production  garment decorators; technique adoption before it hits product
#   resale      sellers reporting what actually moves = realized demand
# Kept OUT of the core consumer detector series, same isolation as regional.
SIGNAL_GROUPS = {
    # founder
    "streetwearstartup": "founder",     # core universe too (dual role)
    "clothingstartups": "founder",      # ~1.3k posts/mo, growing
    "printondemand": "founder",         # ~0.5k posts/mo
    # production
    "screenprinting": "production",     # ~0.5k posts/mo
    "embroidery": "production",         # ~1.6k posts/mo
    "machineembroidery": "production",  # ~0.2k posts/mo
    "sublimation": "production",        # small but on-topic
    "heatpress": "production",          # small but on-topic
    "myog": "production",               # make-your-own-gear; gorpcore supply side
    # resale
    "flipping": "resale",               # ~1k posts/mo, multi-category
    "depop": "resale",                  # ~2.4k posts/mo
    "poshmark": "resale",               # ~1k posts/mo
    "mercari": "resale",                # ~1k posts/mo
    "vinted": "resale",                 # ~3.3k posts/mo recent, fastest growing
    "thriftstorehauls": "resale",       # ~2.4k posts/mo; secondhand demand
    "vintagefashion": "resale",         # ~1k posts/mo
    "sneakermarket": "resale",          # ~1k posts/mo
}

# Niche subs for the "still concentrated in niche communities" gate.
NICHE_SUBS = [
    "streetwear", "streetwearstartup", "japanesestreetwear",
    "techwearclothing", "rawdenim", "streetwearph",
]

# Tiered taxonomy: canonical entity -> {pat, pre, tier}. The focus is
# CATEGORY-level trends (types of shoes, silhouettes, treatments, palettes,
# aesthetics), not branded SKUs; a small brand-benchmark tier survives only
# because the backtest needs known breakouts with Google Trends labels.
# pat = word-boundary regex (decides the entity), pre = list of cheap LIKE
# prefilters (any hit lets the row into the regex stage). Applied at query
# time, so editing this never requires re-seeding the subset.
T = lambda pat, pre, tier: {"pat": pat, "pre": pre, "tier": tier}
LEXICON = {
    # ---- footwear types (the abstract categories, not models) ----
    "sneakers overall":     T(r"\bsneakers?\b|\btrainers?\b|\bkicks\b", ["%sneaker%", "%trainer%", "%kicks%"], "footwear-type"),
    "low profile sneakers": T(r"\blow[-\s]profile\b|\bslim[-\s]sole\b|\bterrace\s+(shoes?|sneakers?|style)\b|\bgerman\s+army\s+trainers?\b", ["%low%profile%", "%slim%sole%", "%terrace%", "%german army%"], "footwear-type"),
    "chunky sneakers":      T(r"\b(chunky|dad)\s+(sneakers?|shoes?|trainers?)\b", ["%chunky%", "%dad sho%", "%dad sneaker%", "%dad trainer%"], "footwear-type"),
    "loafers":              T(r"\bloafers?\b", ["%loafer%"], "footwear-type"),
    "boat shoes":           T(r"\bboat\s+shoes?\b", ["%boat shoe%"], "footwear-type"),
    "mules":                T(r"\bmules?\b", ["%mule%"], "footwear-type"),
    "clogs":                T(r"\bclogs?\b", ["%clog%"], "footwear-type"),
    "ballet flats":         T(r"\bballet\s+flats?\b", ["%ballet%"], "footwear-type"),
    "mary janes":           T(r"\bmary\s+janes?\b", ["%mary jane%"], "footwear-type"),
    "foam runners":         T(r"\bfoam\s+(runners?|shoes?|clogs?)\b", ["%foam%"], "footwear-type"),
    "slides":               T(r"\bslides\b", ["%slides%"], "footwear-type"),
    "chelsea boots":        T(r"\bchelsea\s+boots?\b", ["%chelsea%"], "footwear-type"),
    "combat boots":         T(r"\bcombat\s+boots?\b", ["%combat boot%"], "footwear-type"),
    "cowboy boots":         T(r"\bcowboy\s+boots?\b|\bwestern\s+boots?\b", ["%cowboy boot%", "%western boot%"], "footwear-type"),
    "work boots":           T(r"\bwork\s+boots?\b", ["%work boot%"], "footwear-type"),
    "dress shoes":          T(r"\bdress\s+shoes?\b|\boxfords\b|\bderbies\b", ["%dress shoe%", "%oxfords%", "%derbies%"], "footwear-type"),
    # ---- silhouettes and cuts ----
    "baggy":                T(r"\bbaggy\b", ["%baggy%"], "silhouette"),
    "oversized fit":        T(r"\boversized?\b", ["%oversiz%"], "silhouette"),
    "boxy fit":             T(r"\bboxy\b", ["%boxy%"], "silhouette"),
    "wide leg":             T(r"\bwide[-\s]leg\b", ["%wide%leg%"], "silhouette"),
    "straight leg":         T(r"\bstraight[-\s]leg\b", ["%straight%leg%"], "silhouette"),
    "skinny jeans":         T(r"\bskinny\s+(jeans?|pants?|fit)\b", ["%skinny%"], "silhouette"),
    "slim fit":             T(r"\bslim[-\s]fit\b", ["%slim%fit%"], "silhouette"),
    "flare":                T(r"\bflared?\s+(jeans?|pants?|trousers?)\b|\bbell[-\s]bottoms?\b", ["%flare%", "%bell%bottom%"], "silhouette"),
    "bootcut":              T(r"\bboot[-\s]?cut\b", ["%bootcut%", "%boot cut%", "%boot-cut%"], "silhouette"),
    "barrel jeans":         T(r"\bbarrel([-\s]leg)?\s+(jeans?|denim|pants?)\b", ["%barrel%"], "silhouette"),
    "low rise":             T(r"\blow[-\s]rise\b", ["%low%rise%"], "silhouette"),
    "high waisted":         T(r"\bhigh[-\s](waisted|rise)\b", ["%high%waist%", "%high%rise%"], "silhouette"),
    "jorts":                T(r"\bjorts\b", ["%jorts%"], "silhouette"),
    "cargo pants":          T(r"\bcargo\s?(pants?|trousers?)\b|\bcargos\b", ["%cargo%"], "silhouette"),
    "parachute pants":      T(r"\bparachute\s+pants?\b", ["%parachute%"], "silhouette"),
    "carpenter pants":      T(r"\bcarpenter\s+(pants?|jeans?)\b", ["%carpenter%"], "silhouette"),
    "cropped":              T(r"\bcropped\s+(pants?|trousers?|jeans?|tee|top|jacket|hoodie)\b", ["%cropped%"], "silhouette"),
    "double knee":          T(r"\bdouble[-\s]knee\b", ["%double%knee%"], "silhouette"),
    "pleated":              T(r"\bpleated\b", ["%pleat%"], "silhouette"),
    # ---- denim treatments ----
    "bedazzled denim":      T(r"\b(bedazzled|rhinestone)\s+(denim|jeans?)\b|\bbedazzled\b", ["%bedazzl%", "%rhinestone%"], "denim"),
    "distressed denim":     T(r"\b(distressed|ripped)\s+(jeans?|denim)\b", ["%distressed%", "%ripped%"], "denim"),
    "acid wash":            T(r"\bacid[-\s]wash", ["%acid%wash%"], "denim"),
    "light wash":           T(r"\blight[-\s]wash", ["%light%wash%"], "denim"),
    "dark wash":            T(r"\bdark[-\s]wash", ["%dark%wash%"], "denim"),
    "raw denim":            T(r"\braw\s+denim\b|\bselvedge\b", ["%raw denim%", "%selvedge%"], "denim"),
    "patchwork denim":      T(r"\bpatchwork\b", ["%patchwork%"], "denim"),
    # ---- colors and palettes ----
    "earth tones":          T(r"\bearth[-\s]?ton(e|es|ed)\b|\bearthy\s+(tones?|colors?|colours?|palette)\b", ["%earth%ton%", "%earthy%"], "color"),
    "neutrals":             T(r"\bneutrals\b|\bneutral\s+(tones?|colors?|colours?|palette)\b", ["%neutral%"], "color"),
    "all black":            T(r"\ball[-\s]black\s+(fit|outfit|everything|look)\b", ["%all black%", "%all-black%"], "color"),
    "monochrome":           T(r"\bmonochrome\b", ["%monochrome%"], "color"),
    "beige":                T(r"\bbeige\b|\bcream\s+(color|colour|tone)", ["%beige%", "%cream%"], "color"),
    "khaki":                T(r"\bkhakis?\b", ["%khaki%"], "color"),
    "olive":                T(r"\bolive\s+(green|drab|pants?|jacket|cargos?|tones?)\b", ["%olive%"], "color"),
    "burgundy":             T(r"\bburgundy\b|\boxblood\b|\bmaroon\b", ["%burgundy%", "%oxblood%", "%maroon%"], "color"),
    "butter yellow":        T(r"\bbutter\s+yellow\b", ["%butter yellow%"], "color"),
    "chocolate brown":      T(r"\b(chocolate|mocha)\s+brown\b|\bmocha\s+mousse\b", ["%chocolate brown%", "%mocha%"], "color"),
    "pastels":              T(r"\bpastels?\b", ["%pastel%"], "color"),
    "neon":                 T(r"\bneon\b", ["%neon%"], "color"),
    # ---- patterns and materials ----
    "leopard print":        T(r"\bleopard([-\s]print)?\b|\banimal\s+print\b", ["%leopard%", "%animal print%"], "pattern"),
    "camo":                 T(r"\bcamo(uflage)?\b", ["%camo%"], "pattern"),
    "flannel":              T(r"\bflannels?\b", ["%flannel%"], "pattern"),
    "mesh":                 T(r"\bmesh\s+(top|tee|shirt|jersey)\b", ["%mesh%"], "pattern"),
    "suede":                T(r"\bsuede\b", ["%suede%"], "pattern"),
    "corduroy":             T(r"\bcorduroy\b", ["%corduroy%"], "pattern"),
    # ---- garments and accessories ----
    "varsity jacket":       T(r"\bvarsity\s+jackets?\b", ["%varsity%"], "garment"),
    "nba jersey":           T(r"\b(nba|basketball)\s+jerseys?\b", ["%jersey%"], "garment"),
    "baby tee":             T(r"\bbaby\s+te+s?\b|\bbaby\s+t-?shirts?\b", ["%baby te%"], "garment"),
    # discovered by the clustering layer 2026-07-08: untracked categories the
    # lexicon missed (eyewear, belts/leather, skirts). The label flywheel.
    "sunglasses":           T(r"\bsun\s?glasses\b|\bshades\b|\beyewear\b", ["%sunglass%", "%shades%", "%eyewear%"], "garment"),
    "silver jewelry":       T(r"\bsilver\s+(chain|ring|jewelr)|\bcuban\s+link\b", ["%silver chain%", "%silver ring%", "%silver jewel%", "%cuban link%"], "garment"),
    "belts":                T(r"\bbelts?\b", ["%belt%"], "garment"),
    "skirts":               T(r"\b(midi|maxi|mini|denim|pleated)\s+skirts?\b|\bskirts?\b", ["%skirt%"], "silhouette"),
    # ---- aesthetics ----
    "gorpcore":             T(r"\bgorp\s?core\b", ["%gorp%"], "aesthetic"),
    "y2k":                  T(r"\by2k\b", ["%y2k%"], "aesthetic"),
    "quiet luxury":         T(r"\bquiet\s+lux(ury)?\b", ["%quiet lux%"], "aesthetic"),
    "old money":            T(r"\bold\s+money\b", ["%old money%"], "aesthetic"),
    "blokecore":            T(r"\bbloke\s?core\b", ["%bloke%"], "aesthetic"),
    "workwear":             T(r"\bworkwear\b", ["%workwear%"], "aesthetic"),
    "western":              T(r"\bwestern\s?wear\b|\bcowboy\s?core\b|\bwesterncore\b", ["%western%", "%cowboy%"], "aesthetic"),
    "grunge":               T(r"\bgrunge\b", ["%grunge%"], "aesthetic"),
    "preppy":               T(r"\bpreppy\b", ["%preppy%"], "aesthetic"),
    "normcore":             T(r"\bnormcore\b", ["%normcore%"], "aesthetic"),
    "indie sleaze":         T(r"\bindie\s+sleaze\b", ["%indie sleaze%"], "aesthetic"),
    "athleisure":           T(r"\bathleisure\b", ["%athleisure%"], "aesthetic"),
    "techwear":             T(r"\btech\s?wear\b", ["%techwear%", "%tech wear%"], "aesthetic"),
    "minimalism":           T(r"\bminimalis(t|m)\b", ["%minimalis%"], "aesthetic"),
    "maximalism":           T(r"\bmaximalis(t|m)\b", ["%maximalis%"], "aesthetic"),
    "coquette":             T(r"\bcoquette\b", ["%coquette%"], "aesthetic"),
    "mob wife":             T(r"\bmob\s+wife\b", ["%mob wife%"], "aesthetic"),
    "opium style":          T(r"\bopium\s+(fit|style|aesthetic|core)\b", ["%opium%"], "aesthetic"),
    # ---- vocab scout additions 2026-07-09 (editorial harvest, archive-
    #      validated: only terms with real presence + growth got a slot) ----
    "horseshoe jeans":      T(r"\bhorseshoe\s+(jeans?|pants?|leg|fit)\b", ["%horseshoe%"], "silhouette"),
    "lantern jeans":        T(r"\blantern\s+(jeans?|pants?|leg|fit)\b", ["%lantern%"], "silhouette"),
    "balloon fit":          T(r"\bballoon\s+(jeans?|pants?|leg|fit|silhouette)\b", ["%balloon%"], "silhouette"),
    "bubble hem":           T(r"\bbubble\s+(hem|skirt|jeans?)\b", ["%bubble%"], "silhouette"),
    "bermuda shorts":       T(r"\bbermudas?\b", ["%bermuda%"], "silhouette"),
    "capri":                T(r"\bcapris?\b", ["%capri%"], "silhouette"),
    "stacked jeans":        T(r"\bstacked\s+(jeans?|denim|fit)\b", ["%stacked%"], "silhouette"),
    "slouchy":              T(r"\bslouchy\b", ["%slouchy%"], "silhouette"),
    "soft tailoring":       T(r"\bsoft\s+tailor(ing|ed)\b", ["%soft tailor%"], "aesthetic"),
    "french terry":         T(r"\bfrench\s+terry\b", ["%french terry%"], "technique"),
    "enzyme wash":          T(r"\benzyme\s+wash(ed)?\b", ["%enzyme%"], "technique"),
    "boucle":               T(r"\bboucl[eé]\b", ["%boucl%"], "pattern"),
    "leather jacket":       T(r"\bleather\s+(jacket|blazer|bomber|trench)\b", ["%leather jacket%", "%leather blazer%", "%leather bomber%", "%leather trench%"], "garment"),
    "faux fur":             T(r"\bfaux\s+fur\b|\bfur\s+(coat|jacket|collar|trim)\b", ["%faux fur%", "%fur coat%", "%fur jacket%", "%fur collar%", "%fur trim%"], "garment"),
    "fisherman":            T(r"\bfisherman\s+(sweater|beanie|sandals?|aesthetic|core|style)\b|\bfisherman\s?core\b", ["%fisherman%"], "aesthetic"),
    "cottagecore":          T(r"\bcottage\s?core\b", ["%cottagecore%", "%cottage core%"], "aesthetic"),
    "office siren":         T(r"\boffice\s+siren\b|\bofficecore\b|\boffice\s?core\b", ["%office siren%", "%officecore%", "%office core%"], "aesthetic"),
    "square toe":           T(r"\bsquare[-\s]toed?\b", ["%square toe%", "%square-toe%"], "footwear-type"),
    "kitten heel":          T(r"\bkitten\s+heels?\b", ["%kitten heel%"], "footwear-type"),
    "horsebit loafer":      T(r"\bhorsebit\b|\bsnaffle\b", ["%horsebit%", "%snaffle%"], "footwear-type"),
    # vocab_scout catches 2026-07-09 (mined from the archive itself)
    "tapered":              T(r"\btapered\b", ["%tapered%"], "silhouette"),
    "wool coat":            T(r"\bwool\s+(coat|overcoat|topcoat)\b|\bovercoats?\b", ["%wool coat%", "%overcoat%", "%topcoat%"], "garment"),
    "organic cotton":       T(r"\borganic\s+cotton\b", ["%organic cotton%"], "technique"),
    # ---- military surplus (archive-validated 2026-07-09: mid-2010s wave,
    #      quiet years, turning again; fatigue pants above their old peak) ----
    "military surplus":     T(r"\bmilitary\s+surplus\b|\barmy\s+surplus\b|\bmilsurp\b|\bsurplus\s+store\b", ["%military surplus%", "%army surplus%", "%milsurp%", "%surplus store%"], "aesthetic"),
    "m65 jacket":           T(r"\bm-?65s?\b", ["%m65%", "%m-65%"], "garment"),
    "og-107":               T(r"\bog[- ]?107s?\b", ["%og-107%", "%og 107%"], "garment"),
    "bdu":                  T(r"\bbdus?\b", ["%bdu%"], "garment"),
    "field jacket":         T(r"\bfield\s+jackets?\b", ["%field jacket%"], "garment"),
    "tiger stripe":         T(r"\btiger\s+stripe", ["%tiger stripe%"], "pattern"),
    # ---- maker techniques (the r/streetwearstartup supply-side signal:
    #      what brand owners bet on as sellable) ----
    "screen print":         T(r"\bscreen[-\s]?print(ing|ed|s)?\b", ["%screen print%", "%screenprint%"], "technique"),
    "dtg":                  T(r"\bdtg\b|\bdirect[-\s]to[-\s]garment\b", ["%dtg%", "%direct%garment%"], "technique"),
    "dtf":                  T(r"\bdtf\b|\bdirect[-\s]to[-\s]film\b", ["%dtf%", "%direct%film%"], "technique"),
    "puff print":           T(r"\bpuff[-\s]?print(ing|ed)?\b|\b3d\s+print(ed)?\s+(logo|graphic)\b", ["%puff%", "%3d print%"], "technique"),
    "embroidery":           T(r"\bembroider(y|ed|ing)\b", ["%embroider%"], "technique"),
    "chenille":             T(r"\bchenille\b", ["%chenille%"], "technique"),
    "chain stitch":         T(r"\bchain[-\s]?stitch(ing|ed)?\b", ["%chain stitch%", "%chainstitch%"], "technique"),
    "sublimation":          T(r"\bsublimat(ion|ed|ing)\b", ["%sublimat%"], "technique"),
    "heat transfer vinyl":  T(r"\bheat\s+transfers?\b|\bhtv\b|\bvinyl\s+print(ing|ed)?\b", ["%heat transfer%", "%htv%", "%vinyl print%"], "technique"),
    "flocking":             T(r"\bflock(ing|ed)\b", ["%flock%"], "technique"),
    "all over print":       T(r"\ball[-\s]?over[-\s]?print(s|ed)?\b|\baop\b", ["%over print%", "%overprint%", "%aop%"], "technique"),
    "applique":             T(r"\bappliqu", ["%appliqu%"], "technique"),
    "jacquard":             T(r"\bjacquard\b", ["%jacquard%"], "technique"),
    "garment dye":          T(r"\bgarment[-\s]dyed?\b", ["%garment dye%", "%garment-dye%"], "technique"),
    "vintage wash":         T(r"\bvintage[-\s]wash(ed)?\b|\bsun[-\s]?faded?\b", ["%vintage wash%", "%sun fade%", "%sunfade%"], "technique"),
    "specialty wash":       T(r"\b(enzyme|mineral|stone)[-\s]wash(ed)?\b", ["%enzyme%", "%mineral wash%", "%stone wash%"], "technique"),
    "cut and sew":          T(r"\bcut\s?(and|n|&)\s?sew\b", ["%cut and sew%", "%cut & sew%", "%cut n sew%"], "technique"),
    "raw hem":              T(r"\braw\s+hem(med)?\b", ["%raw hem%"], "technique"),
    "drop shoulder":        T(r"\bdrop(ped)?[-\s]shoulders?\b", ["%drop should%", "%dropped should%"], "technique"),
    "heavyweight":          T(r"\bheavy[-\s]?weight\b|\b[23456]\d{2}\s?gsm\b", ["%heavyweight%", "%heavy weight%", "%gsm%"], "technique"),
    "mock neck":            T(r"\bmock[-\s]?neck\b", ["%mock neck%", "%mockneck%"], "technique"),
    # ---- blanks (which blank suppliers makers build on) ----
    "shaka wear":           T(r"\bshaka\s?wear\b", ["%shaka%"], "blank"),
    "los angeles apparel":  T(r"\blos\s+angeles\s+apparel\b|\bla\s+apparel\b", ["%angeles apparel%", "%la apparel%"], "blank"),
    "as colour":            T(r"\bas\s+colou?r\b", ["%as colour%", "%as color%"], "blank"),
    "comfort colors":       T(r"\bcomfort\s+colou?rs\b", ["%comfort color%", "%comfort colour%"], "blank"),
    "gildan":               T(r"\bgildan\b", ["%gildan%"], "blank"),
    "bella canvas":         T(r"\bbella\s?\+?\s?canvas\b", ["%bella%canvas%"], "blank"),
    # ---- product types (the maker product mix over time) ----
    "hoodie":               T(r"\bhoodies?\b", ["%hoodie%"], "product"),
    "crewneck":             T(r"\bcrew\s?necks?\b", ["%crewneck%", "%crew neck%"], "product"),
    "chore jacket":         T(r"\b(chore|work)\s+jackets?\b", ["%chore jacket%", "%work jacket%"], "product"),
    "beanie":               T(r"\bbeanies?\b", ["%beanie%"], "product"),
    "trucker hat":          T(r"\btrucker\s+(hats?|caps?)\b|\bsnapbacks?\b|\bfitted\s+caps?\b", ["%trucker%", "%snapback%", "%fitted cap%"], "product"),
    "tote bag":             T(r"\btote\s?bags?\b", ["%tote%"], "product"),
    "sweatpants":           T(r"\bsweat\s?pants?\b|\bjoggers?\b", ["%sweatpant%", "%sweat pant%", "%jogger%"], "product"),
    "mesh shorts":          T(r"\bmesh\s+shorts?\b", ["%mesh short%"], "product"),
    # ---- brand benchmarks (backtest validation only; known GT breakouts) ----
    "adidas samba":         T(r"\bsambas?\b", ["%samba%"], "brand-benchmark"),
    "adidas taekwondo":     T(r"\btaekwondos?\b", ["%taekwondo%"], "brand-benchmark"),
    "adidas spezial":       T(r"\bspezials?\b", ["%spezial%"], "brand-benchmark"),
    "salomon":              T(r"\bsalomons?\b", ["%salomon%"], "brand-benchmark"),
    "arcteryx":             T(r"\barc.?teryx\b", ["%teryx%"], "brand-benchmark"),
    "birkenstock boston":   T(r"\bbirkenstock\s+bostons?\b|\bbirken\s?bostons?\b", ["%boston%"], "brand-benchmark"),
    "carhartt":             T(r"\bcarhartt\b", ["%carhartt%"], "brand-benchmark"),
    "onitsuka tiger":       T(r"\bonitsuka\b", ["%onitsuka%"], "brand-benchmark"),
    "new balance":          T(r"\bnew\s+balance\b|\bnb\s?(550|990|991|992|2002)\b", ["%new balance%"], "brand-benchmark"),
    "hoka":                 T(r"\bhokas?\b", ["%hoka%"], "brand-benchmark"),
    "yeezy":                T(r"\byeezys?\b", ["%yeezy%"], "brand-benchmark"),
    "yeezy slides":         T(r"\byeezy\s+slides?\b", ["%yeezy slide%"], "brand-benchmark"),
    "dickies":              T(r"\bdickies\b", ["%dickies%"], "brand-benchmark"),
    "rick owens":           T(r"\brick\s+owens\b", ["%rick owen%"], "brand-benchmark"),
    "barbiecore":           T(r"\bbarbie\s?core\b|\bbarbie\s+pink\b", ["%barbie%"], "brand-benchmark"),
}


# Entity -> Google Trends search term, where the raw entity name is a poor
# or ambiguous search. Shared by pull_gtrends.py and pull_gtrends_regions.py.
GT_TERM_OVERRIDES = {
    "arcteryx": "arc'teryx",
    "adidas spezial": "adidas handball spezial",
    "sneakers overall": "sneakers",
    "slides": "slides sandals",
    "mules": "mules shoes",
    "mary janes": "mary jane shoes",
    "baggy": "baggy jeans",
    "flare": "flare jeans",
    "low rise": "low rise jeans",
    "high waisted": "high waisted jeans",
    "wide leg": "wide leg jeans",
    "straight leg": "straight leg jeans",
    "cropped": "cropped pants",
    "pleated": "pleated pants",
    "double knee": "double knee pants",
    "distressed denim": "distressed jeans",
    "patchwork denim": "patchwork jeans",
    "acid wash": "acid wash jeans",
    "light wash": "light wash jeans",
    "dark wash": "dark wash jeans",
    "olive": "olive green",
    "neutrals": "neutral tones",
    "pastels": "pastel colors",
    "monochrome": "monochrome outfit",
    "all black": "all black outfit",
    "western": "western wear",
    "opium style": "opium fashion",
    "mob wife": "mob wife aesthetic",
    "oversized fit": "oversized fit",
    "boxy fit": "boxy fit",
    "dtg": "dtg printing",
    "dtf": "dtf printing",
    "flocking": "flock printing",
    "heavyweight": "heavyweight t shirt",
    "specialty wash": "stone wash",
    "cut and sew": "cut and sew clothing",
    "applique": "applique embroidery",
    "hoodie": "hoodie",
    "chore jacket": "chore jacket",
}


def connect(
    memory_limit="8GB",
    threads=8,
    db_path=None,
    read_only=False,
    load_httpfs=True,
):
    """Open DuckDB for local or remote detector work.

    Local fixtures do not need httpfs and must be able to run in offline or
    sandboxed environments. Remote archive jobs load an already-installed
    extension first, then install it only when DuckDB reports it missing.
    """
    con = (duckdb.connect(db_path, read_only=read_only) if db_path
           else duckdb.connect())
    if load_httpfs:
        try:
            con.execute("LOAD httpfs")
        except duckdb.Error:
            con.execute("INSTALL httpfs")
            con.execute("LOAD httpfs")
    con.execute(f"SET memory_limit='{memory_limit}'; SET threads TO {threads};")
    con.execute("SET enable_progress_bar=false")
    if load_httpfs:
        # Ride through HF 429 windows at the request level instead of failing
        # the whole month scan: one throttled shard retries itself with backoff.
        con.execute("SET http_retries=12; SET http_retry_wait_ms=2000; "
                    "SET http_retry_backoff=2")
    os.makedirs(os.path.join(CACHE_DIR, "duckdb_tmp"), exist_ok=True)
    con.execute(f"SET temp_directory='{os.path.join(CACHE_DIR, 'duckdb_tmp')}'")
    token = os.environ.get("HF_TOKEN")
    if not token:
        tf = os.path.expanduser("~/.cache/huggingface/token")
        if os.path.exists(tf):
            token = open(tf).read().strip()
    if token and load_httpfs:
        con.execute(f"CREATE OR REPLACE SECRET hf (TYPE huggingface, TOKEN '{token}')")
    return con


def timed(con, sql, params=None):
    """Run a query, return (DataFrame, seconds)."""
    t = time.time()
    df = con.execute(sql, params).df() if params else con.execute(sql).df()
    return df, time.time() - t


def month_range(start, end):
    """['2024-01', ...] inclusive, from 'YYYY-MM' strings."""
    y0, m0 = map(int, start.split("-"))
    y1, m1 = map(int, end.split("-"))
    out = []
    y, m = y0, m0
    while (y, m) <= (y1, m1):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def hf_month_glob(kind, ym):
    """kind: 'comments' | 'submissions'; ym: 'YYYY-MM'."""
    y, m = ym.split("-")
    return f"{HF_ROOT}/{kind}/{y}/{m}/*.parquet"


def subset_path(kind, ym):
    return os.path.join(SUBSET_DIR, kind, f"{ym}.parquet")


SUBSET_SELECT = {
    "submissions": ("created_at, subreddit, author, title, selftext, score, "
                    "num_comments, id"),
    "comments": "created_at, subreddit, author, body, score, id, link_id",
}


def build_month(con, kind, ym, force=False):
    """Pull one month of the fashion-sub slice from HF to a local parquet.

    Returns (rows, seconds); skips (returns cached row count) if the file
    already exists.
    """
    out = subset_path(kind, ym)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    if os.path.exists(out) and not force:
        n = con.sql(f"SELECT count(*) FROM read_parquet('{out}')").fetchone()[0]
        return n, 0.0
    subs = ",".join(f"'{s}'" for s in all_subs())
    t = time.time()
    con.execute(f"""
        COPY (
          SELECT {SUBSET_SELECT[kind]}
          FROM read_parquet('{hf_month_glob(kind, ym)}')
          WHERE lower(subreddit) IN ({subs})
        ) TO '{out}.tmp' (FORMAT PARQUET, COMPRESSION zstd)
    """)
    os.replace(f"{out}.tmp", out)
    n = con.sql(f"SELECT count(*) FROM read_parquet('{out}')").fetchone()[0]
    return n, time.time() - t


def subset_view(con, kind, name=None):
    """CREATE VIEW over whatever subset months exist locally. Text column is
    normalized to lower(body) or lower(title || selftext) as `txt`."""
    name = name or kind
    # ????-??.parquet so in-progress .tmp files from a running build never match
    glob = os.path.join(SUBSET_DIR, kind, "????-??.parquet")
    if kind == "submissions":
        txt = "lower(title || ' ' || coalesce(selftext, ''))"
    else:
        txt = "lower(body)"
    con.execute(f"""
        CREATE OR REPLACE VIEW {name} AS
        SELECT *, {txt} AS txt, date_trunc('month', created_at) AS mo,
               lower(subreddit) AS sub
        FROM read_parquet('{glob}')
    """)
    return name


def _load_lexicon(con, entities=None):
    """Materialize the lexicon table (entity, pat, tier) and return the
    combined LIKE prefilter clause."""
    lex = LEXICON if entities is None else {e: LEXICON[e] for e in entities}
    con.execute("CREATE OR REPLACE TABLE lexicon (entity VARCHAR, pat VARCHAR, tier VARCHAR)")
    con.executemany("INSERT INTO lexicon VALUES (?, ?, ?)",
                    [(e, d["pat"], d["tier"]) for e, d in lex.items()])
    pres = sorted({p for d in lex.values() for p in d["pre"]})
    return " OR ".join(f"txt LIKE '{p}'" for p in pres)


def mentions(con, view, entities=None):
    """Monthly per-entity series: n, n_authors, n_subs, n_niche, avg_score."""
    prefilters = _load_lexicon(con, entities)
    niche = ",".join(f"'{s}'" for s in NICHE_SUBS)
    core = ",".join(f"'{s}'" for s in SUBREDDITS)
    sql = f"""
        CREATE OR REPLACE TABLE mentions AS
        WITH src AS (
          SELECT txt, sub, mo, author, score
          FROM {view}
          WHERE sub IN ({core}) AND ({prefilters})
        )
        SELECT l.entity, s.mo,
               count(*) AS n,
               count(DISTINCT s.author) AS n_authors,
               count(DISTINCT s.sub) AS n_subs,
               count(DISTINCT CASE WHEN s.sub IN ({niche}) THEN s.sub END) AS n_niche,
               avg(s.score) AS avg_score
        FROM src s JOIN lexicon l ON regexp_matches(s.txt, l.pat)
        GROUP BY 1, 2
    """
    _, secs = timed(con, sql)
    return con.sql("SELECT * FROM mentions ORDER BY entity, mo").df(), secs


def features(con):
    """Momentum, acceleration, diffusion, trailing z-score over mentions.

    Row counts are normalized by the month's total subset volume first so
    archive gaps and sub growth do not read as trend growth.
    """
    con.execute("""
        CREATE OR REPLACE TABLE feats AS
        WITH tot AS (
          SELECT mo, sum(n) AS n_tot FROM mentions GROUP BY 1
        ),
        base AS (
          SELECT m.*, 10000.0 * m.n / t.n_tot AS rate
          FROM mentions m JOIN tot t USING (mo)
        )
        SELECT *,
          rate - lag(rate) OVER w AS d1,
          (rate - lag(rate) OVER w)
            - (lag(rate) OVER w - lag(rate, 2) OVER w) AS accel,
          avg(rate) OVER (PARTITION BY entity ORDER BY mo
                          ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) AS ma3,
          (rate - avg(rate) OVER tz) / nullif(stddev_samp(rate) OVER tz, 0)
            AS z_trailing,
          n_subs - lag(n_subs, 3) OVER w AS diffusion_d3
        FROM base
        WINDOW
          w AS (PARTITION BY entity ORDER BY mo),
          tz AS (PARTITION BY entity ORDER BY mo
                 ROWS BETWEEN 12 PRECEDING AND 1 PRECEDING)
    """)
    return con.sql("SELECT * FROM feats ORDER BY entity, mo").df()


def maker_mentions(con, view, entities=None):
    """Monthly per-entity series split by signal group: founder, production,
    resale, consumer (core subs), regional. share_of_grp = an entity's slice
    of that group's lexicon mentions that month, i.e. the group's mindshare
    mix (founders: what they bet on; resale: what sells; production: which
    techniques shops run).
    """
    prefilters = _load_lexicon(con, entities)
    group_case = " ".join(
        f"WHEN s.sub = '{sub}' THEN '{grp}'"
        for sub, grp in SIGNAL_GROUPS.items())
    core = ",".join(f"'{s}'" for s in SUBREDDITS if s not in SIGNAL_GROUPS)
    sql = f"""
        CREATE OR REPLACE TABLE maker_mentions AS
        WITH src AS (
          SELECT l.entity, l.tier,
                 CASE {group_case}
                      WHEN s.sub IN ({core}) THEN 'consumer'
                      ELSE 'regional' END AS grp,
                 s.mo, s.author
          FROM (SELECT txt, sub, mo, author FROM {view}
                WHERE {prefilters}) s
          JOIN lexicon l ON regexp_matches(s.txt, l.pat)
        ),
        counts AS (
          SELECT entity, tier, grp, mo,
                 count(*) AS n, count(DISTINCT author) AS n_authors
          FROM src GROUP BY 1, 2, 3, 4
        )
        SELECT *,
          n / sum(n) OVER (PARTITION BY grp, mo) AS share_of_grp
        FROM counts
    """
    _, secs = timed(con, sql)
    return con.sql("SELECT * FROM maker_mentions ORDER BY entity, grp, mo").df(), secs


def maker_lead(con, grp="founder", min_n=3):
    """Per entity: first month it clears min_n in the given signal group vs
    in the core consumer subs. lead_months > 0 means that group was on it
    first (supply led demand)."""
    return con.sql(f"""
        WITH firsts AS (
          SELECT entity, tier, grp, min(mo) AS first_mo
          FROM maker_mentions WHERE n >= {min_n}
          GROUP BY 1, 2, 3
        )
        SELECT m.entity, m.tier, m.first_mo AS {grp}_first,
               c.first_mo AS consumer_first,
               datediff('month', m.first_mo, c.first_mo) AS lead_months
        FROM firsts m
        JOIN firsts c ON c.entity = m.entity AND c.grp = 'consumer'
        WHERE m.grp = '{grp}'
        ORDER BY lead_months DESC NULLS LAST
    """).df()


def regional_mentions(con, view, entities=None):
    """Monthly per-entity per-region series over the regional subs, plus a
    'Core (US-centric)' bucket for the main subs. First month an entity
    clears min volume in each region gives lead/lag across geographies."""
    prefilters = _load_lexicon(con, entities)
    region_case = " ".join(
        f"WHEN s.sub = '{sub}' THEN '{region}'"
        for sub, region in REGIONAL_SUBS.items())
    sql = f"""
        CREATE OR REPLACE TABLE regional_mentions AS
        WITH src AS (
          SELECT txt, sub, mo, author FROM {view} WHERE {prefilters}
        )
        SELECT l.entity,
               CASE {region_case} ELSE 'Core (US-centric)' END AS region,
               s.mo, count(*) AS n, count(DISTINCT s.author) AS n_authors
        FROM src s JOIN lexicon l ON regexp_matches(s.txt, l.pat)
        GROUP BY 1, 2, 3
    """
    _, secs = timed(con, sql)
    return con.sql("SELECT * FROM regional_mentions ORDER BY entity, region, mo").df(), secs


def region_first_seen(con, min_n=3):
    """Per entity and region: first month with at least min_n mentions,
    and each region's lead vs the core bucket (negative = region led)."""
    return con.sql(f"""
        WITH firsts AS (
          SELECT entity, region, min(mo) AS first_mo
          FROM regional_mentions WHERE n >= {min_n}
          GROUP BY 1, 2
        )
        SELECT f.entity, f.region, f.first_mo,
               datediff('month', c.first_mo, f.first_mo) AS months_vs_core
        FROM firsts f
        LEFT JOIN firsts c ON c.entity = f.entity
                          AND c.region = 'Core (US-centric)'
        ORDER BY f.entity, f.first_mo
    """).df()


def correlations(con, min_months=6, min_abs_corr=0.4):
    """Co-movement and lead/lag between entities, from monthly rate changes.

    Correlating month-over-month CHANGES (not levels) avoids the everything-
    grows-together inflation. For each qualifying pair also finds the lag
    in [-6, 6] months that maximizes correlation: positive best_lag means
    entity a moves first and b follows.

    Writes table entity_corr(a, b, months, corr, best_lag, lag_corr).
    """
    import pandas as pd
    piv = (con.sql("SELECT entity, mo, rate FROM feats").df()
           .pivot(index="mo", columns="entity", values="rate")
           .sort_index())
    chg = piv.diff()
    cols = [c for c in chg.columns if chg[c].notna().sum() >= min_months]
    chg = chg[cols]
    rows = []
    for i, a in enumerate(cols):
        for b in cols[i + 1:]:
            pair = chg[[a, b]].dropna()
            if len(pair) < min_months:
                continue
            c0 = pair[a].corr(pair[b])
            if pd.isna(c0) or abs(c0) < min_abs_corr:
                continue
            best_lag, best_c = 0, c0
            for lag in range(-6, 7):
                if lag == 0:
                    continue
                p = pd.concat([chg[a].shift(lag), chg[b]], axis=1).dropna()
                if len(p) >= min_months:
                    c = p.iloc[:, 0].corr(p.iloc[:, 1])
                    if not pd.isna(c) and abs(c) > abs(best_c):
                        best_lag, best_c = lag, c
            rows.append((a, b, len(pair), round(float(c0), 3),
                         int(best_lag), round(float(best_c), 3)))
    corr_df = pd.DataFrame(
        rows, columns=["a", "b", "months", "corr", "best_lag", "lag_corr"])
    con.register("corr_df", corr_df)
    con.execute("CREATE OR REPLACE TABLE entity_corr AS SELECT * FROM corr_df")
    return corr_df


def lifecycle(con):
    """Stage every entity from its latest features plus the Google Trends
    breakout label: emerging / accelerating / mainstream / declining / flat.
    Writes table lifecycle and returns it."""
    con.execute("""
        CREATE OR REPLACE TABLE lifecycle AS
        WITH latest AS (
          SELECT f.*, l.tier,
                 row_number() OVER (PARTITION BY f.entity ORDER BY f.mo DESC) rn
          FROM feats f JOIN lexicon l USING (entity)
        ), lat AS (SELECT * FROM latest WHERE rn = 1),
        gt AS (SELECT entity, min(mo) AS breakout_mo FROM gtrends
               WHERE search_interest >= 50 GROUP BY 1)
        SELECT lat.entity, lat.tier, lat.mo, lat.n, lat.rate,
               round(lat.z_trailing, 2) AS z, round(lat.accel, 2) AS accel,
               lat.n_subs, gt.breakout_mo IS NOT NULL AS gt_mainstream,
               CASE
                 WHEN lat.z_trailing > 1.5 AND lat.accel > 0
                      AND lat.n <= 500 THEN 'emerging'
                 WHEN lat.z_trailing > 1 AND lat.accel > 0 THEN 'accelerating'
                 WHEN lat.z_trailing < -1 THEN 'declining'
                 WHEN lat.n > 500 OR gt.breakout_mo IS NOT NULL THEN 'mainstream'
                 ELSE 'flat'
               END AS stage
        FROM lat LEFT JOIN gt USING (entity)
    """)
    return con.sql("SELECT * FROM lifecycle ORDER BY stage, z DESC NULLS LAST").df()


def watchlist(con, asof=None, min_n=10, max_n=2000, exclude_tiers=("brand-benchmark",)):
    """Entities accelerating right now but still below mainstream volume.

    early_signal = z_trailing weighted toward positive acceleration and
    rising diffusion, gated to the still-niche volume band. Brand benchmarks
    are excluded by default; the interest is category-level trends.
    """
    asof_filter = f"AND mo <= TIMESTAMP '{asof}-01'" if asof else ""
    tier_filter = ""
    if exclude_tiers:
        excl = ",".join(f"'{t}'" for t in exclude_tiers)
        tier_filter = f"AND l.tier NOT IN ({excl})"
    return con.sql(f"""
        WITH latest AS (
          SELECT f.*, l.tier,
                 row_number() OVER (PARTITION BY f.entity ORDER BY f.mo DESC) rn
          FROM feats f JOIN lexicon l USING (entity)
          WHERE f.n >= {min_n} {asof_filter} {tier_filter}
        )
        SELECT entity, tier, mo, n, n_subs, n_niche, rate, d1, accel,
               z_trailing, diffusion_d3,
               round(coalesce(z_trailing, 0)
                     + 2 * (accel > 0)::INT * least(coalesce(z_trailing,0), 2)
                     + (diffusion_d3 > 0)::INT, 2) AS early_signal
        FROM latest
        WHERE rn = 1 AND n <= {max_n}
        ORDER BY early_signal DESC NULLS LAST
    """).df()
