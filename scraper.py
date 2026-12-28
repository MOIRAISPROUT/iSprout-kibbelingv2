#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
scraper.py — iSprout Sales Radar v7

Wat dit script elke dag doet:
  1. Leest de kantorenlijst (CSV).
  2. Scraapt per kantoor de carrierepagina's: open vacatures (JSON-LD + links).
  3. Zoekt nieuws van de laatste NIEUWS_DAGEN dagen via Google News.
  4. Kijkt of de homepage van een kantoor veranderd is.
  5. Berekent per kantoor: FIT (past dit kantoor bij iSprout?) en
     INTENTIE (is er nu een reden om te bellen?).
  6. Schrijft leads.json (voor het dashboard) en state.json (voor morgen).

Alleen het blok INSTELLINGEN hieronder hoef je aan te passen.
"""

import csv
import io
import json
import os
import re
import sys
import hashlib
import datetime
import urllib.request
import urllib.parse
from html import unescape
from concurrent.futures import ThreadPoolExecutor

import feedparser

# ============================ INSTELLINGEN ============================

BRON = "Kantorenlijst_audit_NL(Kantorenlijst).csv"   # naam van je CSV in de repo
LEADS_BESTAND = "leads.json"                          # output voor het dashboard
STATE_BESTAND = "state.json"                          # onthoudt wat al gezien is

NIEUWS_DAGEN = 60        # nieuws ouder dan dit telt niet mee
WERKERS = 8              # aantal parallelle taken (hoger = sneller, maar wees aardig voor websites)
FIT_MIN_FTE = 10         # kleiner dan dit: te klein voor iSprout
FIT_MAX_FTE = 150        # groter dan dit: vaak centraal ingekocht
MAX_VACATURES = 40       # maximaal aantal vacatures per kantoor
MAX_PAGINAS = 4          # maximaal aantal carrierepagina's per kantoor

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# Kantoren waar je niet op hoeft te jagen (grote landelijke/netwerkkantoren)
GROTE_KANTOREN = (
    "deloitte", "pwc", "pricewaterhouse", "kpmg", "ernst & young", "ey accountants",
    "bdo", "grant thornton", "forvis mazars", "baker tilly",
)

# Woorden die op een vacature-/carrierepagina wijzen
CARRIERE_WOORDEN = ("vacature", "vacatures", "werken-bij", "werken bij",
                    "carriere", "carrière", "jobs", "solliciteer")

# Woorden die in een vacaturetitel moeten zitten om iSprout-relevant te zijn
RELEVANTE_ROLLEN = ("assistent", "boekhoud", "salaris", "audit", "accountant",
                    "medewerker", "administrat", "junior", "starter", "controle")
NIET_RELEVANT = ("partner", "directeur", "vennoot", "manager", "leidinggevend",
                 "hoofd ", "controller")

# Nieuws-signaalwoorden (hoe zwaar ze wegen)
SIGNAAL_WOORDEN = {"overname": 3, "fusie": 3, "groei": 2, "groeit": 2,
                   "vacature": 2, "werving": 3, "uitbested": 5, "outsourc": 5,
                   "backoffice": 4, "werkdruk": 3, "capaciteit": 4}

# Offshoring-signaalwoorden (extra zwaar: dit is precies waar iSprout op speelt)
AGENT_WOORDEN = {"offshor": 6, "nearshor": 6, "farshor": 5, "outsourc": 6,
                 "uitbested": 6, "zuid-afrika": 8, "south africa": 8,
                 "kaapstad": 8, "remote": 4, "op afstand": 3}

# ============================ HULPMIDDELEN ============================

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,4}")
TEL_RE = re.compile(r"(?:\+31|0031|0)[\s\-/(]?(?:\(0\))?[\s\-/]?"
                    r"(?:6[\s\-/]?\d{7}|\d{1,3}[\s\-/]?\d{6,8})(?!\d)")
ROL_PAT = re.compile(r"\b(managing partner|managing director|mede[- ]directeur|regiodirecteur|"
                     r"hr[- ]?manager|hr[- ]?adviseur|personeels[a-z]*|recruiter|wervings[a-z]*|"
                     r"partner|directeur|vennoot|zakelijk leider|office manager)\b", re.I)
STOP = {"accountants", "accountancy", "accountant", "adviseurs", "advies", "en", "van",
        "de", "den", "der", "het", "the", "groep", "group", "nieuws", "contact", "home",
        "over", "ons", "meer", "lezen", "wij", "onze", "bv", "nv", "team"}

NAV_LABELS = ("vacatures", "vacature", "werken bij", "jobs", "carriere", "carrière",
              "open vacatures", "bekijk vacatures", "alle vacatures", "vacatures bekijken")
DETAIL_HINTS = ("/vacature", "/vacancy", "/job/", "/jobs/", "/v-", "/sollicit")


def haal(url, timeout=12):
    """Haal een pagina op als tekst. Geeft '' terug bij elke fout."""
    if not url:
        return ""
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept-Language": "nl-NL,nl;q=0.9,en;q=0.5",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            ct = r.headers.get("Content-Type") or "text/html"
            if "text" not in ct.lower() and "html" not in ct.lower() and "json" not in ct.lower():
                return ""
            raw = r.read(800_000)
            enc = ct.split("charset=")[-1].strip("'\" ;") if "charset=" in ct else "utf-8"
            try:
                return raw.decode(enc, "ignore")
            except LookupError:
                return raw.decode("utf-8", "ignore")
    except Exception:
        return ""


def tekst_regels(html):
    html = re.sub(r"<(script|style).*?</\1>", " ", html, flags=re.S | re.I)
    html = re.sub(r"<[^>]+>", "\n", html)
    regels = [re.sub(r"\s+", " ", l).strip() for l in unescape(html).split("\n")]
    return [l for l in regels if l]


def schoon_tekst(t):
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", t or ""))).strip()


def anchors(html):
    return re.findall(r'<a[^>]+href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', html, re.I | re.S)


# ---------- contacten (uit de oude versie, werkt goed) ----------

def tel_schoon(t):
    t = (t or "").strip()
    d = re.sub(r"\D", "", t)
    if 9 <= len(d) <= 12 and t.startswith(("0", "+31", "0031")):
        return t
    return ""


def email_schoon(e):
    return "" if re.search(r"\.(png|jpe?g|gif|webp|svg)$", e or "", re.I) else e


def naam_voor_rol(regel, pos):
    woorden = regel[:pos].rstrip(":·|—–- ").split()
    cur = []
    for w in reversed(woorden):
        if (w[:1].isupper() and len(w) > 1 and w.lower() not in STOP
                and not any(ch.isdigit() for ch in w)):
            cur.append(w)
            if len(cur) == 3:
                break
        else:
            break
    if len(cur) >= 2:
        return " ".join(reversed(cur))
    return ""


def contacten_uit_regels(regels):
    gevonden = {}
    for idx, regel in enumerate(regels):
        m = ROL_PAT.search(regel)
        if not m:
            continue
        naam = naam_voor_rol(regel, m.start())
        if not naam:
            continue
        rol = m.group(0).lower()
        nxt = regels[idx + 1] if idx + 1 < len(regels) else ""
        em, tm = "", ""
        for bron in (regel, nxt):
            mm = EMAIL_RE.search(bron)
            if mm:
                em = email_schoon(mm.group(0))
                break
        for bron in (regel, nxt):
            mm = TEL_RE.search(bron)
            if mm:
                tm = tel_schoon(mm.group(0))
                break
        item = gevonden.setdefault(naam.lower(), {"naam": naam, "rol": rol, "email": em, "tel": tm})
        if em and not item["email"]:
            item["email"] = em
        if tm and not item["tel"]:
            item["tel"] = tm
    return list(gevonden.values())


# ---------- vacatures ----------

def _loop_jsonld(obj, uit):
    if isinstance(obj, list):
        for o in obj:
            _loop_jsonld(o, uit)
    elif isinstance(obj, dict):
        t = obj.get("@type")
        typen = t if isinstance(t, list) else [t]
        if any(str(x).lower() == "jobposting" for x in typen if x):
            titel = obj.get("title") or obj.get("name") or ""
            if titel:
                uit.append((str(titel), obj.get("url") or ""))
        for k in ("@graph", "itemListElement", "item"):
            if k in obj:
                _loop_jsonld(obj[k], uit)


def jsonld_vacatures(html):
    uit = []
    for m in re.finditer(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            data = json.loads(m.group(1).strip())
        except Exception:
            continue
        _loop_jsonld(data, uit)
    return uit


def vacatures_uit_paginas(paginas):
    """paginas = [(html, pagina_url), ...] -> lijst {'titel','url'}"""
    uit, gezien = [], set()
    for html, purl in paginas:
        for titel, url in jsonld_vacatures(html):
            vol = urllib.parse.urljoin(purl, url) if url else purl
            if vol in gezien:
                continue
            gezien.add(vol)
            uit.append({"titel": schoon_tekst(titel)[:160] or "vacature", "url": vol})
        for href, txt in anchors(html):
            titel = schoon_tekst(txt)
            hay = (href + " " + titel).lower()
            if not any(w in hay for w in CARRIERE_WOORDEN):
                continue
            vol = urllib.parse.urljoin(purl, href.strip())
            if not vol.startswith("http") or vol in gezien:
                continue
            laag = titel.lower().strip(" >»-•")
            if laag in NAV_LABELS:
                continue
            if not (any(d in vol.lower() for d in DETAIL_HINTS) or len(titel) > 18):
                continue
            gezien.add(vol)
            uit.append({"titel": titel[:160] or "vacature", "url": vol})
        if len(uit) >= MAX_VACATURES:
            break
    return uit[:MAX_VACATURES]


def rol_relevant(titel):
    t = (titel or "").lower()
    if any(n in t for n in NIET_RELEVANT):
        return False
    return (any(r in t for r in RELEVANTE_ROLLEN)
            or "vacature" in t or "vacancy" in t)


def scan_site(base):
    res = {"vacatures": [], "contacten": [], "email": "", "tel": "",
           "carriere_url": "", "hash": "", "agent_site": 0}
    if not base:
        return res
    home = haal(base)
    if not home:
        return res
    res["hash"] = hashlib.md5(home.encode("utf-8", "ignore")).hexdigest()
    regels = tekst_regels(home)
    res["contacten"] += contacten_uit_regels(regels)
    res["agent_site"] = sum(len(re.findall(re.escape(k), home, re.I)) for k in AGENT_WOORDEN)

    carr, team = [], []
    for href, txt in anchors(home):
        vol = urllib.parse.urljoin(base, href.strip())
        if not vol.startswith("http"):
            continue
        hay = (href + " " + schoon_tekst(txt)).lower()
        if any(w in hay for w in CARRIERE_WOORDEN) and vol not in carr and len(carr) < MAX_PAGINAS:
            carr.append(vol)
        elif (any(w in hay for w in ("team", "over-ons", "over ons", "medewerkers",
                                     "onze mensen", "contact"))
              and vol not in team and len(team) < 2
              and vol.rstrip("/") != base.rstrip("/")):
            team.append(vol)
    if carr:
        res["carriere_url"] = carr[0]

    paginas = [(home, base)]
    for c in carr[:MAX_PAGINAS]:
        html = haal(c)
        if html:
            paginas.append((html, c))
    for t in team:
        html = haal(t)
        if html:
            paginas.append((html, t))
            res["contacten"] += contacten_uit_regels(tekst_regels(html))
    res["vacatures"] = vacatures_uit_paginas(paginas)

    for e in EMAIL_RE.findall(home):
        e = email_schoon(e)
        if not e:
            continue
        if re.match(r"^(info|contact|office|hello|welcome)@", e, re.I):
            res["email"] = e
            break
        if not res["email"]:
            res["email"] = e
    m = TEL_RE.search("\n".join(regels))
    res["tel"] = tel_schoon(m.group(0)) if m else ""

    uniek, gezien = [], set()
    for c in res["contacten"]:
        k = (c["naam"].lower(), c["rol"][:12])
        if k in gezien:
            continue
        gezien.add(k)
        uniek.append(c)
    res["contacten"] = uniek[:8]
    return res


# ---------- nieuws ----------

def google_nieuws(query, sinds):
    url = ("https://news.google.com/rss/search?q=" + urllib.parse.quote(query)
           + "&hl=nl&gl=NL&ceid=NL:nl")
    try:
        feed = feedparser.parse(url)
    except Exception:
        return []
    out = []
    for e in getattr(feed, "entries", [])[:40]:
        titel = getattr(e, "title", "") or ""
        datum = ""
        pp = getattr(e, "published_parsed", None)
        if pp:
            d = datetime.date(pp[0], pp[1], pp[2])
            if d < sinds:
                continue
            datum = d.isoformat()
        out.append({"titel": schoon_tekst(titel), "link": getattr(e, "link", ""), "datum": datum})
    return out


# ---------- CSV ----------

def lees_csv(pad):
    try:
        ruw = open(pad, "rb").read()
    except FileNotFoundError:
        sys.exit(f"Bronbestand '{pad}' niet gevonden — staat de CSV in de repo?")
    tekst = None
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            tekst = ruw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if tekst is None:
        sys.exit("Onleesbare codering in de CSV.")

    rijen = list(csv.reader(io.StringIO(tekst)))
    kop = rijen[0] if rijen else []

    def vind(woorden):
        for i, h in enumerate(kop):
            if any(w in (h or "").lower() for w in woorden):
                return i
        return None

    site_i = vind(["website", "url", "internet", "homepage"])

    def kolom(rij, i):
        return rij[i].strip() if i is not None and i < len(rij) else ""

    def getal(s):
        s = (s or "").replace(",", "").strip()
        try:
            return float(s) if s else None
        except ValueError:
            return None

    # coordinaten: overnemen uit de vorige leads.json (die staan er al in)
    coord = {}
    try:
        for l in json.load(open(LEADS_BESTAND, encoding="utf-8")).get("leads", []):
            coord[str(l.get("name", "")).lower()] = (l.get("lat", 52.15), l.get("lng", 5.30))
    except Exception:
        pass

    kantoren = {}
    for rij in rijen[1:]:
        org = kolom(rij, 3)
        if not org or len(org) < 3:
            continue
        key = org.lower()
        if key in kantoren:
            continue
        website = kolom(rij, site_i)
        if website and not website.lower().startswith("http"):
            website = "https://" + website
        netwerk = kolom(rij, 15)
        lat, lng = coord.get(key, (52.15, 5.30))
        kantoren[key] = {
            "name": org,
            "city": kolom(rij, 4).title(),
            "lat": lat, "lng": lng,
            "klasse": kolom(rij, 5) or "Onbekend",
            "fte": getal(kolom(rij, 8)),
            "omzet": getal(kolom(rij, 9)),
            "netwerk": netwerk or "Onbekend",
            "internationaal": bool(netwerk) and "onbekend" not in netwerk.lower(),
            "eigenaar": "" if kolom(rij, 0).lower() == "x" else kolom(rij, 0),
            "website": website,
        }
    print(f"{len(rijen) - 1} rijen ingelezen -> {len(kantoren)} unieke kantoren")
    return kantoren


# ---------- SCORES ----------

def fit_score(k):
    """Past dit kantoor bij iSprout? (0-100, verandert weinig per dag)"""
    s = 50
    fte = k.get("fte")
    if fte:
        if fte < FIT_MIN_FTE:
            s -= 25
        elif fte <= FIT_MAX_FTE:
            s += 25
        elif fte <= FIT_MAX_FTE * 2:
            s += 5
        elif fte <= FIT_MAX_FTE * 6:
            s -= 10
        else:
            s -= 30
    naam = k["name"].lower()
    if any(g in naam for g in GROTE_KANTOREN):
        s -= 45
    if k.get("internationaal"):
        s -= 10
    s += 10 if k.get("website") else -10
    kl = (k.get("klasse") or "").lower()
    if "top 50" in kl and "buiten" not in kl:
        s += 5
    return max(0, min(100, s))


def intent_score(n_rel, n_nieuw, streak, n_nieuws, n_agent, site_gewijzigd):
    """Is er nu een reden om te bellen? (0-100, verandert elke dag)"""
    s = 0
    s += min(35, n_rel * 10)
    s += min(20, n_nieuw * 10)
    s += min(15, streak * 3)
    s += min(15, n_nieuws * 4)
    s += min(25, n_agent * 12)
    if site_gewijzigd:
        s += 5
    return min(100, s)


# ---------- WERKER PER KANTOOR ----------

def scan_kantoor(k, key, oud_vacatures, oud_hash, oud_streak, sinds):
    naam = k["name"]
    q = (f'"{naam}" (overname OR fusie OR groei OR vacature OR uitbesteden OR outsourcing '
         f'OR offshoring OR remote)')
    sig, agent = [], []
    for it in google_nieuws(q, sinds):
        t = it["titel"].lower()
        a = sum(w for ww, w in AGENT_WOORDEN.items() if ww in t)
        g = sum(w for ww, w in SIGNAAL_WOORDEN.items() if ww in t)
        if a:
            agent.append({**it, "gewicht": a})
        elif g:
            sig.append({**it, "gewicht": g})

    site = scan_site(k.get("website", ""))
    vacts = [v for v in site["vacatures"] if rol_relevant(v["titel"])]
    nieuw = [v for v in vacts if v["url"] not in oud_vacatures]
    gewijzigd = bool(site["hash"]) and bool(oud_hash) and site["hash"] != oud_hash
    streak = (oud_streak + 1) if len(vacts) >= 2 else 0

    return {"vacts": vacts, "nieuw": nieuw, "sig": sig, "agent": agent,
            "site": site, "gewijzigd": gewijzigd, "streak": streak}


# ---------- MAIN ----------

def main():
    vandaag = datetime.date.today()
    sinds = vandaag - datetime.timedelta(days=NIEUWS_DAGEN)
    kantoren = lees_csv(BRON)

    oud_leads = {}
    try:
        oud_leads = json.load(open(LEADS_BESTAND, encoding="utf-8"))
    except Exception:
        print("Geen vorige leads.json — eerste meting.")
    vorige = {str(l.get("name", "")).lower(): l for l in oud_leads.get("leads", [])}

    state = {"vacatures": {}, "hash": {}, "streak": {}}
    try:
        state.update(json.load(open(STATE_BESTAND, encoding="utf-8")))
    except Exception:
        pass
    nieuw_state = {"datum": vandaag.isoformat(),
                   "vacatures": dict(state.get("vacatures", {})),
                   "hash": dict(state.get("hash", {})),
                   "streak": dict(state.get("streak", {}))}

    def taak(item):
        key, k = item
        try:
            return key, scan_kantoor(
                k, key,
                set(state.get("vacatures", {}).get(key, [])),
                state.get("hash", {}).get(key, ""),
                int(state.get("streak", {}).get(key, 0) or 0),
                sinds,
            )
        except Exception as ex:
            print(f"  fout bij {k['name']}: {ex}")
            return key, None

    with ThreadPoolExecutor(max_workers=WERKERS) as ex:
        resultaten = dict(ex.map(taak, kantoren.items()))

    leads, wijzigingen = [], []
    tot_vac = tot_nieuw = tot_agent = 0

    for key, k in kantoren.items():
        r = resultaten.get(key)
        if not r:
            continue
        vacts, nieuw, sig, agent = r["vacts"], r["nieuw"], r["sig"], r["agent"]
        site = r["site"]
        fit = fit_score(k)
        intent = intent_score(len(vacts), len(nieuw), r["streak"], len(sig),
                              len(agent), r["gewijzigd"] or site["agent_site"] >= 2)
        score = round(0.45 * fit + 0.55 * intent)

        p = vorige.get(key)
        vorige_score = int(p.get("score_out") or 0) if p else 0
        delta = score - vorige_score if p else 0

        redenen = []
        if vacts:
            titels = ", ".join(v["titel"][:60] for v in vacts[:2])
            redenen.append(f"💼 {len(vacts)} open vacature(s): {titels}")
        if nieuw:
            redenen.append(f"🆕 {len(nieuw)} vacature(s) nieuw sinds gisteren")
        if r["streak"] >= 3:
            redenen.append(f"🧲 al {r['streak']} scans vacatures open")
        if agent:
            redenen.append("🚨 offshoring-signaal: " + " | ".join(a["titel"][:80] for a in agent[:2]))
        if r["gewijzigd"]:
            redenen.append("🌐 website is veranderd")
        if site["agent_site"] >= 2:
            redenen.append("🌐 website noemt zelf offshoring/remote/Zuid-Afrika")
        if sig:
            redenen.append("📰 " + " | ".join(s["titel"][:80] for s in sig[:2]))

        leads.append({
            **k,
            "fit": fit, "intent": intent, "score": score,
            "score_out": score, "score_nl": fit,
            "delta_out": delta, "delta_nl": 0,
            "vacatures": len(vacts), "vacatures_site": len(site["vacatures"]),
            "nieuwe_vacatures": len(nieuw), "vac_streak": r["streak"],
            "vacatures_lijst": vacts[:20],
            "signalen": sig, "agent_meldingen": [a["titel"] for a in agent],
            "carriere_url": site["carriere_url"],
            "suggesties": site["contacten"],
            "email_algemeen": site["email"], "tel_algemeen": site["tel"],
            "website_gewijzigd": r["gewijzigd"],
            "anomalie": redenen[0] if redenen else None,
            "waarom": redenen,
            "nieuwe_signalen": len(sig), "vac_delta": 0, "site_delta": 0,
        })

        if redenen:
            wijzigingen.append({"naam": k["name"], "city": k["city"],
                                "tekst": " · ".join(redenen), "gewicht": score})

        if vacts:
            nieuw_state["vacatures"][key] = [v["url"] for v in vacts]
        if site["hash"]:
            nieuw_state["hash"][key] = site["hash"]
        nieuw_state["streak"][key] = r["streak"]

        tot_vac += len(vacts)
        tot_nieuw += len(nieuw)
        tot_agent += len(agent)

    leads.sort(key=lambda l: l["score"], reverse=True)
    wijzigingen.sort(key=lambda w: w["gewicht"], reverse=True)

    with open(LEADS_BESTAND, "w", encoding="utf-8") as f:
        json.dump({
            "gegenereerd": str(datetime.datetime.now()),
            "vorige_scan": oud_leads.get("gegenereerd"),
            "bron": "CSV + carrierepaginas (vacatures) + Google News (laatste "
                    f"{NIEUWS_DAGEN} dagen) + homepage-wijzigingen",
            "let_op": "Scores zijn automatisch. 'fit' = past het kantoor bij iSprout, "
                      "'intent' = is er nu een reden om te bellen.",
            "wijzigingen": wijzigingen[:40],
            "leads": leads,
        }, f, ensure_ascii=False, indent=1)

    with open(STATE_BESTAND, "w", encoding="utf-8") as f:
        json.dump(nieuw_state, f, ensure_ascii=False, indent=1)

    print(f"\nKlaar — {len(leads)} kantoren, {tot_vac} vacatures gevonden, "
          f"{tot_nieuw} nieuw, {tot_agent} offshoring-signalen, "
          f"{len(wijzigingen)} kantoren met een reden om te bellen.")


if __name__ == "__main__":
    main()
