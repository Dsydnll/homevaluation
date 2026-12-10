"""(Tim 25.11 "Average prices are average prices"; PM 10.12) an area file's headline figures are the plain averages of the homes sold.
The fixed-mix figures (drilldown.py FIXMIX, 08.12) are an extra view only: they move from the front of h.AA / h.AN / lr.A into `fxv`,
and the plain ones (kept in `pot`) come back to the front. `fx` goes, so the site never labels a mixed figure "average".

    plain_first(doc, to_m)        in place; to_m = month index of the data month (year*12 + month - 1). Returns True if changed.
    python plain_first.py <drill dir> <YYYY-MM> [--dry]   rewrites <dir>/areas/*/*.json (dry: counts only)
"""
import json, os, sys

H_KEYS = ("md", "mn", "tm", "mdp", "mnp", "tmp", "cmd", "cmn", "ctm")
M0 = 1995 * 12


def _yrs(w, to_m):
    return w if w != 95 else (to_m - (M0 + 11)) / 12


def _pa(a, b, yrs):
    return round(((a / b) ** (1 / yrs) - 1) * 100, 2) if a and b else None


def plain_first(doc, to_m):
    changed = False
    for k in ("AA", "AN"):
        f = (doc.get("h") or {}).get(k)
        if not f or not f.get("pot"):
            continue
        pot = f.pop("pot")
        f["fxv"] = {x: f.get(x) for x in H_KEYS}
        for x in H_KEYS:
            if x in pot:
                f[x] = pot[x]
        f.pop("fx", None)
        changed = True
    row = (doc.get("lr") or {}).get("A")
    if row and row.get("pot"):
        pot = row.pop("pot")
        fxv = {"md0": row.get("md0"), "tm0": row.get("tm0")}
        row["md0"], row["tm0"] = pot.get("md0", row.get("md0")), pot.get("tm0", row.get("tm0"))
        for wk, pw in pot.items():
            if wk in ("md0", "tm0") or str(wk) not in row:
                continue
            r = row[str(wk)]
            fxv[str(wk)] = {x: r.get(x) for x in ("md", "tm", "c", "ct", "pa", "pat")}
            for x in ("md", "tm", "c", "ct"):
                if x in pw:
                    r[x] = pw[x]
            yrs = _yrs(int(wk), to_m)
            r["pa"] = _pa(row["md0"], r.get("md"), yrs)
            r["pat"] = _pa(row["tm0"], r.get("tm"), yrs)
        row["fxv"] = fxv
        row.pop("fx", None)
        changed = True
    return changed


if __name__ == "__main__":
    d, to = sys.argv[1], sys.argv[2]
    dry = "--dry" in sys.argv
    to_m = int(to[:4]) * 12 + int(to[5:7]) - 1
    n = ch = 0
    for lv in sorted(os.listdir(os.path.join(d, "areas"))):
        p = os.path.join(d, "areas", lv)
        if not os.path.isdir(p):
            continue
        for fn in os.listdir(p):
            if not fn.endswith(".json"):
                continue
            fp = os.path.join(p, fn)
            with open(fp, encoding="utf-8") as fh:
                doc = json.load(fh)
            n += 1
            if plain_first(doc, to_m):
                ch += 1
                if not dry:
                    tmp = fp + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as fh:
                        fh.write(json.dumps(doc, separators=(",", ":"), ensure_ascii=False))
                    os.replace(tmp, fp)
    print(f"{'dry: ' if dry else ''}{ch} of {n} area files {'would change' if dry else 'changed'}")
