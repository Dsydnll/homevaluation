"""propertyvalues.uk drill-down pre-compute (stage 2).

usage: drilldown.py <sales source: duckdb file or pp-complete csv> <council lookup json> <to YYYY-MM> <out dir>
                    [--test-area BH] [--fa floor_areas.parquet] [--threads 2] [--mem 3GB]

Sales source
  *.duckdb : a database with table `sales` (id, price, d, ym, pc, t, nb, la, town, pcd, sector, ...) already
             filtered to standard sales; optional table `fa` (id, fa m2). Opened READ ONLY.
  *.csv(.gz): HM Land Registry pp-complete (16 columns, no header). Filtered here to category A, types D/S/T/F,
             price >= 10,000, record status not D.
Council lookup json
  { "<council name as in Land Registry>": {"county": "...", "region": "...", "council": "<current name, optional>"} }
  Keys are matched case-insensitively ("&" = "and", spaces collapsed). "council" renames historic councils
  (e.g. "WEST DORSET" -> "Dorset"). Unmatched councils keep their own name and get county/region "Unknown".
Levels: country > region > county > council > town; country > region > postcode area > district > sector.
Output: <out>/areas/<level>/<slug>.json, areas.parquet, index.json, run_stats.json. Schema: README-drilldown.md.
"""
from plain_first import plain_first  # noqa: E402 (PM 10.12)
import argparse, gc, json, math, os, re, sys, time

import duckdb

T_START = time.time()

# ---------------------------------------------------------------- args
ap = argparse.ArgumentParser()
ap.add_argument("src")
ap.add_argument("lookup")
ap.add_argument("to")
ap.add_argument("out")
ap.add_argument("--test-area", default=None, help="postcode area letters, e.g. BH: only areas with sales in it are written")
ap.add_argument("--fa", default=None, help="parquet/csv with id, fa (EPC floor area m2) for a csv source")
ap.add_argument("--threads", type=int, default=2)
ap.add_argument("--mem", default="3GB", help="DuckDB memory_limit")
ap.add_argument("--chunk", type=int, default=1500, help="areas per write chunk")
ap.add_argument("--pub", default=None, help="(02.12) publication date of the Land Registry file, YYYY-MM-DD (default: the file's date)")
ap.add_argument("--repeat", action="store_true", help="(PM 02.12) also write repeat.json: repeat-sales changes over 5, 10 years and since 1995")
ap.add_argument("--levels", default=None, help="(02.12) comma list: build only these levels (e.g. sector); index and repeat files get a -partial suffix")
ap.add_argument("--parts", type=int, default=1, help="(02.12) build the sector level in this many key ranges (less temp disk)")
ap.add_argument("--repeat-only", action="store_true", help="write repeat.json only (no area files)")
ap.add_argument("--psm-study2", action="store_true", help="(PM 02.12) price per m2 pre-switch checks, back-tested monthly against repeat sales; writes psm-study2.json only")
ap.add_argument("--psm-size", action="store_true", help="(Tim 03.12) with --psm-monthly: also write psm-size/<level>/<slug>.json, price per m2 by floor area")
ap.add_argument("--psm-monthly", action="store_true", help="(Tim 02.12, experiment) write psm-monthly/<level>/<slug>.json and psm-study.json only")
A = ap.parse_args()

if not re.fullmatch(r"\d{4}-\d{2}", A.to):
    sys.exit("to must be YYYY-MM")
TO_Y, TO_M = int(A.to[:4]), int(A.to[5:])
TO = TO_Y * 12 + TO_M - 1          # month index (year*12 + month-1)
M0 = 1995 * 12                     # series start 1995-01
if TO - 131 < M0 + 12:
    sys.exit("to must be 2006-12 or later (10-year window must not overlap 1995)")
OUT = os.path.abspath(A.out)
os.makedirs(OUT, exist_ok=True)
TEST = A.test_area.upper() if A.test_area else None


def ym(mi):
    return f"{mi // 12}-{mi % 12 + 1:02d}"


def peak_mem_mb():
    """Peak resident memory of this process (DuckDB runs in-process)."""
    try:
        import resource  # Linux / macOS
        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(r / 1024 if sys.platform != "darwin" else r / 1048576)
    except ImportError:
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
        return round(pmc.PeakWorkingSetSize / 1048576)


STEPS = {}


def step(name, t0):
    STEPS[name] = round(time.time() - t0, 1)
    print(f"  {name}: {STEPS[name]}s  (peak mem {peak_mem_mb()} MB)", flush=True)


# ---------------------------------------------------------------- names, slugs, tiers
SMALL = {"and", "of", "upon", "on", "the", "in", "under", "by", "le", "next", "with", "en", "cum", "at", "sea", "super", "de"}


def title(s):
    if s is None:
        return None
    if s != s.upper():          # already mixed case (e.g. from the ONS lookup)
        return s
    out = []
    for i, w in enumerate(s.lower().split(" ")):
        parts = []
        for j, p in enumerate(w.split("-")):
            if (i or j) and p in SMALL:
                parts.append(p)
            else:
                parts.append(p[:1].upper() + p[1:])
        out.append("-".join(parts))
    return " ".join(out)


def slugify(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def tier(*ns):
    ns = [n or 0 for n in ns]
    m = min(ns)
    return "ok" if m >= 120 else "low" if m >= 30 else "very_low"


def r0(v):
    return None if v is None else int(v + 0.5) if v >= 0 else -int(-v + 0.5)


def pct(a, b):
    if a is None or b is None or b == 0:
        return None
    return round((a / b - 1) * 100, 1)


# registration completeness by months since the sale month (TO = 1 month), linear between the published points
COMP_PTS = [(0, 0.0), (1, 0.31), (2, 0.62), (6, 0.82), (12, 0.98), (13, 1.0)]


def completeness(lag):
    if lag >= 13:
        return 1.0
    for (a, ca), (b, cb) in zip(COMP_PTS, COMP_PTS[1:]):
        if a <= lag <= b:
            return ca + (cb - ca) * (lag - a) / (b - a)
    return 1.0


PROV = [round(completeness(TO - mi + 1), 2) for mi in range(TO - 11, TO + 1)]   # oldest first
CMP12 = round(sum(PROV) / 12, 3)

# ---------------------------------------------------------------- connect
print(f"drilldown: src={A.src} to={A.to} test_area={TEST} threads={A.threads} mem={A.mem}", flush=True)
# file-backed work database (compressed storage, can exceed RAM on the national run); removed at the end
WORKDB = os.path.join(OUT, "_drilldown_work.duckdb")
for f_ in (WORKDB, WORKDB + ".wal"):
    if os.path.exists(f_):
        os.remove(f_)
con = duckdb.connect(WORKDB)
tmp = os.path.join(OUT, "_duckdb_tmp").replace("\\", "/")
con.sql(f"SET threads TO {A.threads}")
con.sql(f"SET memory_limit = '{A.mem}'")
con.sql(f"SET temp_directory = '{tmp}'")
con.sql("SET preserve_insertion_order = false")
q = con.sql


def rows(sql, params=None):
    return con.execute(sql, params or []).fetchall()


# ---------------------------------------------------------------- lookup
def norm(s):
    return re.sub(r"\s+", " ", s.replace("&", " AND ").upper()).strip()


with open(A.lookup, encoding="utf-8") as f:
    LK = json.load(f)
lk_rows = [(norm(k), v.get("council") or k, v.get("county") or "Unknown", v.get("region") or "Unknown") for k, v in LK.items()]
q("create table lk (raw varchar, council varchar, county varchar, region varchar)")
con.executemany("insert into lk values (?,?,?,?)", lk_rows)

# ---------------------------------------------------------------- base table s
t0 = time.time()
src = A.src.replace("\\", "/")
REPEAT = A.repeat or A.repeat_only
NEED_ADDR = REPEAT or A.psm_study2
import datetime as _dt
PUB = A.pub or _dt.date.fromtimestamp(os.path.getmtime(A.src)).isoformat()
# (PM 02.12) the same home: postcode + flat/unit + house number/name + street, normalised (upper case, punctuation to spaces); null without
ADDR_N = lambda x: f"trim(regexp_replace(regexp_replace(upper(coalesce({x}, '')), '[^A-Z0-9 ]', ' ', 'g'), ' +', ' ', 'g'))"
ADDR = (f"case when paon is null then null else hash(replace(upper(coalesce(pc, '')), ' ', '') || '|' || {ADDR_N('saon')} || '|' || "
        f"{ADDR_N('paon')} || '|' || {ADDR_N('street')}) end") if NEED_ADDR else "null::ubigint"
if src.lower().endswith(".duckdb"):
    q(f"ATTACH '{src}' AS src (READ_ONLY)")
    has_fa = rows("select count(*) from duckdb_tables() where database_name='src' and table_name='fa'")[0][0] > 0
    raw = ("select id, price, d, pc, t, nb, la, town, nullif(trim(pcd),'') pcd, nullif(trim(sector),'') sector, "
           f"{ADDR} addr from src.main.sales")
    fa_src = "src.main.fa" if has_fa else None
else:
    cols = ("{'id':'VARCHAR','price':'BIGINT','d':'TIMESTAMP','pc':'VARCHAR','t':'VARCHAR','nb':'VARCHAR','dur':'VARCHAR',"
            "'paon':'VARCHAR','saon':'VARCHAR','street':'VARCHAR','loc':'VARCHAR','town':'VARCHAR','la':'VARCHAR',"
            "'county':'VARCHAR','cat':'VARCHAR','st':'VARCHAR'}")
    raw = f"""select id, price, d::date d, upper(trim(pc)) pc, t, nb, la, town, {ADDR} addr,
        nullif(regexp_extract(upper(trim(pc)), '^([A-Z]{{1,2}}[0-9][0-9A-Z]?) ', 1), '') pcd,
        nullif(regexp_extract(upper(trim(pc)), '^([A-Z]{{1,2}}[0-9][0-9A-Z]? [0-9])[A-Z]{{2}}$', 1), '') sector
      from read_csv('{src}', header=false, columns={cols}, quote='"')
      where cat = 'A' and t in ('D','S','T','F') and price >= 10000 and coalesce(st, 'A') <> 'D'"""
    fa_src = None
    if A.fa:
        fp = A.fa.replace("\\", "/")
        fa_src = f"read_parquet('{fp}')" if fp.endswith(".parquet") else f"read_csv('{fp}')"

q(f"""create table s0 as
  select r.id, r.price::integer price, (year(r.d) * 12 + month(r.d) - 1)::integer mi, r.t, r.nb, r.la,
    regexp_replace(upper(trim(r.la)), '\\s+', ' ', 'g') la_n, nullif(upper(trim(r.town)), '') town,
    nullif(regexp_extract(r.pc, '^([A-Z]{{1,2}})[0-9]', 1), '') pa, r.pcd, r.sector, r.addr
  from ({raw}) r where (year(r.d) * 12 + month(r.d) - 1) <= {TO} and r.d >= date '1995-01-01'""")
# lookup join on normalised council name
q("update s0 set la_n = regexp_replace(replace(la_n, '&', ' AND '), '\\s+', ' ', 'g')")
unmatched = rows("select la, count(*) from s0 anti join lk on lk.raw = s0.la_n group by 1 order by 2 desc")
if unmatched:
    print("  WARNING councils missing from lookup (county/region = Unknown):", unmatched[:20], flush=True)
# town key = post town + postcode area (post town names repeat across the country, e.g. NEWPORT NP / PO / TF);
# a fragment of a town under another postcode area with < 100 sales and < 2% of that town's sales is folded
# into the town's main postcode area (it is a mis-keyed record, not a second town). (02.12) Sales with no postcode are folded too.
q("""create table tk as
  with c as (select town, pa, count(*) n from s0 where town is not null group by all),
       t as (select town, sum(n) tn, arg_max(pa, n) main from c group by town)
  select c.town, c.pa, case when c.pa is not null and (c.n >= 100 or c.n >= 0.02 * t.tn) then c.town || '|' || c.pa
                            else c.town || '|' || coalesce(t.main, '') end k
  from c join t using (town)""")
ED = ", any_value(epc_date) ed" if A.psm_study2 else ""
fa_join = f"left join (select id, any_value(fa) fa{ED} from {fa_src} where fa between 15 and 1000 group by id) f on f.id = s0.id" if fa_src else ""
fa_col = "f.fa" if fa_src else "null::double"
# (PM 02.12) certificate month index: certificates lodged long before the sale may miss extensions
EMI_COL = ", (year(f.ed) * 12 + month(f.ed) - 1)::integer emi" if (A.psm_study2 and fa_src) else ""
q(f"""create table s as
  select s0.price, s0.mi, s0.t, s0.nb, {fa_col} fa{EMI_COL}, s0.addr,
    'England and Wales' k0, coalesce(lk.region, 'Unknown') k1, coalesce(lk.county, 'Unknown') k2,
    coalesce(lk.council, s0.la) k3, tk.k k4, s0.pa k5, s0.pcd k6, s0.sector k7
  from s0 left join lk on lk.raw = s0.la_n
  left join tk on tk.town = s0.town and tk.pa is not distinct from s0.pa
  {fa_join}""")
q("drop table s0")
N_ROWS, N_FA = rows("select count(*), count(fa) from s")[0]
print(f"  sales rows to {A.to}: {N_ROWS:,} | with floor area: {N_FA:,}", flush=True)
step("load", t0)

# ---------------------------------------------------------------- levels and areas
LEVELS = [  # (level name, column, primary parent level)
    ("country", "k0", None), ("region", "k1", "country"), ("county", "k2", "region"), ("council", "k3", "county"),
    ("town", "k4", "council"), ("postcode-area", "k5", "region"), ("district", "k6", "postcode-area"),
    ("sector", "k7", "district")]
RUN_LEVELS = [x for x in LEVELS if not A.levels or x[0] in A.levels.split(",")]
PARTIAL = "-partial" if A.levels else ""
COL = {l: c for l, c, _ in LEVELS}
PARENT = {l: p for l, _, p in LEVELS}
# which higher levels we record (modal by number of sales) for each level: breadcrumbs and cross-links
UPS = {"country": [], "region": ["country"], "county": ["region", "country"],
       "council": ["county", "region", "country"], "town": ["council", "county", "region", "country"],
       "postcode-area": ["region", "country"],
       "district": ["postcode-area", "town", "council", "county", "region", "country"],
       "sector": ["district", "postcode-area", "town", "council", "county", "region", "country"]}
POSTCODE_LEVELS = {"postcode-area", "district", "sector"}

t0 = time.time()
FILT = {}
if TEST:
    for lv, col, _ in LEVELS:
        FILT[lv] = f"and {col} in (select distinct {col} from s where k5 = '{TEST}')" if lv != "country" else ""
else:
    FILT = {lv: "" for lv, _, _ in LEVELS}

AREAS = {}   # level -> key -> dict(name, slug, n12)
for lv, col, _ in LEVELS:
    rs = rows(f"select {col}, count(*) filter (where mi > {TO} - 12) from s where {col} is not null {FILT[lv]} group by 1 order by 1")
    names = {}
    for k, n12 in rs:
        if lv == "town":
            nm = title(k.split("|")[0])
        elif lv in POSTCODE_LEVELS:
            nm = k
        else:
            nm = title(k)
        names[k] = [nm, n12]
    # slugs, unique within the level
    base = {}
    for k, (nm, _) in names.items():
        base.setdefault(slugify(nm), []).append(k)
    out = {}
    tot = {k: n for k, n in rows(f"select {col}, count(*) from s where {col} is not null group by 1")} if lv == "town" else {}
    for b, ks in base.items():
        if lv == "town":  # (02.12) the town with the most sales keeps the bare name (leeds, newport); the others add the postcode area
            ks = sorted(ks, key=lambda k: -tot.get(k, 0))
        for k in ks:
            sl = b
            if len(ks) > 1 and lv == "town" and k != ks[0]:
                sl = f"{b}-{slugify(k.split('|')[1] or 'x')}"
            if sl in out.values() or (len(ks) > 1 and lv != "town"):
                sl = f"{b}-{slugify(k)}" if slugify(k) != b else f"{b}-{ks.index(k) + 1}"
            out[k] = sl
    AREAS[lv] = {k: {"name": names[k][0], "slug": out[k], "n12": names[k][1]} for k in names}
print("  areas:", {lv: len(v) for lv, v in AREAS.items()}, flush=True)

# modal ancestors
UP = {lv: {} for lv, _, _ in LEVELS}
for lv, col, _ in LEVELS:
    for hl in UPS[lv]:
        hc = COL[hl]
        for k, h in rows(f"""select k, h from (
              select {col} k, {hc} h, row_number() over (partition by {col} order by count(*) desc, {hc}) rn
              from s where {col} is not null and {hc} is not null {FILT[lv]} group by {col}, {hc}) where rn = 1"""):
            UP[lv].setdefault(k, {})[hl] = h
# children: primary parent links, plus districts under their modal town
CHILD = {lv: {} for lv, _, _ in LEVELS}
for lv, _, _ in LEVELS:
    for k in AREAS[lv]:
        links = [(PARENT[lv], UP[lv].get(k, {}).get(PARENT[lv]))] if PARENT[lv] else []
        if lv == "district":
            links.append(("town", UP[lv].get(k, {}).get("town")))
        for pl, pk in links:
            if pk is not None and pk in AREAS[pl]:
                CHILD[pl].setdefault(pk, {}).setdefault(lv, []).append(k)
step("areas+hierarchy", t0)


def ref(lv, k):
    a = AREAS[lv].get(k)
    return None if a is None else f"{lv}/{a['slug']}"


def breadcrumb(lv, k):
    """Top-down list of [level, slug, name]: admin chain, then for postcode levels the modal town and the district."""
    up = UP[lv].get(k, {})
    chain = []
    if lv in POSTCODE_LEVELS:
        if lv == "postcode-area":
            order = ["country", "region"]
        else:
            order = ["country", "region", "county", "council", "town"] + (["district"] if lv == "sector" else [])
    else:
        order = [x for x in ["country", "region", "county", "council"] if x in up]
    for hl in order:
        hk = up.get(hl)
        if hk is not None and hk in AREAS[hl]:
            a = AREAS[hl][hk]
            if not chain or chain[-1][1] != a["slug"] or chain[-1][0] != hl:
                chain.append([hl, a["slug"], a["name"]])
    return chain


# ---------------------------------------------------------------- per-level figures
TYPES = ["A", "D", "S", "T", "F"]
NB = ["A", "Y", "N"]
NM = TO - M0 + 1
YEARS = list(range(1995, TO_Y + 1))
LR_W = [1, 5, 10, 95]
os.makedirs(os.path.join(OUT, "areas"), exist_ok=True)
PQ = []      # areas.parquet rows
INDEX = []
SIZES = []


import pyarrow as pa_, pyarrow.parquet as pq_
schema = pa_.schema([("level", pa_.string()), ("slug", pa_.string()), ("name", pa_.string()), ("parent", pa_.string()),
                     ("fs", pa_.string()), ("t", pa_.string()), ("nb", pa_.string()), ("g", pa_.string()), ("w", pa_.int16()),
                     ("n", pa_.int32()), ("md", pa_.int64()), ("mn", pa_.int64()), ("tm", pa_.int64()), ("q1", pa_.int64()),
                     ("q3", pa_.int64()), ("n_p", pa_.int32()), ("md_p", pa_.int64()), ("mn_p", pa_.int64()), ("tm_p", pa_.int64()),
                     ("chg_md", pa_.float32()), ("chg_mn", pa_.float32()), ("chg_tm", pa_.float32()), ("chg_n", pa_.float32()),
                     ("cagr", pa_.float32()), ("tier", pa_.string())])
PQW = pq_.ParquetWriter(os.path.join(OUT, "areas.parquet"), schema, compression="zstd")
N_PQ = 0
def flush_pq():  # (02.12) stream parquet rows per chunk: holding ~1M row dicts to the end ran the 11 GB box out of memory
    global N_PQ
    if PQ:
        PQW.write_table(pa_.Table.from_pylist(PQ, schema=schema))
        N_PQ += len(PQ)
        PQ.clear()


def build_level(lv, col, part=None):
    """part = (lo, hi): only the areas whose key is in that range (sectors in parts, so DuckDB's spill fits the disk)"""
    t0 = time.time()
    flt = FILT[lv] + (f" and {col} between '{part[0]}' and '{part[1]}'" if part else "")
    q(f"create or replace temp view x as select {col} k, mi, price, t, nb, fa from s where {col} is not null {flt}")
    # 1. last 12 months vs previous 12, by type x new-build (A = all), trimmed mean drops floor(2.5% n) each end
    q(f"""create or replace temp table r_h as
      with b as (select k, price, t, nb, (mi > {TO} - 12) c from x where mi > {TO} - 24),
      e as (select k, price, c, t tk, nb nk from b union all select k, price, c, t, 'A' from b
            union all select k, price, c, 'A', nb from b union all select k, price, c, 'A', 'A' from b),
      r as (select *, row_number() over (partition by k, tk, nk, c order by price) rn,
                      count(*) over (partition by k, tk, nk, c) nn from e)
      select k, tk, nk, c, count(*) n, median(price) md, avg(price) mn,
        avg(price) filter (where rn > floor(nn * 0.025) and rn <= nn - floor(nn * 0.025)) tm
      from r group by all""")
    # 2. monthly: median, count, pooled 3-month median (sales of m-2..m)
    q(f"""create or replace temp table r_m as
      with e as (select k, mi, price, t tk from x union all select k, mi, price, 'A' from x),
      m as (select k, tk, mi, count(*) n, median(price) md from e group by all),
      r as (select k, tk, mi + o mi, median(price) r3 from e, range(3) g(o) where mi + o <= {TO} group by all),
      -- (PM 02.12) means for the Average | Median switch, and 12-month pooled figures for the long chart tabs: window frames over
      -- months (RANGE: every sale of a month sees the same frame), so nothing is copied 12 times
      w as (select k, tk, mi,
              avg(price) over (partition by k, tk order by mi range between 2 preceding and current row) a3,
              median(price) over (partition by k, tk order by mi range between 11 preceding and current row) r12,
              avg(price) over (partition by k, tk order by mi range between 11 preceding and current row) a12 from e),
      wm as (select k, tk, mi, any_value(a3) a3, any_value(r12) r12, any_value(a12) a12 from w group by all),
      mm as (select k, tk, mi, avg(price) mn from e group by all)
      select coalesce(m.k, r.k) k, coalesce(m.tk, r.tk) tk, coalesce(m.mi, r.mi) mi, m.n, m.md, r.r3, mm.mn, wm.a3, wm.r12, wm.a12
      from m full join r on m.k = r.k and m.tk = r.tk and m.mi = r.mi
      left join mm on mm.k = coalesce(m.k, r.k) and mm.tk = coalesce(m.tk, r.tk) and mm.mi = coalesce(m.mi, r.mi)
      left join wm on wm.k = coalesce(m.k, r.k) and wm.tk = coalesce(m.tk, r.tk) and wm.mi = coalesce(m.mi, r.mi)""")
    # 3. calendar years
    q(f"""create or replace temp table r_y as
      with e as (select k, mi, price, t tk from x union all select k, mi, price, 'A' from x)
      select k, tk, mi // 12 y, count(*) n, median(price) md, avg(price) mn from e group by all""")
    # 4. price per m2 (sales with a matched EPC floor area), all / houses / flats
    q(f"""create or replace temp table r_p as
      with b as (select k, price / fa v, case when t = 'F' then 'F' else 'H' end g, (mi > {TO} - 12) c
                 from x where fa > 0 and mi > {TO} - 24),
      e as (select k, v, g, c from b union all select k, v, 'A', c from b)
      select k, g, c, count(*) n, median(v) md, quantile_cont(v, 0.25) q1, quantile_cont(v, 0.75) q3,
        -- (Tim 03.12) averages lead: trimmed average price per m2 (top and bottom 2.5% left out)
        avg(v) filter (where v between lo and hi) tm
      from e join (select k k2, g g2, c c2, quantile_cont(v, 0.025) lo, quantile_cont(v, 0.975) hi from e group by all) qq on qq.k2 = e.k and qq.g2 = e.g and qq.c2 = e.c
      group by k, g, c""")
    # 4b. (Tim 02.12) THE 1-year change, price per m2: by type of existing home (D/S/T/F), all existing homes (E), all homes (A)
    q(f"""create or replace temp table r_py as
      with b as (select k, t, nb, price / fa v, (mi > {TO} - 12) c from x where fa > 0 and mi > {TO} - 24),
      e as (select k, t g, c, v from b where nb = 'N' union all select k, 'E', c, v from b where nb = 'N'
            union all select k, 'A', c, v from b),
      r as (select *, row_number() over (partition by k, g, c order by v) rn, count(*) over (partition by k, g, c) nn from e)
      select k, g, c, count(*) n, median(v) md,
        avg(v) filter (where nn < 40 or (rn > floor(nn * 0.025) and rn <= nn - floor(nn * 0.025))) tm from r group by all
      union all
      select k, 'W' || t, true, count(*), null, null from x where nb = 'N' and mi between {2016 * 12} and {TO} - 12 group by k, t""")
    # 5. long-run: 12-month windows ending TO, TO-1y, TO-5y, TO-10y, and calendar 1995
    q(f"""create or replace temp table r_l as
      with b as (select k, price, t, case when mi > {TO} - 12 then 0 when mi between {TO} - 23 and {TO} - 12 then 1
                   when mi between {TO} - 71 and {TO} - 60 then 5 when mi between {TO} - 131 and {TO} - 120 then 10
                   when mi between {M0} and {M0 + 11} then 95 end w from x),
      e as (select k, price, t tk, w from b where w is not null union all select k, price, 'A', w from b where w is not null),
      r as (select *, row_number() over (partition by k, tk, w order by price) rn, count(*) over (partition by k, tk, w) nn from e)
      -- (Tim 02.12, averages by default) tm = the trimmed average (top and bottom 2.5% left out, as the headline average)
      select k, tk, w, count(*) n, median(price) md,
        avg(price) filter (where rn > floor(nn * 0.025) and rn <= nn - floor(nn * 0.025)) tm from r group by all""")
    step(f"{lv}: sql", t0)

    t1 = time.time()
    keys = [k for k in sorted(AREAS[lv]) if not part or part[0] <= k <= part[1]]
    d = os.path.join(OUT, "areas", lv)
    os.makedirs(d, exist_ok=True)
    for i in range(0, len(keys), A.chunk):
        ck = keys[i:i + A.chunk]
        lo, hi = ck[0], ck[-1]
        H, M, Y, P, L = {}, {}, {}, {}, {}
        for k, tk, nk, c, n, md, mn, tm in rows("select * from r_h where k between ? and ?", [lo, hi]):
            H.setdefault(k, {})[(tk, nk, c)] = (n, md, mn, tm)
        for k, tk, mi, n, md, r3, mn, a3, r12, a12 in rows("select * from r_m where k between ? and ? and mi >= ?", [lo, hi, M0]):
            M.setdefault(k, {})[(tk, mi)] = (n, md, r3, mn, a3, r12, a12)
        for k, tk, y, n, md, mn in rows("select * from r_y where k between ? and ?", [lo, hi]):
            Y.setdefault(k, {})[(tk, y)] = (n, md, mn)
        for k, g, c, n, md, q1, q3, tm in rows("select k, g, c, n, md, q1, q3, tm from r_p where k between ? and ?", [lo, hi]):
            P.setdefault(k, {})[(g, c)] = (n, md, q1, q3, tm)
        for k, tk, w, n, md, tm in rows("select * from r_l where k between ? and ?", [lo, hi]):
            L.setdefault(k, {})[(tk, w)] = (n, md, tm)
        PY.clear()
        for k, g, c, n, md, tm in rows("select * from r_py where k between ? and ?", [lo, hi]):
            PY.setdefault(k, {})[(g, c)] = (n, md, tm)
        for k in ck:
            write_area(lv, k, H.get(k, {}), M.get(k, {}), Y.get(k, {}), P.get(k, {}), L.get(k, {}))
        del H, M, Y, P, L
        flush_pq()
    for t_ in ("r_h", "r_m", "r_y", "r_p", "r_l", "r_py"):
        q(f"drop table if exists {t_}")
    gc.collect()
    step(f"{lv}: json ({len(keys)} areas)", t1)


PY = {}  # (Tim 02.12) per chunk: k -> {(group, now?): (n, median price per m2)}; groups D/S/T/F (existing), E, A; W<t> = weights
MIN_PY = 30


def py_figure(lv, d):
    """(Tim 02.12) THE 1-year change, price per m2. Type-adjusted (existing homes): each type's price per m2 now and 12 months before,
    weighted by the area's mix of existing sales 2016 to a year ago, over the types with sales in both periods; postcode sectors: plain
    price per m2 of existing homes. Fewer than 30 matched existing sales in either period: all homes' plain price per m2 (basis "m").
    (Tim/PM 02.12, back-test 2016-2025 against repeat sales) v = trimmed average (2.5% off each end, n >= 40), the default and the most
    accurate at every level; vm = the same measure on medians (the median option). Returns {v, vm, b, n, np, tr} or None."""
    if not d:
        return None
    def get(g, c, i):
        x = d.get((g, c))
        if not x:
            return (0, None)
        v = x[i] if x[i] is not None else x[1]
        return (x[0] or 0, v)
    def one(i):
        en, ep = get("E", True, i)[0], get("E", False, i)[0]
        if min(en, ep) >= MIN_PY:
            if lv != "sector":
                num = den = 0.0
                used = 0
                for t in ("D", "S", "T", "F"):
                    w = (d.get((f"W{t}", True)) or (0, None))[0] or 0
                    (n1, m1), (n0, m0) = get(t, True, i), get(t, False, i)
                    if w and m1 and m0 and n1 and n0:
                        num += w * m1
                        den += w * m0
                        used += 1
                if den > 0 and used:
                    return num / den, "mt", en, ep
            (n1, m1), (n0, m0) = get("E", True, i), get("E", False, i)
            if m1 and m0:
                return m1 / m0, "me", n1, n0
        (n1, m1), (n0, m0) = get("A", True, i), get("A", False, i)
        if m1 and m0:
            return m1 / m0, "m", n1, n0
        return None
    avg, med = one(2), one(1)
    if not avg:
        return None
    r, b, n1, n0 = avg
    out = {"v": round((r - 1) * 100, 1) + 0.0, "b": b, "n": n1, "np": n0, "tr": tier(n1, n0)}
    if med:
        out["vm"] = round((med[0] - 1) * 100, 1) + 0.0
    return out


def write_area(lv, k, H, M, Y, P, L):
    a = AREAS[lv][k]
    base = {"level": lv, "slug": a["slug"], "name": a["name"], "parent": ref(PARENT[lv], UP[lv].get(k, {}).get(PARENT[lv])) if PARENT[lv] else None}
    # 1. headline
    h = {}
    for tk in TYPES:
        for nk in NB:
            n, md, mn, tm = H.get((tk, nk, True), (0, None, None, None))
            np_, mdp, mnp, tmp_ = H.get((tk, nk, False), (0, None, None, None))
            if not n and not np_:
                continue
            f = {"n": n, "md": r0(md), "mn": r0(mn), "tm": r0(tm), "np": np_, "mdp": r0(mdp), "mnp": r0(mnp), "tmp": r0(tmp_),
                 "cmd": pct(md, mdp), "cmn": pct(mn, mnp), "ctm": pct(tm, tmp_), "cn": pct(n, np_),
                 "cna": pct(n / CMP12 if n else None, np_), "tr": tier(n, np_)}
            h[tk + nk] = f
            PQ.append({**base, "fs": "h12", "t": tk, "nb": nk, "g": None, "w": None, "n": n, "md": f["md"], "mn": f["mn"],
                       "tm": f["tm"], "q1": None, "q3": None, "n_p": np_, "md_p": f["mdp"], "mn_p": f["mnp"], "tm_p": f["tmp"],
                       "chg_md": f["cmd"], "chg_mn": f["cmn"], "chg_tm": f["ctm"], "chg_n": f["cn"], "cagr": None, "tier": f["tr"]})
    # 2. monthly
    m = {"s": ym(M0), "pv": ym(TO - 11), "pvc": PROV}
    for tk in TYPES:
        if not any(key[0] == tk for key in M):
            continue
        md, n, r3 = [None] * NM, [0] * NM, [None] * NM
        mn, a3, r12, a12 = [None] * NM, [None] * NM, [None] * NM, [None] * NM
        for (t_, mi), (nn, mmd, rr, mmn, aa3, rr12, aa12) in M.items():
            if t_ != tk or mi < M0:
                continue
            j = mi - M0
            n[j] = nn or 0
            md[j] = r0(mmd)
            r3[j] = r0(rr)
            mn[j] = r0(mmn)
            a3[j] = r0(aa3)
            r12[j] = r0(rr12)
            a12[j] = r0(aa12)
        # (PM 02.12) mn = monthly average, a3 = 3-month average, r12 / a12 = 12-month median / average (sales of m-11..m)
        m[tk] = {"md": md, "n": n, "r3": r3, "mn": mn, "a3": a3, "r12": r12, "a12": a12}
    # 3. yearly (calendar), the year of TO is partial unless TO is December; the last 12 months are in h
    y = {"s": YEARS[0], "pt": [TO_Y] if TO_M != 12 else [], "pv": sorted({(TO - 11) // 12, TO_Y})}
    for tk in TYPES:
        if not any(key[0] == tk for key in Y):
            continue
        arr = {"md": [], "mn": [], "n": []}
        for yr in YEARS:
            nn, mmd, mmn = Y.get((tk, yr), (0, None, None))
            arr["md"].append(r0(mmd)); arr["mn"].append(r0(mmn)); arr["n"].append(nn)
        y[tk] = arr
    # 4. price per m2
    p = {}
    for g in ("A", "H", "F"):
        n, md, q1, q3, tm = P.get((g, True), (0, None, None, None, None))
        np_, mdp, q1p, q3p, tmp_ = P.get((g, False), (0, None, None, None, None))
        f = {"n": n, "md": r0(md), "q1": r0(q1), "q3": r0(q3), "np": np_, "mdp": r0(mdp), "q1p": r0(q1p), "q3p": r0(q3p),
             "c": pct(md, mdp), "tr": tier(n, np_), "tm": r0(tm), "tmp": r0(tmp_), "ct": pct(tm, tmp_)}
        p[g] = f
        if n or np_:
            PQ.append({**base, "fs": "psm", "t": None, "nb": None, "g": g, "w": None, "n": n, "md": f["md"], "mn": None, "tm": None,
                       "q1": f["q1"], "q3": f["q3"], "n_p": np_, "md_p": f["mdp"], "mn_p": None, "tm_p": None, "chg_md": f["c"],
                       "chg_mn": None, "chg_tm": None, "chg_n": None, "cagr": None, "tier": f["tr"]})
    # 5. long run
    lr = {}
    for tk in TYPES:
        n0, md0, tm0 = L.get((tk, 0), (0, None, None))
        if not n0 and not any(key[0] == tk for key in L):
            continue
        row = {"n0": n0, "md0": r0(md0), "tm0": r0(tm0)}
        for w in LR_W:
            nw, mdw, tmw = L.get((tk, w), (0, None, None))
            yrs = w if w != 95 else (TO - (M0 + 11)) / 12
            cg = pct(md0, mdw)
            ca = round(((md0 / mdw) ** (1 / yrs) - 1) * 100, 2) if md0 and mdw else None
            # (Tim 02.12) the same on the trimmed average: tm, ct (change), pat (per year)
            ct = pct(tm0, tmw)
            pat = round(((tm0 / tmw) ** (1 / yrs) - 1) * 100, 2) if tm0 and tmw else None
            row[str(w)] = {"n": nw, "md": r0(mdw), "c": cg, "pa": ca, "tm": r0(tmw), "ct": ct, "pat": pat, "tr": tier(n0, nw)}
            PQ.append({**base, "fs": "lr", "t": tk, "nb": "A", "g": None, "w": w, "n": n0, "md": r0(md0), "mn": None, "tm": None,
                       "q1": None, "q3": None, "n_p": nw, "md_p": r0(mdw), "mn_p": None, "tm_p": None, "chg_md": cg,
                       "chg_mn": None, "chg_tm": None, "chg_n": None, "cagr": ca, "tier": tier(n0, nw)})
        lr[tk] = row
    # 6. parent / children
    up = {hl: AREAS[hl][hk]["slug"] for hl, hk in UP[lv].get(k, {}).items() if hk in AREAS[hl]}
    ch = {}
    for cl, cks in CHILD[lv].get(k, {}).items():
        lst = sorted(([AREAS[cl][c]["slug"], AREAS[cl][c]["name"], AREAS[cl][c]["n12"]] for c in cks), key=lambda r: r[1])
        ch[cl] = lst
    doc = {"v": 1, "l": lv, "s": a["slug"], "nm": a["name"], "to": A.to, "cmp12": CMP12,
           "p": base["parent"], "up": up, "bc": breadcrumb(lv, k), "ch": ch,
           "h": h, "psm": p, "lr": lr, "y": y, "m": m}
    py_ = py_figure(lv, PY.get(k))
    if py_:
        doc["h"]["PY"] = py_
    # (Tim 25.11 "Average prices are average prices", PM 10.12) plain averages in front, the fixed-mix figures as an extra view (fxv)
    plain_first(doc, TO)
    js = json.dumps(doc, separators=(",", ":"), ensure_ascii=False)
    with open(os.path.join(OUT, "areas", lv, a["slug"] + ".json"), "w", encoding="utf-8") as f:
        f.write(js)
    SIZES.append((len(js.encode("utf-8")), f"{lv}/{a['slug']}"))
    # (02.12) n5 = sales in the 60 months to TO, for the site's thin-page rule (replaces scripts/property-drill-n5.mjs)
    n5 = sum((v[0] or 0) for (tk, mi), v in M.items() if tk == "A" and mi > TO - 60)  # v = (n, md, r3, mn, a3, r12, a12)
    INDEX.append({"l": lv, "nm": a["name"], "s": a["slug"], "p": base["parent"], "n12": a["n12"], "n5": int(n5)})


# ---------------------------------------------------------------- (PM 02.12) repeat sales: 5 years, 10 years, since 1995
# Bailey-Muth-Nourse on yearly periods ending at TO (period 0 = the 12 months to TO), per area and type (A = all homes), as
# build_changes.py: a pair is the same home (address + type) sold again 6+ months later with an annual change within -30%..+50%.
# Solved from the normal equations, aggregated by (period of first sale, period of resale), so no area is ever held sale by sale.
# A figure is written only with 50+ pairs and a standard error of 3.5 points or less; the site shows the median change otherwise.
def build_repeat():
    import numpy as np
    t0 = time.time()
    q(f"""create or replace table rp as
      select k0, k1, k2, k3, k4, k5, k6, k7, t, ({TO} - mi) // 12 q2, ({TO} - mi1) // 12 q1, ln(price / p1) dl from (
        select *, lag(mi) over w mi1, lag(price) over w p1 from (select k0, k1, k2, k3, k4, k5, k6, k7, t, mi, price, addr from s where addr is not null)
        window w as (partition by addr, t order by mi, price))
      where mi1 is not null and mi - mi1 >= 6 and ln(price / p1) / ((mi - mi1) / 12.0) between ln(0.7) and ln(1.5)""")
    NP = rows("select count(*), max(q1) from rp")[0]
    P = NP[1] + 1
    print(f"  repeat pairs: {NP[0]:,} | periods: {P}", flush=True)
    WIN = {"1": 1, "5": 5, "10": 10, "all": P - 1}  # (02.12) "1" for the price per m2 experiment's comparison
    out, kept = {}, {}
    for lv, col, _ in RUN_LEVELS:
        cur = con.execute(f"""select {col} k, tk, q1, q2, count(*) n, sum(dl) sy, sum(dl * dl) syy from (
            select {col}, t tk, q1, q2, dl from rp where {col} is not null union all select {col}, 'A', q1, q2, dl from rp where {col} is not null)
          group by all order by k, tk""")
        def solve(k, tk, grp):
            XtX = np.zeros((P, P)); Xty = np.zeros(P); yy = 0.0; N = 0
            for q1, q2, n, sy, syy in grp:
                XtX[q2, q2] += n; XtX[q1, q1] += n; XtX[q1, q2] -= n; XtX[q2, q1] -= n
                Xty[q2] += sy; Xty[q1] -= sy; yy += syy; N += n
            if N < 50:
                return
            used = [i for i in range(1, P) if XtX[i, i] > 0]
            A_ = XtX[np.ix_(used, used)]; b_ = Xty[used]
            try:
                inv = np.linalg.pinv(A_)
            except np.linalg.LinAlgError:
                return
            beta = inv @ b_
            rss = max(0.0, yy - 2 * beta @ b_ + beta @ A_ @ beta)
            s2 = rss / max(1, N - len(used))
            pos = {u: i for i, u in enumerate(used)}
            fig = {}
            for w, back in WIN.items():
                if back not in pos:
                    continue
                i = pos[back]
                f = float(np.exp(-beta[i]))
                se = f * float(np.sqrt(max(0.0, s2 * inv[i, i]))) * 100
                if se <= 3.5:
                    fig[w] = [round((f - 1) * 100, 1), round(se, 1)]
            if fig:
                fig["n"] = int(N)
                sl = AREAS[lv].get(k, {}).get("slug")
                if sl:
                    out.setdefault(f"{lv}/{sl}", {})[tk] = fig
                    kept[lv] = kept.get(lv, 0) + 1
        cur_key, grp = None, []
        while True:
            batch = cur.fetchmany(200000)
            if not batch:
                break
            for k, tk, q1, q2, n, sy, syy in batch:
                if (k, tk) != cur_key:
                    if cur_key and grp:
                        solve(*cur_key, grp)
                    cur_key, grp = (k, tk), []
                grp.append((q1, q2, n, sy, syy))
        if cur_key and grp:
            solve(*cur_key, grp)
        step(f"{lv}: repeat", t0)
    q("drop table rp")
    with open(os.path.join(OUT, f"repeat{PARTIAL}.json"), "w", encoding="utf-8") as f:
        json.dump({"to": A.to, "periods_end": A.to, "min_pairs": 50, "max_se": 3.5, "areas": out}, f, separators=(",", ":"), ensure_ascii=False)
    print("  repeat figures kept (area x type):", kept, flush=True)


# ---------------------------------------------------------------- (Tim 02.12) EXPERIMENT: monthly price per m2 vs median price
# (Tim 03.12) plus the plain averages (mn, a3, a12) beside the medians, for the side-by-side average | median charts.
# For every area: monthly median price per m2 (sales with an EPC floor area), its 3-month and 12-month pooled medians, and the same
# for the price itself (all sales), so the two can be compared month by month. psm-study.json measures, per area, over the 10 years
# of complete months (to TO-12, before late registrations): month-to-month volatility (s.d. of % changes) of the monthly median and of
# the 3-month median, how often the direction flips, the volatility of the monthly 1-year change, and coverage (matched share, last 12
# months); and, at TO, the 1-year change by each method against repeat sales (repeat.json "1", when reliable).
def build_psm_monthly():
    import numpy as np
    t0 = time.time()
    study = {}
    d0 = os.path.join(OUT, "psm-monthly")
    LO = TO - 131   # 120 complete months to TO-12, plus 11 before for the 12-month windows
    for lv, col, _ in LEVELS:
        q(f"""create or replace temp table pm as
          with x as (select {col} k, mi, price, case when fa > 0 then price / fa end v from s where {col} is not null {FILT[lv]}),
          m as (select k, mi, count(*) n, median(price) md, count(v) nf, median(v) pv, avg(price) mn, avg(v) pva from x group by all),
          w as (select k, mi, median(price) over (partition by k order by mi range between 2 preceding and current row) r3,
                  median(price) over (partition by k order by mi range between 11 preceding and current row) r12,
                  avg(price) over (partition by k order by mi range between 2 preceding and current row) a3,
                  avg(price) over (partition by k order by mi range between 11 preceding and current row) a12 from x),
          wv as (select k, mi, median(v) over (partition by k order by mi range between 2 preceding and current row) p3,
                  median(v) over (partition by k order by mi range between 11 preceding and current row) p12,
                  avg(v) over (partition by k order by mi range between 2 preceding and current row) q3,
                  avg(v) over (partition by k order by mi range between 11 preceding and current row) q12 from x where v is not null),
          w1 as (select k, mi, any_value(r3) r3, any_value(r12) r12, any_value(a3) a3, any_value(a12) a12 from w group by all),
          wv1 as (select k, mi, any_value(p3) p3, any_value(p12) p12, any_value(q3) q3, any_value(q12) q12 from wv group by all)
          select m.k, m.mi, m.n, m.md, m.nf, m.pv, w1.r3, w1.r12, wv1.p3, wv1.p12, m.mn, m.pva, w1.a3, w1.a12, wv1.q3, wv1.q12 from m
          left join w1 using (k, mi) left join wv1 using (k, mi) where m.mi >= {M0}""")
        os.makedirs(os.path.join(d0, lv), exist_ok=True)
        cur = con.execute("select * from pm order by k, mi")
        def area(k, rows_):
            a = AREAS[lv].get(k)
            if not a:
                return
            arr = {f: [None] * NM for f in ("md", "pv", "r3", "r12", "p3", "p12", "mn", "pva", "a3", "a12", "q3", "q12")}
            n, nf = [0] * NM, [0] * NM
            for _, mi, nn, md, nnf, pv, r3, r12, p3, p12, mn, pva, a3, a12, q3, q12 in rows_:
                j = mi - M0
                if j < 0 or j >= NM:
                    continue
                n[j], nf[j] = nn, nnf
                for f_, v_ in (("md", md), ("pv", pv), ("r3", r3), ("r12", r12), ("p3", p3), ("p12", p12),
                               ("mn", mn), ("pva", pva), ("a3", a3), ("a12", a12), ("q3", q3), ("q12", q12)):
                    arr[f_][j] = r0(v_)
            js = {"l": lv, "s": a["slug"], "nm": a["name"], "to": A.to, "ms": ym(M0), "pv_from": ym(TO - 11),
                  "n": n, "nf": nf, "price": {"md": arr["md"], "r3": arr["r3"], "r12": arr["r12"], "mn": arr["mn"], "a3": arr["a3"], "a12": arr["a12"]},
                  "psm": {"md": arr["pv"], "r3": arr["p3"], "r12": arr["p12"], "mn": arr["pva"], "a3": arr["q3"], "a12": arr["q12"]}}
            with open(os.path.join(d0, lv, f"{a['slug']}.json"), "w", encoding="utf-8") as f:
                json.dump(js, f, separators=(",", ":"))
            # study: complete months TO-131+11 .. TO-12
            st = {}
            for name_, ser in (("price", arr), ("psm", arr)):
                kmd, k3, k12 = ("md", "r3", "r12") if name_ == "price" else ("pv", "p3", "p12")
                def chg(series, a_, b_):
                    out = []
                    for i in range(a_, b_ + 1):
                        x0, x1 = series[i - 1], series[i]
                        if x0 and x1:
                            out.append(x1 / x0 - 1)
                    return out
                i0, i1 = TO - 120 - 11 - M0 + 11, TO - 12 - M0
                c_md = chg(ser[kmd], i0, i1)
                c_3 = chg(ser[k3], i0, i1)
                yoy = [ser[k12][i] / ser[k12][i - 12] - 1 for i in range(i0, i1 + 1) if ser[k12][i] and ser[k12][i - 12]]
                dy = [yoy[i] - yoy[i - 1] for i in range(1, len(yoy))]
                flips = sum(1 for i in range(1, len(c_3)) if (c_3[i] > 0) != (c_3[i - 1] > 0) and c_3[i] != 0 and c_3[i - 1] != 0)
                st[name_] = {"vol_md": round(float(np.std(c_md)) * 100, 2) if len(c_md) > 12 else None,
                             "vol_r3": round(float(np.std(c_3)) * 100, 2) if len(c_3) > 12 else None,
                             "flip_r3": round(flips / max(1, len(c_3) - 1), 3) if len(c_3) > 12 else None,
                             "vol_yoy": round(float(np.std(dy)) * 100, 2) if len(dy) > 12 else None,
                             "months": len(c_md)}
                last = TO - M0
                st[name_]["y1"] = round((ser[k12][last] / ser[k12][last - 12] - 1) * 100, 1) if ser[k12][last] and ser[k12][last - 12] else None
            n12 = sum(n[TO - M0 - 11:TO - M0 + 1]); nf12 = sum(nf[TO - M0 - 11:TO - M0 + 1])
            st["n12"], st["nf12"], st["cov"] = n12, nf12, round(nf12 / n12, 3) if n12 else None
            study[f"{lv}/{a['slug']}"] = st
        key, buf = None, []
        while True:
            b = cur.fetchmany(200000)
            if not b:
                break
            for r in b:
                if r[0] != key:
                    if key is not None:
                        area(key, buf)
                    key, buf = r[0], []
                buf.append(r)
        if key is not None:
            area(key, buf)
        q("drop table pm")
        step(f"{lv}: psm monthly", t0)
    rp = os.path.join(OUT, "repeat.json")
    if os.path.exists(rp):
        R = json.load(open(rp, encoding="utf-8"))["areas"]
        for k_, st in study.items():
            r1 = R.get(k_, {}).get("A", {}).get("1")
            if r1:
                st["rs1"] = r1[0]
    with open(os.path.join(OUT, "psm-study.json"), "w", encoding="utf-8") as f:
        json.dump({"to": A.to, "window": [ym(TO - 120 - 11 + 11), ym(TO - 12)], "areas": study}, f, separators=(",", ":"))
    print("  psm study areas:", len(study), flush=True)


# ---------------------------------------------------------------- (PM 02.12) EXPERIMENT 2: pre-switch checks for price per m2
# Variants (12-month pooled medians at every month t, sales of t-11..t):
#   P   median price, all sales                    PE  median price, existing homes
#   M   median price per m2, all                   ME  median price per m2, existing homes
#   MF  ME using only certificates lodged up to 5 years before the sale (or within a year after)
#   MT  ME adjusted for type: each type's (D/S/T/F) 12-month median price per m2, weighted by the area's own mix of existing sales
#       2016-2025 (weights renormalised over the types present that month)
# Back-test: monthly repeat-sales index per area (Bailey-Muth-Nourse, monthly periods 2013-01..TO; pairs with both sales in that span,
# same home and type, 6+ months apart, annual change -30%..+50%), averaged over 12 months (A12); target = A12(t)/A12(t-12)-1, every
# month t from 2016-01 to TO-12. Areas with 1,000+ pairs. Output psm-study2.json.
def build_psm_study2():
    import numpy as np
    t0 = time.time()
    T0 = 2013 * 12
    B0, B1 = 2016 * 12, TO - 12
    NMB = TO - T0 + 1
    KEEP = {"district/ls6", "sector/bh5-1", "town/bournemouth", "council/leeds", "sector/nw8-9", "district/bh1",
            "council/bournemouth-christchurch-and-poole"}
    VAR = ["P", "PE", "M", "ME", "MF", "MT"]
    out, series = {}, {}
    q(f"""create or replace table pr as
      select k0, k1, k2, k3, k4, k5, k6, k7, mi, mi1, ln(price / p1) dl from (
        select *, lag(mi) over w mi1, lag(price) over w p1 from (select k0, k1, k2, k3, k4, k5, k6, k7, t, mi, price, addr from s
          where addr is not null and mi >= {T0}) window w as (partition by addr, t order by mi, price))
      where mi1 is not null and mi - mi1 >= 6 and ln(price / p1) / ((mi - mi1) / 12.0) between ln(0.7) and ln(1.5)""")
    for lv, col, _ in LEVELS:
        if lv in ("country", "region", "postcode-area"):
            continue
        idx = {}

        def solve(k, g):
            N = sum(x[2] for x in g)
            if N < 1000:
                return
            XtX = np.zeros((NMB, NMB))
            Xty = np.zeros(NMB)
            for a, b, n, sy in g:
                XtX[b, b] += n
                XtX[a, a] += n
                XtX[a, b] -= n
                XtX[b, a] -= n
                Xty[b] += sy
                Xty[a] -= sy
            used = [i for i in range(1, NMB) if XtX[i, i] > 0]
            beta = np.full(NMB, np.nan)
            beta[0] = 0.0
            beta[used] = np.linalg.pinv(XtX[np.ix_(used, used)]) @ Xty[used]
            idx[k] = (np.exp(beta), N)

        cur = con.execute(f"select {col} k, mi1 - {T0} a, mi - {T0} b, count(*) n, sum(dl) sy from pr where {col} is not null group by all order by 1")
        key, g = None, []
        while True:
            b_ = cur.fetchmany(200000)
            if not b_:
                break
            for k, a, b, n, sy in b_:
                if k != key:
                    if key is not None:
                        solve(key, g)
                    key, g = k, []
                g.append((a, b, n, sy))
        if key is not None:
            solve(key, g)
        step(f"{lv}: repeat monthly index ({len(idx)} areas with 1,000+ pairs)", t0)
        if not idx:
            continue
        q(f"""create or replace temp table v2 as
          with x as (select {col} k, mi, t, nb, price, case when fa > 0 then price / fa end v,
                       case when fa > 0 and emi is not null and mi - emi between -12 and 60 then price / fa end vf
                     from s where {col} is not null and mi >= {B0 - 23} {FILT[lv]}),
          w as (select k, mi, median(price) over (partition by k order by mi range between 11 preceding and current row) P,
                  median(v) over (partition by k order by mi range between 11 preceding and current row) M from x),
          we as (select k, mi, median(price) over (partition by k order by mi range between 11 preceding and current row) PE,
                  median(v) over (partition by k order by mi range between 11 preceding and current row) ME from x where nb = 'N'),
          wf as (select k, mi, median(vf) over (partition by k order by mi range between 11 preceding and current row) MF
                 from x where nb = 'N' and vf is not null),
          wt as (select k, t, mi, median(v) over (partition by k, t order by mi range between 11 preceding and current row) mt
                 from x where nb = 'N' and v is not null),
          wts as (select k, t, count(*)::double c from x where nb = 'N' and mi between {B0} and {B1} group by all),
          wt1 as (select k, t, mi, any_value(mt) mt from wt group by all),
          mt as (select wt1.k, wt1.mi, sum(wt1.mt * wts.c) / sum(wts.c) MT from wt1 join wts using (k, t) group by all),
          a as (select k, mi, any_value(P) P, any_value(M) M from w group by all),
          e as (select k, mi, any_value(PE) PE, any_value(ME) ME from we group by all),
          f as (select k, mi, any_value(MF) MF from wf group by all)
          select a.k, a.mi, a.P, e.PE, a.M, e.ME, f.MF, mt.MT from a left join e using (k, mi) left join f using (k, mi)
            left join mt using (k, mi)""")
        stale = dict(rows(f"""select {col}, avg(case when mi - emi between -12 and 60 then 0 else 1 end) from s
                             where {col} is not null and nb = 'N' and fa > 0 and emi is not null and mi between {B0} and {B1} group by 1"""))

        def area(k, rs_):
            if k not in idx or k not in AREAS[lv]:
                return
            I, N = idx[k]
            A12 = {}
            for t in range(T0 + 11, TO + 1):
                seg = I[t - 11 - T0:t - T0 + 1]
                if not np.isnan(seg).any():
                    A12[t] = float(seg.mean())
            ser = {v_: {} for v_ in VAR}
            for r in rs_:
                for j, v_ in enumerate(VAR):
                    if r[2 + j]:
                        ser[v_][r[1]] = float(r[2 + j])
            res = {"pairs": N, "stale": round(stale.get(k, 0) or 0, 3)}
            tgt = {t: A12[t] / A12[t - 12] - 1 for t in range(B0, B1 + 1) if t in A12 and t - 12 in A12}
            for v_ in VAR:
                y = {t: ser[v_][t] / ser[v_][t - 12] - 1 for t in tgt if t in ser[v_] and t - 12 in ser[v_]}
                errs = [abs(y[t] - tgt[t]) for t in y]
                ys = [y[t] for t in sorted(y)]
                dy = [ys[i] - ys[i - 1] for i in range(1, len(ys))]
                res[v_] = {"mae": round(float(np.mean(errs)) * 100, 2) if len(errs) >= 60 else None,
                           "vol": round(float(np.std(dy)) * 100, 2) if len(dy) >= 60 else None, "months": len(errs)}
            name = f"{lv}/{AREAS[lv][k]['slug']}"
            out[name] = res
            if name in KEEP:
                def pc(v):
                    return round(v * 100, 2)
                series[name] = {"from": ym(B0), "target": [pc(tgt[t]) if t in tgt else None for t in range(B0, B1 + 1)]}
                for v_ in VAR:
                    series[name][v_] = [pc(ser[v_][t] / ser[v_][t - 12] - 1) if t in ser[v_] and t - 12 in ser[v_] else None
                                        for t in range(B0, B1 + 1)]

        cur = con.execute("select * from v2 order by k, mi")
        key, buf = None, []
        while True:
            b_ = cur.fetchmany(200000)
            if not b_:
                break
            for r in b_:
                if r[0] != key:
                    if key is not None:
                        area(key, buf)
                    key, buf = r[0], []
                buf.append(r)
        if key is not None:
            area(key, buf)
        q("drop table v2")
        step(f"{lv}: variants", t0)
        # ---- (Tim 02.12) averages: per area with a repeat-sales index, 12-month windows of existing homes' price per m2 by type
        keep = set(idx)
        cur = con.execute(f"""select {col} k, t, mi, price / fa v from s where {col} is not null and nb = 'N' and fa > 0
                              and mi >= {B0 - 23} and mi <= {B1} {FILT[lv]} order by 1""")

        def stats(arr):
            n = len(arr)
            if n == 0:
                return None
            a = np.sort(arr)
            cut = int(np.floor(n * 0.025)) if n >= 40 else 0
            tm = float(a[cut:n - cut].mean()) if n - 2 * cut > 0 else float(a.mean())
            return float(np.median(a)), tm, float(np.exp(np.log(a).mean())), n

        def area_avg(k, rows_):
            if k not in keep or k not in AREAS[lv]:
                return
            name = f"{lv}/{AREAS[lv][k]['slug']}"
            res = out.get(name)
            if res is None:
                return
            by = {}
            for _, t, mi, v in rows_:
                by.setdefault(t, {}).setdefault(mi, []).append(v)
            wts = {t: sum(len(x) for m_, x in d.items() if B0 <= m_ <= B1) for t, d in by.items()}
            mon = {t: {m_: np.array(x) for m_, x in d.items()} for t, d in by.items()}
            lvl = {"AM": {}, "AA": {}, "AG": {}}   # type-adjusted index level by month: median, trimmed mean, geometric mean
            for tm_ in range(B0 - 12, B1 + 1):
                num = {"AM": 0.0, "AA": 0.0, "AG": 0.0}
                den = 0.0
                for t, d in mon.items():
                    parts = [d[m_] for m_ in range(tm_ - 11, tm_ + 1) if m_ in d]
                    if not parts or not wts.get(t):
                        continue
                    st = stats(np.concatenate(parts))
                    if not st:
                        continue
                    w = wts[t]
                    num["AM"] += w * st[0]
                    num["AA"] += w * st[1]
                    num["AG"] += w * st[2]
                    den += w
                if den:
                    for kk in lvl:
                        lvl[kk][tm_] = num[kk] / den
            # the same type set must be present in both months for a fair change: approximate by requiring both levels
            A12 = {}
            I, N = idx[k]
            for t in range(T0 + 11, TO + 1):
                seg = I[t - 11 - T0:t - T0 + 1]
                if not np.isnan(seg).any():
                    A12[t] = float(seg.mean())
            tgt = {t: A12[t] / A12[t - 12] - 1 for t in range(B0, B1 + 1) if t in A12 and t - 12 in A12}
            for kk, L_ in lvl.items():
                y = {t: L_[t] / L_[t - 12] - 1 for t in tgt if t in L_ and t - 12 in L_}
                errs = [abs(y[t] - tgt[t]) for t in y]
                ys = [y[t] for t in sorted(y)]
                dy = [ys[i] - ys[i - 1] for i in range(1, len(ys))]
                res[kk] = {"mae": round(float(np.mean(errs)) * 100, 2) if len(errs) >= 60 else None,
                           "vol": round(float(np.std(dy)) * 100, 2) if len(dy) >= 60 else None, "months": len(errs)}
                if name in series:
                    series[name][kk] = [round(y[t] * 100, 2) if t in y else None for t in range(B0, B1 + 1)]

        key, buf = None, []
        while True:
            b_ = cur.fetchmany(200000)
            if not b_:
                break
            for r in b_:
                if r[0] != key:
                    if key is not None:
                        area_avg(key, buf)
                    key, buf = r[0], []
                buf.append(r)
        if key is not None:
            area_avg(key, buf)
        step(f"{lv}: averages", t0)
    q("drop table pr")
    with open(os.path.join(OUT, "psm-study2.json"), "w", encoding="utf-8") as f:
        json.dump({"to": A.to, "backtest": [ym(B0), ym(B1)],
                   "variants": {"P": "median price, all", "PE": "median price, existing", "M": "median per m2, all",
                                "ME": "median per m2, existing", "MF": "per m2 existing, certificate up to 5 years before sale",
                                "MT": "per m2 existing, type-adjusted (12-month pooled median by type, weights over pooled windows)",
                                "AM": "per m2 existing, type-adjusted, median (per-type window medians)",
                                "AA": "per m2 existing, type-adjusted, trimmed mean (2.5% each end)",
                                "AG": "per m2 existing, type-adjusted, geometric mean"},
                   "areas": out, "series": series}, f, separators=(",", ":"))
    print("  psm study2 areas:", len(out), flush=True)


if REPEAT:
    build_repeat()
if A.psm_study2:
    build_psm_study2()
    con.close()
    for f_ in (WORKDB, WORKDB + ".wal"):
        if os.path.exists(f_):
            os.remove(f_)
    sys.exit(0)

def build_psm_size():
    """(Tim 03.12, "likes the size curve") price per m2 by floor area for each area and type: existing homes sold in the 12 months to
    TO, each moved to TO by its council's monthly index for the type (3-month trailing, size-band controlled), then a line of
    log price per m2 on log floor area. Points only inside the sizes that actually sold there (5th-95th percentile)."""
    t0 = time.time()
    d0 = os.path.join(OUT, "psm-size")
    q(f"""create or replace temp table zs as select k0,k1,k2,k3,k4,k5,k6,k7, t, fa, mi, ln(price / fa) lp,
          case when fa<50 then 0 when fa<70 then 1 when fa<90 then 2 when fa<110 then 3 when fa<140 then 4 when fa<180 then 5 else 6 end bnd
        from s where nb = 'N' and fa between 15 and 1000 and t in ('D','S','T','F') and mi between {TO} - 13 and {TO} and price / fa between 100 and 40000""")
    q("""create or replace temp table zb as select k3, t, bnd, avg(lp) b from zs group by all""")
    q("""create or replace temp table zl as select k3, t, mi, avg(lp - b) l from zs join zb using (k3, t, bnd) group by all""")
    q("""create or replace temp table zi as select k3, t, mi, avg(l) over (partition by k3, t order by mi rows between 2 preceding and current row) sm from zl""")
    q(f"""create or replace temp table za as select zs.*, lp + coalesce(e.sm - m.sm, 0) v from zs
          left join zi m on m.k3 = zs.k3 and m.t = zs.t and m.mi = zs.mi left join zi e on e.k3 = zs.k3 and e.t = zs.t and e.mi = {TO}
          where zs.mi > {TO} - 12""")
    SIZES = [50, 60, 70, 80, 90, 100, 120, 140, 160, 180, 200, 250]
    nfiles = 0
    for lv, col, _ in RUN_LEVELS:
        os.makedirs(os.path.join(d0, lv), exist_ok=True)
        res = {}
        for k, t, n, b, i, f, lo, hi in rows(f"""select {col}, t, count(*), regr_slope(v, ln(fa)), regr_intercept(v, ln(fa)), avg(exp(v)) / exp(avg(v)),
                 quantile_cont(fa, 0.05), quantile_cont(fa, 0.95) from za where {col} is not null {FILT[lv]} group by all"""):
            if n < 10 or b is None:
                continue
            pts = [[z, r0(math.exp(i + b * math.log(z)) * f)] for z in SIZES if lo <= z <= hi]
            if pts:
                res.setdefault(k, {})[t] = {"n": n, "pts": pts}
        for k, ty in res.items():
            a = AREAS[lv].get(k)
            if not a:
                continue
            with open(os.path.join(d0, lv, a["slug"] + ".json"), "w") as fo:
                json.dump({"l": lv, "s": a["slug"], "nm": a["name"], "to": A.to, "types": ty}, fo, separators=(",", ":"))
            nfiles += 1
    print(f"  psm-size: {nfiles:,} files ({time.time() - t0:.0f}s)", flush=True)

if A.psm_monthly:
    build_psm_monthly()
    if A.psm_size:
        try:
            build_psm_size()
        except Exception as e_:   # the size curve must never block the monthly files
            print("  psm-size FAILED:", repr(e_)[:300], flush=True)
    con.close()
    for f_ in (WORKDB, WORKDB + ".wal"):
        if os.path.exists(f_):
            os.remove(f_)
    sys.exit(0)
if A.repeat_only:
    for f_ in (WORKDB, WORKDB + ".wal"):
        con.close() if f_ == WORKDB else None
        if os.path.exists(f_):
            os.remove(f_)
    sys.exit(0)

for lv, col, _ in RUN_LEVELS:
    if lv == "sector" and A.parts > 1:
        ks = sorted(AREAS[lv])
        n_ = -(-len(ks) // A.parts)
        for i_ in range(0, len(ks), n_):
            build_level(lv, col, (ks[i_], ks[min(i_ + n_, len(ks)) - 1]))
    else:
        build_level(lv, col)
# (02.12) with --levels, the index still covers every level: the other levels' rows from the hierarchy and a cheap 60-month count
if A.levels:
    done_lv = {x[0] for x in RUN_LEVELS}
    for lv, col, _ in LEVELS:
        if lv in done_lv:
            continue
        n5s = {k: n for k, n in rows(f"select {col} k, count(*) from s where {col} is not null {FILT[lv]} and mi > {TO} - 60 group by 1")}
        for k in sorted(AREAS[lv]):
            a = AREAS[lv][k]
            par = ref(PARENT[lv], UP[lv].get(k, {}).get(PARENT[lv])) if PARENT[lv] else None
            INDEX.append({"l": lv, "nm": a["name"], "s": a["slug"], "p": par, "n12": a["n12"], "n5": int(n5s.get(k, 0))})
    PARTIAL = ""

# ---------------------------------------------------------------- outputs
t0 = time.time()
flush_pq()
PQW.close()
with open(os.path.join(OUT, f"index{PARTIAL}.json"), "w", encoding="utf-8") as f:
    json.dump({"to": A.to, "pv": ym(TO - 11), "cmp12": CMP12, "pub": PUB, "areas": INDEX}, f, separators=(",", ":"), ensure_ascii=False)
step("parquet+index", t0)

SIZES.sort(reverse=True)
stats = {"to": A.to, "src": A.src, "test_area": TEST, "rows": N_ROWS, "rows_with_fa": N_FA, "threads": A.threads, "mem_limit": A.mem,
         "areas": {lv: len(v) for lv, v in AREAS.items()}, "json_files": len(SIZES),
         "json_kb_max": round(SIZES[0][0] / 1024, 1) if SIZES else 0, "json_kb_max_file": SIZES[0][1] if SIZES else None,
         "json_kb_mean": round(sum(s for s, _ in SIZES) / len(SIZES) / 1024, 1) if SIZES else 0,
         "json_over_60kb": [f for s, f in SIZES if s > 60 * 1024], "parquet_rows": N_PQ,
         "steps_s": STEPS, "total_s": round(time.time() - T_START, 1), "peak_mem_mb": peak_mem_mb()}
with open(os.path.join(OUT, "run_stats.json"), "w", encoding="utf-8") as f:
    json.dump(stats, f, indent=1)
con.close()
import shutil
shutil.rmtree(tmp, ignore_errors=True)
for f_ in (WORKDB, WORKDB + ".wal"):
    if os.path.exists(f_):
        os.remove(f_)
print(json.dumps({k: v for k, v in stats.items() if k != "steps_s"}), flush=True)
