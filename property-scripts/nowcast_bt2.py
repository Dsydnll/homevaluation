"""(Tim 03.12, "a predictive trend?") Back-test of forward projection on the official UK HPI (council x type) for the 16 councils.
At valuation month V the latest HPI month is V-2 (publication lag); Nationwide (UK, SA) is known to V. Projections carry the HPI
from V-2 (h=2) or from the model cut-off V-4 (h=4) to V. Error = projected minus actual log HPI at V (points ~ %)."""
import sys, zipfile, xml.etree.ElementTree as ET, numpy as np, pandas as pd
HPI, NW = sys.argv[1:3]
h = pd.read_csv(HPI, low_memory=False)
h["ym"] = pd.to_datetime(h.Date, dayfirst=True).dt.to_period("M")
h["rn"] = h.RegionName.str.replace(",", "").str.replace(r"\s+", " ", regex=True).str.upper()
CNC = ["BOURNEMOUTH CHRISTCHURCH AND POOLE", "DORSET", "BASINGSTOKE AND DEANE", "EAST HAMPSHIRE", "EASTLEIGH", "FAREHAM", "GOSPORT", "HART", "HAVANT",
       "NEW FOREST", "PORTSMOUTH", "RUSHMOOR", "SOUTHAMPTON", "TEST VALLEY", "WINCHESTER"]
TYPES = {"D": "DetachedIndex", "S": "SemiDetachedIndex", "T": "TerracedIndex", "F": "FlatIndex"}
z = zipfile.ZipFile(NW); ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}; nw = {}
for r in ET.fromstring(z.read("xl/worksheets/sheet1.xml")).iter(f"{{{ns['m']}}}row"):
    v = [(x.find("m:v", ns).text if x.find("m:v", ns) is not None else None) for x in r.findall("m:c", ns)]
    if v and v[0] and v[0].replace(".", "").isdigit() and len(v) > 3 and v[3]:
        nw[(pd.Timestamp("1899-12-30") + pd.Timedelta(days=int(float(v[0])))).to_period("M")] = float(v[3])
vol = h[h.rn.isin(CNC)].groupby("ym").SalesVolume.sum(min_count=1)
def holt(y, phi=0.8, a=0.5, b=0.2):
    l, t = y[0], 0.0
    for x in y[1:]:
        l2 = a * x + (1 - a) * (l + phi * t); t = b * (l2 - l) + (1 - b) * phi * t; l = l2
    return l, t
def proj(y, method, steps, V, base):
    """y: log HPI up to the base month (np array), returns projected log level at V"""
    last = y[-1]
    if method == "none": return last
    if method in ("mom3", "mom6"):
        k = 3 if method == "mom3" else 6; s = (y[-1] - y[-1 - k]) / k; return last + s * steps
    if method == "damped":
        l, t = holt(y[-36:]); phi = 0.8; return l + t * sum(phi ** i for i in range(1, steps + 1))
    if method == "nationwide":
        return last + (np.log(nw[V]) - np.log(nw[base])) if V in nw and base in nw else np.nan
    if method == "nw_damped":
        n_ = last + (np.log(nw[V]) - np.log(nw[base])) if V in nw and base in nw else np.nan
        return 0.5 * n_ + 0.5 * proj(y, "damped", steps, V, base)
    if method == "volume":
        # sales volume signal: 3-month volume vs a year earlier, known to the base month, scaled by a slope fitted on history before it
        return last + VOLB.get(base, 0.0) * steps
M = ["none", "mom3", "mom6", "damped", "nationwide", "nw_damped", "volume"]
# fit the volume rule once per origin on data before it (expanding window): next-2-month HPI change ~ b * yoy change in 3m volume
vy = np.log(vol.rolling(3).sum()); vyoy = vy - vy.shift(12)
uk = h[h.rn.isin(CNC)].groupby("ym").Index.mean(); luk = np.log(uk); fwd = luk.shift(-2) - luk
VOLB = {}
for m in vyoy.index:
    hist = pd.DataFrame({"x": vyoy, "y": fwd}).loc[: m - 2].dropna()
    if len(hist) > 36 and pd.notna(vyoy.get(m)):
        b = np.polyfit(hist.x, hist.y, 1); VOLB[m] = float((b[0] * vyoy[m] + b[1]) / 2)
rows = []
for rn in CNC:
    g = h[h.rn == rn].set_index("ym").sort_index()
    for t, col in TYPES.items():
        s = np.log(g[col].astype(float)).dropna()
        ix = list(s.index)
        for V in ix:
            for H in (2, 4):
                base = V - H
                if base not in s.index or s.index.get_loc(base) < 40: continue
                y = s.loc[:base].values; act = s.loc[V]
                for m in M:
                    p = proj(y, m, H, V, base)
                    rows.append((rn, t, str(V), H, m, (p - act) * 100))
R = pd.DataFrame(rows, columns=["rn", "t", "V", "H", "m", "e"]); R["V"] = pd.PeriodIndex(R.V, freq="M")
W = {"2008 crash (V Jan08-Mar09)": ("2008-01", "2009-03"), "2009 recovery (Apr09-Mar10)": ("2009-04", "2010-03"), "2021-22 fast rise (Jan21-Aug22)": ("2021-01", "2022-08"),
     "2022-23 turn (Sep22-Dec23)": ("2022-09", "2023-12"), "2026 flat (Jan-Sep26)": ("2026-01", "2026-09"), "All 2005-2026": ("2005-01", "2026-09")}
TURN = {"after 2007 peak (Oct07-Mar08)": ("2007-10", "2008-03"), "after 2009 trough (Apr-Sep09)": ("2009-04", "2009-09"), "after 2022 peak (Sep22-Feb23)": ("2022-09", "2023-02")}
for H in (2, 4):
    print(f"\n### projection over {H} months (h={H}): typical |error| / mean bias / share within 1% of actual index", flush=True)
    for lab, (a, b) in list(W.items()) + list(TURN.items()):
        x = R[(R.H == H) & (R.V >= pd.Period(a, "M")) & (R.V <= pd.Period(b, "M"))]
        line = f"{lab:34}"
        for m in M:
            e = x[x.m == m].e.dropna()
            line += f" | {m} {np.median(np.abs(e)):.2f}/{e.mean():+.2f}"
        print(line, flush=True)
