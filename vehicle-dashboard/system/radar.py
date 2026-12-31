#!/usr/bin/env python3
"""DMV Vehicle Radar publisher.

The AI does the research and writes ONE findings file. This program does everything
that must not depend on anyone remembering: validation, report and dashboard
generation, a single commit, retries, read-back checks and the email text.
Standard library only.

  radar.py check    --findings F                 validate a findings file
  radar.py publish  --findings F --repo DIR      build, commit, push, read back
  radar.py fallback --repo DIR                   publish a truthful status report if today is missing
  radar.py verify   --repo DIR [--date D]        confirm what is live on the branch
  radar.py email    --repo DIR [--date D]        print the subject and body for the briefing
"""
import argparse, copy, datetime as dt, json, pathlib, re, subprocess, sys, time
from zoneinfo import ZoneInfo

HERE = pathlib.Path(__file__).resolve().parent
CFG = json.loads((HERE / "config.json").read_text())
BLOCK = re.compile(r'(<script type="application/json" id="board-data">)(.*?)(</script>)', re.S)
STAGE = {"fallback": 0, "partial": 1, "final": 2}
SCANNED = ("verified_live",)
LISTING_STATUS = {"verified_live": "Verified live listing", "search_lead": "Preliminary search lead",
                  "previously_observed": "Previously observed", "unverified": "Unverified",
                  "archived": "Dated archived lead", "inaccessible": "Could not be opened today, not confirmed sold"}
STATUS_V2 = ("verified_live", "search_lead", "archived", "inaccessible")
UNNAMED = re.compile(r"not named|unknown|not confirmed", re.I)
BRANDED = re.compile(r"\b(salvage|rebuilt|flood|total loss|junk)\b", re.I)


class RadarError(Exception):
    pass


def log(event, **kw):
    print(json.dumps({"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "event": event, **kw}), file=sys.stderr)


def now_local():
    return dt.datetime.now(ZoneInfo(CFG["timezone"]))


def long_date(d):
    x = dt.date.fromisoformat(d)
    return f"{x:%B} {x.day}, {x.year}"


def money(n):
    return f"${n:,.0f}"


def upcoming_saturday(d):
    x = dt.date.fromisoformat(d)
    return (x + dt.timedelta(days=(5 - x.weekday()) % 7)).isoformat()


# ---------- validation ----------
def check_v2(f, ids):
    """Extra rules for findings that declare "schema": 2. Older findings files keep working without them."""
    e, vs, subaru = [], f.get("vehicles", []), lambda v: "subaru" in v.get("label", "").lower()
    for v in vs:
        n = v.get("label", "?")
        for k in ("body", "transmission", "drivetrain", "certification", "title"):
            if v.get(k) in (None, ""):
                e.append(f"{n}: missing {k}, write Unknown when it was not found")
        if v.get("cargo") not in ("High", "Medium", "Low", "Unknown"):
            e.append(f"{n}: cargo must be High, Medium, Low or Unknown")
        if v.get("heated") not in ("Yes", "No", "Unknown"):
            e.append(f"{n}: heated must be Yes, No or Unknown")
        if v.get("status") not in STATUS_V2:
            e.append(f"{n}: status must be one of {', '.join(STATUS_V2)}; sold vehicles belong in removed")
        t = str(v.get("title", ""))
        if BRANDED.search(t) and not re.search(r"\b(no|not|never|without)\b", t, re.I):
            e.append(f"{n}: branded title is a hard exclusion")
        if v.get("approved"):
            if v.get("status") not in SCANNED or v.get("score") is None or not v.get("total"):
                e.append(f"{n}: an approved pick needs a verified listing, a score and a fee-inclusive total")
            for k in ("why", "risks", "inspect"):
                if not v.get(k):
                    e.append(f"{n}: an approved pick needs {k}")
    ok = [v for v in vs if v.get("approved")]
    for t in ("1", "2", "3"):
        if sum(str(v.get("tier")) == t for v in ok) > CFG["max_approved_per_tier"]:
            e.append(f"Tier {t} holds more than {CFG['max_approved_per_tier']} approved picks")
    best = [ids[i] for i in f.get("best5", []) if i in ids]
    e += [f"{v['label']}: Best 5 vehicles must be approved picks" for v in best if not v.get("approved")]
    if any(str(v.get("tier")) == "3" for v in ok) and not any(str(v.get("tier")) == "3" for v in best):
        e.append("Best 5 must include an approved Tier 3 vehicle when one exists")
    stops = f.get("saturday", {}).get("stops", [])
    for s in stops:
        v = ids.get(s.get("id"))
        if not v or s.get("optional"):
            continue
        if v.get("status") not in SCANNED:
            e.append(f"{v['label']}: a fixed Saturday stop needs a listing verified today, or mark it optional")
        if not s.get("address") or UNNAMED.search(str(v.get("seller"))):
            e.append(f"{v['label']}: a fixed Saturday stop needs a named seller and an address, or mark it optional")
    if sum(subaru(ids[s["id"]]) for s in stops if s.get("id") in ids) > 1:
        e.append("Saturday plan holds more than one Subaru")
    for l in f.get("leases", []):
        n = f"lease {l.get('label')}"
        if l.get("kind") not in ("takeover", "new"):
            e.append(f"{n}: kind must be takeover or new")
        if l.get("class") != "qualifying":
            continue
        need = [("dc_eligible is not confirmed", l.get("dc_eligible") is True),
                ("effective monthly cost is missing", isinstance(l.get("effective"), (int, float))),
                (f"it is not within {CFG['max_miles_lease']} miles", (9e9 if l.get("miles_away") is None else l["miles_away"]) <= CFG["max_miles_lease"])]
        if l.get("kind") == "takeover":
            lo, hi = CFG["takeover_months"]
            need += [(f"months left must be {lo} to {hi}", lo <= (l.get("months") or 0) <= hi), ("factory warranty is not confirmed", l.get("warranty") is True),
                     ("lessor approval is not confirmed", l.get("lessor_approved") is True)]
        else:
            need += [("effective cost is over the limit", (l.get("effective") or 9e9) <= CFG["max_lease_payment"]), ("the offer has expired or has no end date", str(l.get("expires") or "") >= f["date"])]
        e += [f"{n}: {why}" for why, good in need if not good]
    e += [f"removed {x.get('label', '?')}: needs a label and the evidence" for x in f.get("removed", []) if not (x.get("label") and x.get("evidence"))]
    return e


def check_findings(f):
    e = []
    try:
        dt.date.fromisoformat(f["date"])
    except Exception:
        raise RadarError("findings.date must be YYYY-MM-DD")
    if f.get("stage") not in STAGE:
        e.append("stage must be fallback, partial or final")
    ids, urls, vins = {}, {}, {}
    for v in f.get("vehicles", []):
        n = v.get("label", "?")
        for k in ("id", "label", "tier", "mileage", "url", "source", "seller", "location", "status", "observed"):
            if v.get(k) in (None, ""):
                e.append(f"{n}: missing {k}")
        if v.get("id") in ids:
            e.append(f"{n}: duplicate id")
        ids[v.get("id")] = v
        for seen, key in ((urls, v.get("url")), (vins, v.get("vin"))):
            if key and key in seen:
                e.append(f"{n}: duplicate of {seen[key]}")
            if key:
                seen[key] = n
        if not str(v.get("url", "")).startswith("https://"):
            e.append(f"{n}: listing url must be https")
        if v.get("vin") and not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", v["vin"]):
            e.append(f"{n}: VIN is not 17 valid characters")
        if v.get("status") not in LISTING_STATUS:
            e.append(f"{n}: unknown status {v.get('status')}")
        if any(re.search(p, f"{v.get('seller')} {n} {v.get('url')}", re.I) for p in CFG["blocked_sellers"]):
            e.append(f"{n}: blocked seller")
        cap = CFG["tier_caps"].get(str(v.get("tier")))
        price = v.get("total") or v.get("advertised")
        if cap is None:
            e.append(f"{n}: tier must be 1, 2 or 3")
        elif not price:
            e.append(f"{n}: no price")
        elif price > cap:
            e.append(f"{n}: {money(price)} is over the Tier {v['tier']} limit")
        if v.get("total") and v.get("advertised") and v["total"] < v["advertised"]:
            e.append(f"{n}: total is lower than the advertised price")
        if (v.get("miles_away") or 0) > CFG["max_miles_purchase"]:
            e.append(f"{n}: outside the search radius")
        if v.get("score") is not None:
            if not 6 <= v["score"] <= 10:
                e.append(f"{n}: listed vehicles must score 6.0 to 10")
            if v.get("status") not in SCANNED:
                e.append(f"{n}: only verified live listings may be scored")
        if v.get("status") in SCANNED and v.get("observed") != f["date"]:
            e.append(f"{n}: verified live needs today's observation date")
    best = f.get("best5", [])
    if len(best) > 5 or len(set(best)) != len(best):
        e.append("best5 must hold at most five distinct ids")
    for i in best:
        v = ids.get(i)
        if not v:
            e.append(f"best5 id {i} is not in vehicles")
        elif v.get("status") not in SCANNED or v.get("score") is None or not v.get("total"):
            e.append(f"{v['label']}: Best 5 needs a verified listing, a score and a fee-inclusive total")
    if sum("subaru" in ids[i]["label"].lower() for i in best if i in ids) > 1:
        e.append("Best 5 holds more than one Subaru")
    sat = f.get("saturday", {})
    if len(sat.get("stops", [])) > 5:
        e.append("Saturday plan holds more than five stops")
    for s in sat.get("stops", []):
        if s.get("id") not in ids:
            e.append(f"Saturday stop {s.get('id')} is not in vehicles")
    for l in f.get("leases", []):
        if l.get("model") not in CFG["lease_models"]:
            e.append(f"lease {l.get('label')}: model not on the list")
        if l.get("class") not in ("qualifying", "lead", "near_miss"):
            e.append(f"lease {l.get('label')}: class must be qualifying, lead or near_miss")
        if l.get("class") == "qualifying" and (l.get("monthly", 9e9) > CFG["max_lease_payment"] or l.get("down", 1) or (l.get("miles_per_month") or 0) < 800):
            e.append(f"lease {l.get('label')}: does not meet the qualifying rules")
        if not str(l.get("url", "")).startswith("https://"):
            e.append(f"lease {l.get('label')}: url must be https")
    if f.get("schema", 1) not in (1, 2):
        e.append("schema must be 1 or 2")
    if f.get("schema") == 2:
        e += check_v2(f, ids)
    text = json.dumps(f, ensure_ascii=False)
    for p in CFG["private_patterns"]:
        if re.search(p, text, re.I):
            e.append("private or credential-like text found; nothing private may be published")
    if "\u2014" in text:
        e.append("em dash found")
    if e:
        raise RadarError("; ".join(e))
    return ids


# ---------- building ----------
def facts(v):
    fee = f"{money(v['advertised'])} + {money(v['total'] - v['advertised'])} fees" if v.get("total") and v.get("advertised") and v["total"] > v["advertised"] else ("" if v.get("total") else "mandatory fees not confirmed")
    s = f"Score {v['score']:.1f}{' (provisional)' if v.get('provisional') else ''}" if v.get("score") is not None else "Unscored"
    spec = "; ".join(f"{k}: {v[x]}" for k, x in (("body", "body"), ("transmission", "transmission"), ("drivetrain", "drivetrain"), ("fuel", "fuel"), ("cargo fit", "cargo")) if v.get(x))
    return [x for x in (LISTING_STATUS[v["status"]] + ", observed " + long_date(v["observed"]), s, fee, spec, f"{v['seller']}, {v['location']}",
            f"heated seats: {v.get('heated', 'Unknown')}", f"title: {v.get('title', 'Unknown')}", v.get("history"),
            f"certification: {v.get('certification', 'Unknown')}", f"VIN {v['vin']}" if v.get("vin") else "VIN not provided", v.get("note"), f"source: {v['source']}" + (f", cross-checked with {v['crosscheck']}" if v.get("crosscheck") else ""),
            f"check: {v['inspect']}" if v.get("inspect") else None) if x]


def value(v):
    return f"{money(v.get('total') or v['advertised'])}{'' if v.get('total') else ' before fees'} | {v['mileage']:,} mi"


def order(vs):
    return sorted(vs, key=lambda v: (not v.get("approved"), -(v.get("score") or 0), v.get("total") or v["advertised"]))


LEASE_CLASS = {"qualifying": "Qualifying", "lead": "Lead, local quote needed", "near_miss": "Near miss"}


def build_board(f, old):
    ids = check_findings(f)
    b, d, rurl = copy.deepcopy(old), f["date"], CFG["report_url_base"] + f["date"] + ".md"
    partial = f["stage"] != "final"
    src = {"label": f"{long_date(d)} full report", "url": rurl}
    moved = {c["section"] for c in f.get("changes", []) if c.get("meaningful")}
    vs = f.get("vehicles", [])

    def sec(sid, lead, rows):
        s = next(x for x in b["sections"] if x["id"] == sid)
        status = "Moved" if sid in moved else ("Normal" if rows else "Quiet")
        s.update(status=status, lead=lead, source=src, rows=rows)
        s.pop("chart", None)

    def row(v, prefix=""):
        return {"label": prefix + v["label"], "value": value(v), "detail": "; ".join(facts(v)) + ".", "url": v["url"]}

    empty = f.get("empty_reason", "No listing cleared the checks today.")
    v2 = f.get("schema") == 2
    for t, sid in (("1", "tier-1"), ("2", "tier-2"), ("3", "tier-3")):
        tv = order([v for v in vs if str(v["tier"]) == t])
        ok = [v for v in tv if v.get("approved")]
        rows = [row(v, "" if not v2 else "Approved: " if v.get("approved") else "Lead: ") for v in tv]
        lead = (f"{len(tv)} listings, {sum(v.get('score') is not None for v in tv)} scored. " + "; ".join(f"{v['label']} {value(v)}" for v in tv[:3])) if tv else empty
        if v2 and tv:
            lead = (f"{len(ok)} approved: " + "; ".join(f"{v['label']} {value(v)}" for v in ok) if ok else "0 approved") + f". {len(tv) - len(ok)} supplementary leads, not recommendations."
        if t == "3":
            ls = f.get("leases", [])
            q = sum(l["class"] == "qualifying" for l in ls)
            rows.append({"label": "Tier 4: Lease takeovers and new lease specials", "value": f"{q} qualifying, {len(ls) - q} other", "detail": f.get("lease_note", "Lease research not completed."), "url": rurl})
            rows += [{"label": "Tier 4: " + l["label"], "value": l["value"], "detail": LEASE_CLASS[l["class"]] + "; " + l["detail"], "url": l["url"]} for l in ls]
        sec(sid, lead, rows)
    best = [ids[i] for i in f.get("best5", [])]
    sec("best-5", "Ranked from verified live listings. Confirm every total in writing." if best else "0 cleared. " + empty, [row(v, f"{n}. ") for n, v in enumerate(best, 1)])
    sat = f.get("saturday", {})
    sd = sat.get("date") or upcoming_saturday(d)
    sec("saturday-window", f"{long_date(sd)}: " + (sat.get("route") or "no verified stops."),
        [{"label": f"{'Optional stop' if s.get('optional') else 'Stop'} {n}. {ids[s['id']]['label']}", "value": value(ids[s["id"]]), "detail": f"{ids[s['id']]['seller']}, {s.get('address') or ids[s['id']]['location']}; {s['why']}", "url": ids[s["id"]]["url"]} for n, s in enumerate(sat.get("stops", []), 1)])
    ch = f.get("changes", [])
    sec("daily-changes", f.get("changes_lead", f"{len(ch)} items." if ch else "No confirmed changes."), [{k: c[k] for k in ("label", "value", "detail", "url")} for c in ch])
    b["meta"].update(runDate=d, asOf=f"{long_date(d)}. " + {"final": "Full scan", "partial": "Partial scan, more research pending", "fallback": "Status report, scan not completed"}[f["stage"]], sourceLabel=f.get("source_label", ""))
    b["notes"].update(dayRule=f.get("day_rule", "Partial publication." if partial else "Full scan published."), comparisonAvailable=bool(f.get("comparison_available")),
                      statusRule="Moved marks a change confirmed by comparing today with an earlier report. Normal marks current listings with no confirmed change.")
    b["metrics"] = [{"label": "Vehicles listed", "value": str(len(vs))}, {"label": "Verified live today", "value": str(sum(v["status"] in SCANNED for v in vs))}, {"label": "Coverage", "value": {"final": "Full run", "partial": "Partial", "fallback": "None"}[f["stage"]]}]
    b["holds"] = [h for h in f.get("holds", []) if h["date"] >= d]
    b["footer"] = src
    check_board(b)
    return b


def check_board(b):
    if list(b) != ["meta", "notes", "metrics", "holds", "sections", "footer"]:
        raise RadarError("dashboard data keys changed")
    if [s["id"] for s in b["sections"]] != CFG["section_ids"]:
        raise RadarError("dashboard sections changed")
    for s in b["sections"]:
        if s["status"] not in ("Quiet", "Normal", "Moved") or not all(isinstance(r.get(k), str) for r in s["rows"] for k in ("label", "value", "url")):
            raise RadarError(f"section {s['id']} is malformed")


def read_board(html):
    m = BLOCK.findall(html)
    if len(m) != 1:
        raise RadarError("dashboard must contain exactly one board-data block")
    try:
        return json.loads(m[0][1])
    except ValueError as x:
        raise RadarError(f"dashboard JSON is invalid: {x}")


def write_board(html, board):
    body = json.dumps(board, indent=2, ensure_ascii=False).replace("</", "<\\/")
    out = BLOCK.sub(lambda m: m.group(1) + body + m.group(3), html, count=1)
    if BLOCK.sub("", out) != BLOCK.sub("", html) or read_board(out) != board:
        raise RadarError("dashboard outside the data block would change")
    return out


def build_report(f):
    ids, d = check_findings(f), f["date"]
    o = [f"# DMV Vehicle Radar | {long_date(d)}", "", f"Stage: **{f['stage']}**. {f.get('summary', '')}", ""]
    vs = f.get("vehicles", [])
    cell = lambda s: str(s).replace("|", "/")
    for t, name in (("1", "Most Desirable"), ("2", "Most Practical"), ("3", "Most Affordable")):
        o += [f"## {t}. Tier {t}: {name}", ""]
        tv = order([v for v in vs if str(v["tier"]) == t])
        if f.get("schema") == 2 and tv:
            ok = [v for v in tv if v.get("approved")]
            tv = [v for v in tv if not v.get("approved")]
            o += ["### Approved picks", ""]
            for v in ok:
                o += [f"- **[{v['label']}]({v['url']})**, {value(v)}. {'; '.join(facts(v))}. Why: {v['why']} Biggest risk: {v['risks']} Negotiation target: {money(v['target']) if v.get('target') else 'not set'}. Out-the-door estimate: {money(v['otd']) if v.get('otd') else 'not enough data'}."]
            o += ([] if ok else ["None cleared today. The list is not padded."]) + ["", "### Supplementary leads, not recommendations", ""]
            if not tv:
                o.append("None.")
        elif not tv:
            o.append(f.get("empty_reason", "No listing cleared the checks today."))
        if tv:
            o += ["| Vehicle | Price | Miles | Score | Status | Seller | Details |", "|---|---:|---:|---:|---|---|---|"]
            for v in tv:
                sc = "Unscored" if v.get("score") is None else f"{v['score']:.1f}" + (" provisional" if v.get("provisional") else "")
                o.append(f"| [{cell(v['label'])}]({v['url']}) | {money(v.get('total') or v['advertised'])}{'' if v.get('total') else ' + fees'} | {v['mileage']:,} | {sc} | {LISTING_STATUS[v['status']]} | {cell(v['seller'])}, {cell(v['location'])} | {cell('; '.join(facts(v)[2:]))} |")
        o.append("")
        if t == "3":
            o += ["### Tier 4: Lease Takeovers and New Lease Specials", "", f.get("lease_note", "Lease research not completed."), ""]
            o += [f"- [{l['label']}]({l['url']}): {l['value']}. {LEASE_CLASS[l['class']]}. {l['detail']}" for l in f.get("leases", [])] + [""]
    o += ["## 4. Best 5 Overall", ""]
    for n, i in enumerate(f.get("best5", []), 1):
        v = ids[i]
        o += [f"{n}. **[{v['label']}]({v['url']})**, {value(v)}, Tier {v['tier']}, score {v['score']:.1f}{' provisional' if v.get('provisional') else ''}. {v.get('why', '')} Negotiation target: {money(v['target']) if v.get('target') else 'not set'}. Remaining life estimate: {v.get('life', 'not estimated')}. Risks: {v.get('risks', 'see inspection notes')}"]
    if not f.get("best5"):
        o.append("Zero cleared. The list is not padded.")
    sat = f.get("saturday", {})
    o += ["", "## 5. Saturday Window Shop", "", f"{long_date(sat.get('date') or upcoming_saturday(d))}. {sat.get('route') or 'No verified stops.'}", ""]
    for n, s in enumerate(sat.get("stops", []), 1):
        v = ids[s["id"]]
        o.append(f"{n}. {'Optional, only if the seller confirms: ' if s.get('optional') else ''}[{v['label']}]({v['url']}), {value(v)}. {v['seller']}, {s.get('address') or v['location']}. Why: {s['why']} Inspect: {v.get('inspect', '')}")
    o += ["", "## 6. Daily Changes", ""] + ([f"- **{c['label']}**: {c['value']}. {c['detail']}" for c in f.get("changes", [])] or ["No confirmed changes."])
    if f.get("contact_first"):
        o += ["", "Consider contacting first: " + ", ".join(ids[i]["label"] for i in f["contact_first"]) + "."]
    if f.get("removed"):
        o += ["", "### Sold or removed", ""] + [f"- {x['label']}: {x['evidence']}" for x in f["removed"]]
    if f.get("rejected"):
        o += ["", "### Rejected today", ""] + [f"- {r['label']}: {r['reason']}" for r in f["rejected"]]
    o += ["", "## 7. Research coverage and verification limitations", ""] + [f"- {c['source']}: {c['result']}" for c in f.get("coverage", [])]
    o += ["", f"[Dashboard]({CFG['dashboard_url']})", ""]
    return "\n".join(o)


def richness(report, stage=None):
    return len(set(re.findall(r"\]\((https://[^)]+)\)", report)) - {CFG["dashboard_url"]})


def report_stage(report):
    m = re.search(r"^Stage: \*\*(\w+)\*\*", report, re.M)
    return STAGE.get(m.group(1), 1) if m else 1


# ---------- git ----------
def git(repo, *a, ok=True):
    r = subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)
    if ok and r.returncode:
        raise RadarError(f"git {a[0]} failed: {r.stderr.strip()[-300:]}")
    return r


def show(repo, ref, path):
    r = git(repo, "show", f"{ref}:{path}", ok=False)
    return r.stdout if r.returncode == 0 else None


def publish(f, repo, sleep=time.sleep):
    check_findings(f)
    d, br = f["date"], CFG["branch"]
    if git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        raise RadarError("the publishing clone has local edits; use a clean clone")
    rp, dp, jp = f"{CFG['reports_dir']}/{d}.md", CFG["dashboard_path"], f"{CFG['data_dir']}/{d}.json"
    last = None
    for n in range(1, CFG["publish_attempts"] + 1):
        try:
            git(repo, "fetch", "origin", br)
            git(repo, "checkout", "-q", "--detach", "FETCH_HEAD")
            html = show(repo, "HEAD", dp)
            if html is None:
                raise RadarError("dashboard file is missing from the branch")
            board = read_board(html)
            if board["meta"]["runDate"] > d:
                return {"result": "skipped", "reason": f"dashboard already shows {board['meta']['runDate']}"}
            report, live = build_report(f), show(repo, "HEAD", rp)
            page = write_board(html, build_board(f, board))
            if live and live != report and (STAGE[f["stage"]], richness(report) + len(f.get("removed", []))) < (report_stage(live), richness(live)):
                return {"result": "skipped", "reason": "the published report is richer or from a later stage"}
            data = json.dumps(f, indent=2, ensure_ascii=False) + "\n"
            for p, body in ((rp, report), (dp, page), (jp, data)):
                q = pathlib.Path(repo) / p
                q.parent.mkdir(parents=True, exist_ok=True)
                q.write_text(body, encoding="utf-8")
            git(repo, "add", rp, dp, jp)
            if git(repo, "diff", "--cached", "--quiet", ok=False).returncode:
                git(repo, "-c", "user.name=DMV Vehicle Radar", "-c", "user.email=radar@users.noreply.github.com", "commit", "-q", "-m", f"Vehicle radar {d}: {f['stage']} report and dashboard")
                git(repo, "push", "origin", f"HEAD:refs/heads/{br}")
            git(repo, "fetch", "origin", br)
            for p, body in ((rp, report), (dp, page)):
                if show(repo, "FETCH_HEAD", p) != body:
                    raise RadarError(f"read-back of {p} does not match")
            sha = git(repo, "rev-parse", "--short", "FETCH_HEAD").stdout.strip()
            log("published", date=d, stage=f["stage"], commit=sha, attempt=n)
            return {"result": "published", "date": d, "stage": f["stage"], "commit": sha, "report": CFG["report_url_base"] + d + ".md"}
        except RadarError as x:
            last = str(x)
            log("attempt_failed", attempt=n, error=last)
            git(repo, "reset", "-q", "--hard", ok=False)
            if not last.startswith(("git fetch", "git push", "read-back")):
                break
            if n < CFG["publish_attempts"]:
                sleep(3 * 2 ** (n - 1))
    raise RadarError(f"publication failed: {last}")


def verify(repo, d):
    git(repo, "fetch", "origin", CFG["branch"])
    rep = show(repo, "FETCH_HEAD", f"{CFG['reports_dir']}/{d}.md")
    out = {"date": d, "report": bool(rep), "dashboard": False, "stage": None, "problems": []}
    if not rep:
        out["problems"].append("today's report is missing")
    try:
        b = read_board(show(repo, "FETCH_HEAD", CFG["dashboard_path"]) or "")
        check_board(b)
        out["dashboard_date"] = b["meta"]["runDate"]
        out["dashboard"] = b["meta"]["runDate"] == d
        if not out["dashboard"]:
            out["problems"].append(f"dashboard shows {b['meta']['runDate']}")
        out["board"] = b
    except (RadarError, KeyError) as x:
        out["problems"].append(str(x))
    if rep:
        out["stage"] = {v: k for k, v in STAGE.items()}[report_stage(rep)]
    out["ok"] = not out["problems"]
    return out


def fallback(repo, now=None):
    now = now or now_local()
    d = now.date().isoformat()
    if now.strftime("%H:%M") < CFG["fallback_after_local_time"]:
        return {"result": "waiting", "reason": "too early for the fallback"}
    if verify(repo, d)["ok"]:
        return {"result": "ok", "reason": "today is already published"}
    why = "The scheduled scan had not published when the safety check ran, so no listing was verified today."
    return publish({"date": d, "stage": "fallback", "summary": why + " Earlier reports remain in the archive.", "empty_reason": "No listings verified today.",
                    "source_label": "Status report only", "day_rule": why, "coverage": [{"source": "All sources", "result": "not searched"}]}, repo)


def email(repo, d):
    v = verify(repo, d)
    subject = f"DMV Vehicle Radar | {d}"
    if not v["ok"] or v["stage"] == "fallback":
        body = (f"Today's vehicle scan is not complete ({'; '.join(v['problems']) or 'only a status report was published'}). "
                f"No recommendations are included, because none were verified today.\n\nDashboard: {CFG['dashboard_url']}")
        return {"kind": "delayed", "subject": subject + " | Update delayed", "body": body}
    s = {x["id"]: x for x in v["board"]["sections"]}
    top = [f"{r['label']}: {r['value']}\n{r['url']}" for r in s["best-5"]["rows"][:3]]
    tail = f"Dashboard: {CFG['dashboard_url']}\nReport: {CFG['report_url_base']}{d}.md"
    parts = ["Good morning,", "\n\n".join(["Strongest verified vehicles today:"] + top) if top else "No vehicle cleared the ranking today."]
    if v["stage"] == "partial":
        n = next((m["value"] for m in v["board"]["metrics"] if m["label"] == "Verified live today"), "0")
        why = "" if top else " " + " ".join(re.sub(r"^0 cleared\. ", "", s["best-5"]["lead"]).split()[:35])
        parts.append(f"This is a partial scan. Individual listings opened: {n}.{why}")
    last = "Confirm price, title and availability with the seller, and get an independent inspection before paying anything."
    room = 175 - len(" ".join(parts + [last, tail]).split())
    ch = []
    for r in [r for r in s["daily-changes"]["rows"]]:
        line = f"{r['label']}: {r['value']}."
        if room - len(line.split()) < 14:
            break
        ch.append(line)
        room -= len(line.split())
    if ch:
        parts.append("What changed:\n" + "\n".join(ch))
    parts += [last, tail]
    body = "\n\n".join(parts)
    if len(body.split()) > 180:
        raise RadarError("email is over 180 words")
    return {"kind": "briefing", "subject": subject, "body": body}


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=["check", "publish", "fallback", "verify", "email"])
    p.add_argument("--findings"); p.add_argument("--repo", default="."); p.add_argument("--date")
    a = p.parse_args()
    d = a.date or now_local().date().isoformat()
    try:
        f = json.loads(pathlib.Path(a.findings).read_text()) if a.findings else None
        if a.cmd in ("check", "publish") and f is None:
            raise RadarError("--findings is required")
        if a.cmd == "check":
            check_findings(f); r = {"result": "valid", "vehicles": len(f.get("vehicles", []))}
        elif a.cmd == "publish":
            r = publish(f, a.repo)
        elif a.cmd == "fallback":
            r = fallback(a.repo)
        elif a.cmd == "email":
            r = email(a.repo, d)
        else:
            r = verify(a.repo, d); r.pop("board", None)
        print(json.dumps(r, indent=2, ensure_ascii=False))
        return 0 if r.get("ok", True) else 1
    except (RadarError, OSError, ValueError) as x:
        log("error", command=a.cmd, error=str(x))
        print(json.dumps({"result": "error", "error": str(x)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
