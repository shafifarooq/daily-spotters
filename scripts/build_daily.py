#!/usr/bin/env python3
"""Daily Spotters builder.

Pulls candidate radiology cases from open-licence sources, asks Gemini Flash to
reject unsuitable images and write a spoiler-free history, then writes
docs/data/today.json for the phone quiz page.

Stdlib only, so the GitHub Action needs no pip install.
Env:
  GEMINI_API_KEY   required
  TARGET           cards per day (default 20)
  DEBUG            "1" prints extra detail
"""
import base64
import datetime as dt
import json
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "docs", "data")
STATE_FILE = os.path.join(ROOT, "state", "seen.json")
TARGET = int(os.environ.get("TARGET", "20"))
MAX_CANDIDATES = int(os.environ.get("MAX_CANDIDATES", "70"))
TIME_BUDGET_S = int(os.environ.get("TIME_BUDGET_S", "2100"))
DEBUG = os.environ.get("DEBUG") == "1"
UA = "DailySpotters/1.0 (personal radiology revision tool; github.com/shafifarooq/daily-spotters)"
GEMINI_MODELS = [m for m in os.environ.get(
    "GEMINI_MODELS", "gemini-3.8-flash,gemini-3.7-flash,gemini-3.5-flash,gemini-flash-latest,gemini-3.5-flash-lite,gemini-flash-lite-latest,gemini-2.5-flash,gemini-2.5-flash-lite").split(",") if m]

# Share of the daily set from each source (rest from Europe PMC)
WIKI_SHARE = 0.2

EPMC_JOURNALS = [
    'JOURNAL:"BJR case reports"',
    'JOURNAL:"Radiology case reports"',
    '(ISSN:"1943-0922" OR ISSN:"1943-0930")',   # Journal of Radiology Case Reports
    '(ISSN:"0971-3026" OR ISSN:"1998-3808")',   # Indian J Radiol Imaging
]
OK_LICENCES = {"cc by", "cc by-nc", "cc by-nc-nd", "cc by-nc-sa", "cc0", "cc by-sa", "cc by-nd"}
WIKI_CATEGORY = os.environ.get("WIKI_CATEGORY", "Category:Radiopaedia")
XLINK = "{http://www.w3.org/1999/xlink}href"


def log(*a):
    print(*a, flush=True)


def http_get(url, binary=False, timeout=40, headers=None):
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        ctype = r.headers.get("Content-Type", "")
    return (data, ctype) if binary else data.decode("utf-8", "replace")


def clean(text, limit=None):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] if limit else text


# ---------------------------------------------------------------- Europe PMC

def epmc_candidates(n):
    """Return up to n candidate articles (dicts) from radiology case-report journals."""
    out = []
    journals = EPMC_JOURNALS[:]
    random.shuffle(journals)
    tries = 0
    while len(out) < n and tries < 12:
        tries += 1
        j = journals[tries % len(journals)]
        year = random.randint(2012, dt.date.today().year - 1)
        q = f"{j} AND OPEN_ACCESS:y AND IN_EPMC:y AND PUB_YEAR:{year}"
        url = ("https://www.ebi.ac.uk/europepmc/webservices/rest/search?" +
               urllib.parse.urlencode({"query": q, "format": "json", "pageSize": 200,
                                       "resultType": "core"}))
        try:
            res = json.loads(http_get(url)).get("resultList", {}).get("result", [])
        except Exception as e:
            log("  epmc search failed:", j, year, e)
            continue
        if DEBUG:
            log(f"  epmc {j} {year}: {len(res)} results")
        random.shuffle(res)
        for r in res[:max(3, n // 3)]:
            lic = (r.get("license") or "").lower().strip()
            if not r.get("pmcid") or lic not in OK_LICENCES:
                continue
            if any(o["pmcid"] == r["pmcid"] for o in out):
                continue
            out.append({
                "source": "epmc",
                "id": "epmc:" + r["pmcid"],
                "pmcid": r["pmcid"],
                "title": clean(r.get("title")),
                "abstract": clean(r.get("abstractText"), 2500),
                "journal": clean((r.get("journalInfo") or {}).get("journal", {}).get("title")),
                "year": r.get("pubYear"),
                "authors": clean(r.get("authorString"), 200),
                "licence": lic.upper(),
                "url": f"https://europepmc.org/article/PMC/{r['pmcid']}",
            })
    return out


PANEL_RE = re.compile(r"\(\s*[a-dA-D]\s*\)|\b[A-D]\s*[,:)]|\bpanel|\barrows?\b|\barrowhead", re.I)


S3 = "https://pmc-oa-opendata.s3.amazonaws.com"


def s3_files(pmcid):
    """List the latest version's files for an article in the PMC open-access S3 bucket."""
    xml = http_get(f"{S3}/?list-type=2&prefix={pmcid}.")
    keys = re.findall(r"<Key>([^<]+)</Key>", xml)
    if not keys:
        return None, []
    ver = max({k.split("/")[0] for k in keys}, key=lambda v: int(v.rsplit(".", 1)[-1]) if v.rsplit(".", 1)[-1].isdigit() else 0)
    return ver, [k for k in keys if k.startswith(ver + "/")]


def epmc_pick_figure(cand):
    """Fetch article XML + figures from the PMC open-access S3 bucket; choose the most spotter-like figure."""
    ver, keys = s3_files(cand["pmcid"])
    if not keys:
        return False
    xml_key = next((k for k in keys if k.endswith(".xml")), None)
    if not xml_key:
        return False
    xml = http_get(f"{S3}/{xml_key}")
    root = ET.fromstring(xml.encode("utf-8"))
    case_text = ""
    for sec in root.iter("sec"):
        t = sec.find("title")
        if t is not None and re.search(r"case|presentation|report", "".join(t.itertext()), re.I):
            case_text = clean(" ".join(sec.itertext()), 2500)
            break
    cand["case_text"] = case_text
    imgs = {k.split("/", 1)[1].rsplit(".", 1)[0]: k for k in keys if re.search(r"\.(jpe?g|png|gif)$", k, re.I)}
    figs = []
    for fig in root.iter("fig"):
        g = fig.find(".//graphic")
        if g is None or not g.get(XLINK):
            continue
        href = g.get(XLINK).rsplit(".", 1)[0] if re.search(r"\.(jpe?g|png|gif|tiff?)$", g.get(XLINK), re.I) else g.get(XLINK)
        if href not in imgs:
            continue
        cap_el = fig.find("caption")
        cap = clean(" ".join(cap_el.itertext())) if cap_el is not None else ""
        score = len(PANEL_RE.findall(cap)) * 3 + len(cap) / 400
        figs.append((score, imgs[href], cap))
    if not figs:
        return False
    figs.sort(key=lambda f: f[0])
    score, key, cap = figs[0]
    url = f"{S3}/{key}"
    data, ctype = http_get(url, binary=True)
    if len(data) < 5000:
        return False
    mime = ctype.split(";")[0]
    if not mime.startswith("image/"):
        mime = "image/png" if key.lower().endswith(".png") else "image/jpeg"
    cand.update(image_url=url, image_bytes=data, mime=mime, caption=cap)
    return True


# ----------------------------------------------------------------- Wikimedia

def wiki_api(params):
    params = dict(params, format="json", formatversion="2")
    return json.loads(http_get("https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params)))


def wiki_candidates(n):
    out = []
    try:
        cats = [WIKI_CATEGORY]
        sub = wiki_api({"action": "query", "list": "categorymembers", "cmtitle": WIKI_CATEGORY,
                        "cmtype": "subcat", "cmlimit": 500}).get("query", {}).get("categorymembers", [])
        random.shuffle(sub)
        cats += [s["title"] for s in sub[:6]]
        files = []
        for c in cats:
            r = wiki_api({"action": "query", "generator": "categorymembers", "gcmtitle": c,
                          "gcmtype": "file", "gcmlimit": 200, "prop": "imageinfo",
                          "iiprop": "url|extmetadata|mime", "iiurlwidth": 1400})
            files += r.get("query", {}).get("pages", [])
        if DEBUG:
            log(f"  wiki: {len(cats)} categories, {len(files)} files")
    except Exception as e:
        log("  wiki listing failed:", e)
        return out
    random.shuffle(files)
    for p in files:
        ii = (p.get("imageinfo") or [{}])[0]
        if not ii or not ii.get("mime", "").startswith("image/") or ii.get("mime") == "image/svg+xml":
            continue
        md = ii.get("extmetadata", {})
        g = lambda k: clean((md.get(k) or {}).get("value", ""))
        out.append({
            "source": "wiki",
            "id": "wiki:" + str(p.get("pageid")),
            "title": p.get("title", "").replace("File:", "").rsplit(".", 1)[0].replace("_", " "),
            "abstract": g("ImageDescription")[:2500],
            "case_text": "",
            "caption": g("ImageDescription")[:1500],
            "licence": g("LicenseShortName") or "see source",
            "authors": g("Artist")[:200],
            "url": ii.get("descriptionurl"),
            "image_url": ii.get("thumburl") or ii.get("url"),
            "journal": "Wikimedia Commons (Radiopaedia)",
        })
        if len(out) >= n:
            break
    return out


def wiki_fetch_image(cand):
    data, ctype = http_get(cand["image_url"], binary=True)
    if len(data) < 5000:
        return False
    cand.update(image_bytes=data, mime=ctype.split(";")[0] or "image/jpeg")
    return True


# -------------------------------------------------------------------- Gemini

PROMPT = """You are preparing a radiology SPOTTER card for a consultant radiologist (FRCR) who wants to stay sharp.
You are given ONE figure plus the source text it came from. Use ONLY the source text for facts; do not invent.

The figure may be a montage of several panels. If so, choose the SINGLE best panel that shows the key abnormality
WITHOUT arrows, arrowheads, circles, measurements or text labels pointing at or naming it. Small corner letters (A, B)
are fine. Give that panel's box as "panel_box": [ymin, xmin, ymax, xmax] on a 0-1000 scale of the whole figure.
If the figure is a single image, use [0, 0, 1000, 1000].

REJECT (usable=false) if:
- no panel is a diagnostic radiology image (charts, histology, clinical photos, diagrams, ECGs, endoscopy, tables)
- every radiology panel has arrows/annotations pointing at the abnormality
- the chosen panel is too small or low quality to interpret on a phone
- the source text does not make the final diagnosis clear
- the abnormality is not visible on the chosen panel
- it is a post-operative/implant check film with nothing to diagnose
- it shows a NORMAL study, a technique/sequence demonstration, a radiotherapy dose map, or a "before/after treatment" image
- the diagnosis is a procedure, device position or "postoperative state" rather than a disease or finding

If usable, return (all describing the CHOSEN PANEL only):
- history: max 25 words; age, sex, presenting complaint, relevant background. MUST NOT contain the diagnosis, a synonym, or any giveaway term.
- question: one short line, e.g. "What is the diagnosis?" or "Name the key finding."
- diagnosis: the confirmed final diagnosis as a crisp name
- findings: 2-4 short strings describing what is visible on the chosen panel
- teaching: 1-2 sentences, a high-yield pearl or key differential grounded in the source
- modality: one of XR, CT, MRI, US, Fluoro, NM, Mammo, Angio, Other
- system: one of Neuro, Head&Neck, Chest, Cardiac, GI, Hepatobiliary, GU, Gynae/Obs, Breast, MSK, Paeds, Vascular, Other
- difficulty: 1 (classic), 2 (moderate), 3 (hard)

Return JSON only:
{"usable": bool, "reject_reason": str, "panel_box": [int,int,int,int], "history": str, "question": str,
 "diagnosis": str, "findings": [str], "teaching": str, "modality": str, "system": str, "difficulty": int}

SOURCE TITLE: {title}
FIGURE CAPTION: {caption}
ABSTRACT / DESCRIPTION: {abstract}
CASE TEXT: {case_text}
"""


class QuotaGone(Exception):
    pass


DEAD = set()


def gemini(cand, key):
    prompt = (PROMPT.replace("{title}", cand.get("title", ""))
              .replace("{caption}", cand.get("caption", ""))
              .replace("{abstract}", cand.get("abstract", ""))
              .replace("{case_text}", cand.get("case_text", "")))
    body = {
        "contents": [{"parts": [
            {"text": prompt},
            {"inline_data": {"mime_type": cand["mime"], "data": base64.b64encode(cand["image_bytes"]).decode()}},
        ]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
    }
    last = None
    if all(m in DEAD for m in GEMINI_MODELS):
        raise QuotaGone("all Gemini models out of quota")
    for model in [m for m in GEMINI_MODELS if m not in DEAD]:
        for attempt in range(2):
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                data=json.dumps(body).encode(), method="POST",
                headers={"Content-Type": "application/json", "x-goog-api-key": key})
            try:
                with urllib.request.urlopen(req, timeout=75) as r:
                    resp = json.loads(r.read())
                parts = resp["candidates"][0]["content"]["parts"]
                text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
                text = re.sub(r"^```(json)?|```$", "", text.strip()).strip()
                cand["_model"] = model
                return json.loads(text)
            except urllib.error.HTTPError as e:
                msg = e.read().decode("utf-8", "replace")
                last = f"{model} HTTP {e.code}: {clean(msg, 500)}"
                if e.code in (404, 400) and ("model" in msg.lower() or "not found" in msg.lower()):
                    DEAD.add(model)
                    break
                if e.code == 429:
                    if attempt == 0 and ("per minute" in msg.lower() or "perminute" in msg.lower().replace(" ", "")):
                        time.sleep(30)
                        continue
                    DEAD.add(model)
                    log(f"   dropping {model} (quota)")
                    break
                break  # 5xx overload: try the next model straight away
            except Exception as e:
                last = f"{model}: {e}"
                break
        if DEBUG:
            log("   gemini fallback:", last[:160])
    if all(m in DEAD for m in GEMINI_MODELS):
        raise QuotaGone(last)
    raise RuntimeError(last)


GIVEAWAY_STOP = {"the", "of", "and", "with", "a", "an", "in", "on", "to", "left", "right", "case", "report",
                 "rare", "unusual", "presentation", "imaging", "findings", "disease", "syndrome", "tumour",
                 "tumor", "patient", "acute", "chronic", "bilateral", "primary", "secondary"}


def leaks(history, diagnosis):
    words = {w for w in re.findall(r"[a-z]{5,}", diagnosis.lower()) if w not in GIVEAWAY_STOP}
    h = history.lower()
    return [w for w in words if w in h]


def probe_models(key):
    """Keep only models this key can call right now, in preference order."""
    try:
        listing = json.loads(http_get("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
                                      headers={"x-goog-api-key": key}))
        names = {m["name"].split("/")[-1] for m in listing.get("models", [])
                 if "generateContent" in m.get("supportedGenerationMethods", [])}
        flash = sorted(n for n in names if "flash" in n and "image" not in n and "tts" not in n
                       and "audio" not in n and "live" not in n)
        log("  gemini flash models on this key:", ", ".join(flash))
        keep = [m for m in GEMINI_MODELS if m in names]
        if keep:
            GEMINI_MODELS[:] = keep
    except Exception as e:
        log("  model listing failed:", e)
    log("  using models:", GEMINI_MODELS)


# ---------------------------------------------------------------------- main

def main():
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        sys.exit("GEMINI_API_KEY missing")
    start = time.time()
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).date().isoformat()
    os.makedirs(os.path.join(DATA_DIR, "archive"), exist_ok=True)
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    seen = set(json.load(open(STATE_FILE))) if os.path.exists(STATE_FILE) else set()
    probe_models(key)

    n_wiki = round(TARGET * WIKI_SHARE)
    log(f"== {today}: target {TARGET} ({n_wiki} wiki), {len(seen)} already seen")
    wiki = [c for c in wiki_candidates(n_wiki * 4) if c["id"] not in seen]
    epmc = [c for c in epmc_candidates(MAX_CANDIDATES) if c["id"] not in seen]
    log(f"candidates: wiki {len(wiki)}, epmc {len(epmc)}")

    # top up an existing set for today rather than replacing it
    accepted, rejects = [], {}
    tp = os.path.join(DATA_DIR, "today.json")
    if os.path.exists(tp):
        try:
            prev = json.load(open(tp))
            if prev.get("date") == today:
                accepted = prev.get("items", [])
                log(f"topping up existing set of {len(accepted)}")
        except Exception:
            pass
    if len(accepted) >= TARGET:
        log("already complete"); return
    queues = {"wiki": wiki, "epmc": epmc}
    tried = 0
    quota_gone = False
    # first two passes respect the mix; last two fill any shortfall from either pool
    for src, cap in (("wiki", n_wiki), ("epmc", TARGET - n_wiki), ("epmc", TARGET), ("wiki", TARGET)):
        if quota_gone:
            break
        while queues[src] and sum(1 for a in accepted if a["source"] == src) < cap:
            if len(accepted) >= TARGET or time.time() - start > TIME_BUDGET_S or tried >= MAX_CANDIDATES:
                break
            c = queues[src].pop(0)
            tried += 1
            try:
                ok = epmc_pick_figure(c) if src == "epmc" else wiki_fetch_image(c)
                if not ok:
                    rejects["no usable figure"] = rejects.get("no usable figure", 0) + 1
                    continue
                time.sleep(9)  # free tier allows only a few requests per minute
                g = gemini(c, key)
            except QuotaGone as e:
                log("  Gemini quota exhausted, stopping:", str(e)[:200])
                quota_gone = True
                break
            except Exception as e:
                log(f"  ! {c['id']}: {str(e)[:300]}")
                rejects["error"] = rejects.get("error", 0) + 1
                continue
            seen.add(c["id"])  # only mark seen once Gemini has judged it
            if not g.get("usable"):
                r = (g.get("reject_reason") or "rejected")[:60]
                rejects[r] = rejects.get(r, 0) + 1
                if DEBUG:
                    log(f"  - {c['id']}: {r}")
                continue
            leak = leaks(g.get("history", ""), g.get("diagnosis", ""))
            if leak:
                rejects["history leaked diagnosis"] = rejects.get("history leaked diagnosis", 0) + 1
                if DEBUG:
                    log(f"  - {c['id']}: leak {leak}")
                continue
            if any(a["diagnosis"].lower() == (g.get("diagnosis") or "").lower() for a in accepted):
                rejects["duplicate diagnosis today"] = rejects.get("duplicate diagnosis today", 0) + 1
                continue
            crop = None
            pb = g.get("panel_box")
            if isinstance(pb, list) and len(pb) == 4 and all(isinstance(v, (int, float)) for v in pb):
                y0, x0, y1, x1 = [max(0, min(1000, v)) / 1000 for v in pb]
                if x1 - x0 > 0.05 and y1 - y0 > 0.05 and (x1 - x0) * (y1 - y0) < 0.97:
                    crop = [round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)]
            card = {
                "id": c["id"], "source": src, "image": c["image_url"], "crop": crop,
                "history": g.get("history", ""), "question": g.get("question") or "What is the diagnosis?",
                "diagnosis": g.get("diagnosis", ""), "findings": g.get("findings", [])[:4],
                "teaching": g.get("teaching", ""), "modality": g.get("modality", "Other"),
                "system": g.get("system", "Other"), "difficulty": g.get("difficulty", 2),
                "ref_title": c.get("title", ""), "ref_journal": c.get("journal", ""),
                "ref_year": c.get("year"), "ref_authors": c.get("authors", ""),
                "ref_url": c.get("url"), "licence": c.get("licence", ""),
            }
            accepted.append(card)
            log(f"  + [{len(accepted):2d}] {card['system']}/{card['modality']}: {card['diagnosis']}  ({c.get('_model')})")
            time.sleep(4)

    random.shuffle(accepted)
    out = {"date": today, "generated": dt.datetime.now(dt.timezone.utc).isoformat(),
           "count": len(accepted), "tried": tried, "rejects": rejects, "items": accepted}
    for path in (os.path.join(DATA_DIR, "today.json"), os.path.join(DATA_DIR, "archive", f"{today}.json")):
        with open(path, "w") as f:
            json.dump(out, f, indent=1, ensure_ascii=False)
    with open(STATE_FILE, "w") as f:
        json.dump(sorted(seen), f)
    idx_path = os.path.join(DATA_DIR, "archive", "index.json")
    days = sorted({p[:-5] for p in os.listdir(os.path.join(DATA_DIR, "archive"))
                   if re.match(r"\d{4}-\d\d-\d\d\.json$", p)}, reverse=True)
    json.dump(days, open(idx_path, "w"))
    log(f"== done: {len(accepted)}/{TARGET} accepted from {tried} tried in {int(time.time()-start)}s")
    log("rejects:", json.dumps(rejects, indent=1))
    if len(accepted) < TARGET // 2:
        sys.exit(f"Only {len(accepted)} cards accepted")


if __name__ == "__main__":
    main()
