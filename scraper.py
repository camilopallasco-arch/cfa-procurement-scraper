"""
CFA procurement scraper: collects public-procurement award notices, reads them (with OCR for scanned PDFs),
extracts the source of financing, the loan agreement, the winner and the amount, and flags the notices that
involve a European financier or a European firm.

One "adapter" per website lists the notices; everything after that (download, reading, extraction, filtering,
output) is shared, so adding a country means adding one adapter function.

Outputs (in data/):
  <CC>_all_notices.csv      every notice read, with the extracted fields
  relevant_for_review.csv   only the notices flagged as European (financier or firm), for you to check
  processed.json            notices already read, so each run only reads new ones
"""
import csv, json, os, re, subprocess, sys, tempfile, time, unicodedata, urllib.parse, urllib.request, datetime, pathlib

ROOT = pathlib.Path(__file__).resolve().parent
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
UA = {"User-Agent": "Mozilla/5.0 (academic research; contact: see repository README)", "Accept": "application/json, */*"}
MAX_NEW_PER_RUN = int(os.environ.get("MAX_NEW_PER_RUN", "400"))
# Your tracker's published data: it lists the World Bank trust-fund projects financed by European donors
TRACKER_DATA = "https://camilopallasco-arch.github.io/EU-WAEMU-PFI-TRACKER/tracker.json"
EU_WBTF_PROJECTS = set()   # filled at the start of each run   # a cap so one run never takes hours
PAUSE = 1.0                                                          # seconds between downloads: be polite to the sites


def get(url, timeout=90):
    url = urllib.parse.quote(url, safe=":/?&=%#+,;")
    for attempt in range(3):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout).read()
        except Exception as e:
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))


# ---------------------------------------------------------------- adapters: one per website
def benin_portal():
    """Benin: the national procurement portal's open data address (current year's provisional award reports)."""
    base = "https://api.marches-publics.bj/v2/api/portail/avisattributions"
    out, page = [], 0
    while True:
        d = json.loads(get(f"{base}?page={page}&size=200&search=&type=provisoire"))
        for r in d.get("content", []):
            auth = r.get("autorite") or {}
            out.append({
                "id": f"BJ-{r.get('id')}", "country": "BJ",
                "published": r.get("attriDatepub") or "", "awarded": r.get("attriDate") or "",
                "reference": r.get("attriRef") or "",
                "authority": (auth.get("denomination") or "").strip() if isinstance(auth, dict) else "",
                "subject": (r.get("attriObjet") or "").strip(),
                "winner": (r.get("attriRaisonsocial") or "").strip(),
                "pdf_url": r.get("attrifichier") or "",
                "source_page": "https://marches-publics.bj/pv-attribution-provisoire",
            })
        page += 1
        if page >= d.get("totalPages", 0):
            break
    return out


def _cells(row_html):
    import html as _h
    return [_h.unescape(re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", c))).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row_html, re.S)]


def _slug(t):
    return re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower()).strip("-")[:40]


def cote_divoire_portal():
    """Côte d'Ivoire: the DGMP portal's two tables, read directly (no PDFs).
    'Résultats des appels d'offres' gives the winner of every lot; 'Marchés approuvés' adds the amount.
    Neither shows the source of financing, so only European winners can be flagged for this country."""
    out = []
    base = "https://www.marchespublics.ci"
    page = get(f"{base}/avis_attribution", timeout=180).decode("utf-8", "replace")
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        c = _cells(tr)
        if len(c) < 6 or not re.match(r"\d{4}-\d{2}-\d{2}", c[5]):
            continue
        num, auth, subject, winner, lot, date = c[:6]
        out.append({"id": f"CI-AO-{num}-{lot}-{_slug(winner)}", "country": "CI", "published": date, "awarded": date,
                    "reference": f"{num} (lot {lot})", "authority": auth, "subject": subject, "winner": winner,
                    "pdf_url": "", "source_page": f"{base}/avis_attribution"})
    page = get(f"{base}/marche_approuve", timeout=180).decode("utf-8", "replace")
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        c = _cells(tr)
        if len(c) < 7 or not re.match(r"\d{4}-\d{2}-\d{2}", c[3]):
            continue
        num, winner, auth, date, mode, amount, subject = c[:7]
        digits = re.sub(r"\D", "", amount)
        out.append({"id": f"CI-M-{num}", "country": "CI", "published": date, "awarded": date,
                    "reference": f"{num} ({mode})", "authority": auth, "subject": subject, "winner": winner,
                    "amount": digits, "currency": "XOF" if digits else "",
                    "pdf_url": "", "source_page": f"{base}/marche_approuve"})
    return out


WB_COUNTRIES = {"BJ": "Benin", "BF": "Burkina Faso", "CI": "Cote d'Ivoire", "GW": "Guinea-Bissau", "ML": "Mali", "NE": "Niger",
                "SN": "Senegal", "TG": "Togo", "CM": "Cameroon", "CF": "Central African Republic", "TD": "Chad",
                "CG": "Congo, Republic of", "GA": "Gabon", "GQ": "Equatorial Guinea"}


def world_bank_awards():
    """World Bank contract awards in the 14 countries (World Bank loans, credits and trust funds).
    Each award names the winner(s) and their country, so European firms are identified by nationality, not by name."""
    import html as _h
    out = []
    api = "https://search.worldbank.org/api/v2/procnotices"
    for cc, name in WB_COUNTRIES.items():
        offset, expected = 0, None
        while True:
            q = urllib.parse.urlencode({"format": "json", "rows": 500, "os": offset, "project_ctry_name_exact": name,
                                        "notice_type_exact": "Contract Award", "srt": "noticedate", "order": "desc"})
            for attempt in range(4):                          # the service sometimes answers a page with nothing: wait and retry
                d = json.loads(get(f"{api}?{q}"))
                docs = d.get("procnotices") or []
                if expected is None:
                    expected = int(d.get("total") or 0)
                if docs or offset >= expected:
                    break
                time.sleep(3 * (attempt + 1))
            if not docs:
                if offset < expected:
                    print(f"!! World Bank {name}: stopped at {offset} of {expected} awards (service returned nothing); the rest is read next run")
                break
            for r in docs:
                t = _h.unescape(re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", r.get("notice_text") or "")))
                m_aw = re.search(r"Awarded (?:Bidder|Firm|Consultant)\(s\)\s*:", t)
                awarded = re.split(r"(?:Evaluated|Rejected|Other|Non.?Responsive) (?:Bidder|Firm|Consultant)", t[m_aw.end():])[0] if m_aw else ""
                firms = []
                for raw in re.findall(r"([^()]{2,160}?)\s*\(\d{3,}\)", awarded):     # each winner is written "NAME (registration number)"
                    firm = re.split(r"Signed Contract price|Bid Price at Opening|Evaluated Bid Price|Country:\s*[A-Za-z' ,.-]+?(?=\s[A-Z]{3}\s|\s|$)|"
                                    r"\b[A-Z]{3}\s*[\d,.]{3,}|T[ée]l\s*:|Tel\s*:|E-?mail|Courriel|Adresse|Address", raw)[-1]
                    firm = re.sub(r"^[\s;:,.\-+0-9]+", "", firm).strip(" ;:,.-")
                    firm = re.split(r"Beneficial Ownership", firm)[0].strip(" ;:,.-")
                    if len(firm) >= 2 and not re.search(r"Date:|\bName\b|Nationa", firm):   # drop table headings read as names
                        firms.append(firm)
                nats = re.findall(r"Country:\s*([A-Za-z ,.'\-]+?)\s+(?:Bid Price|Signed|Evaluated|Duration|Read Out|Final|Technical|Score|$)", awarded)
                nats = [re.split(r"\s(?:Evaluation|Evaluat|Read Out|Final|Technical|Scores?)\b", n)[0] for n in nats]
                price = re.search(r"Signed Contract price\s+([A-Z]{3})\s*([\d,.]+)", awarded)
                loan = re.search(r"Loan/Credit/TF Info:\s*(.+?)\s+Bid/Contract Reference", t)
                ref = re.search(r"Bid/Contract Reference No:\s*(\S+)", t)
                try:
                    date = datetime.datetime.strptime(r.get("noticedate", ""), "%d-%b-%Y").date().isoformat()
                except ValueError:
                    date = r.get("noticedate", "")
                out.append({"id": f"WB-{r.get('id')}", "country": cc, "published": date, "awarded": date,
                            "reference": ref.group(1) if ref else (r.get("bid_reference_no") or ""),
                            "authority": f"World Bank project {r.get('project_id', '')}: {r.get('project_name', '')}"[:200],
                            "subject": (r.get("bid_description") or "")[:300],
                            "winner": "; ".join(dict.fromkeys(f for f in firms if f))[:300],
                            "winner_nationality": "; ".join(dict.fromkeys(n.strip() for n in nats))[:200],
                            "financing": "World Bank: " + (loan.group(1) if loan else ""),
                            "amount": re.sub(r"[^\d]", "", price.group(2).split(".")[0]) if price else "",
                            "currency": price.group(1) if price else "",
                            "pdf_url": "", "source_page": f"https://projects.worldbank.org/en/projects-operations/procurement-detail/{r.get('id')}"})
            if not docs and offset < int(d.get("total", 0)):        # the service sometimes returns an empty page early: retry once
                time.sleep(5)
                d = json.loads(get(f"{api}?{q}"))
                docs = d.get("procnotices") or []
                if docs:
                    continue
            offset += len(docs)
            if not docs or offset >= int(d.get("total", 0)):
                break
    return out


FZ_NAMES = [("BJ", r"benin"), ("BF", r"burkina"), ("CI", r"cote d.?ivoire"), ("GW", r"guinee[- ]bissau"), ("ML", r"\bmali\b"),
            ("NE", r"\bniger\b"), ("SN", r"senegal"), ("TG", r"\btogo\b"), ("CM", r"cameroun"), ("CF", r"centrafric"), ("TD", r"tchad"),
            ("GQ", r"guinee equatoriale"), ("GA", r"gabon"), ("CG", r"\bcongo\b")]


def fz_codes(text):
    """Franc Zone country codes named in a French country text (DR Congo and Guinea-Conakry excluded)."""
    t = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    t = re.sub(r"(republique )?democratique du congo|congo[- ]kinshasa|\brdc\b", " ", t)
    return [cc for cc, rx in FZ_NAMES if re.search(rx, t)]


AFD_API = "https://opendata.afd.fr/api/explore/v2.1/catalog/datasets/"


def afd_eu_cofinanced():
    """AFD open data: every contract awarded under AFD projects co-financed by the EU, in the Franc Zone, whatever the
    winner's nationality (European public money by definition)."""
    ds = "liste-des-marches-finances-par-lafd-avec-la-participation-financiere-de-lunion-e"
    out = []
    for r in json.loads(get(f"{AFD_API}{ds}/exports/json?limit=-1", 180)):
        ccs = fz_codes(r.get("pays_beneficiaire"))
        if not ccs:
            continue
        try:
            k = float(r.get("montant_en_keur") or 0)
        except ValueError:
            k = 0
        what = unicodedata.normalize("NFKD", f"{r.get('nature_et_finalite_du_marche') or ''} {r.get('titre_du_contrat_marche_titre_du_projet') or ''}").encode("ascii", "ignore").decode().lower()
        service = re.search(r"etude|assistance|appui|support|preparation|formation|conseil|expertise|audit|evaluation|supervision|controle|maitrise d.oeuvre|diagnostic", what)
        eur = k if (k > 100000 or (k > 10000 and service)) else k * 1000       # the 'thousand euro' column holds some amounts in euros
        winner = re.sub(r"\s+", " ", (r.get("nom_de_l_attributaire") or "").strip())
        date = str(r.get("date_signature_du_contrat") or "")[:10]
        out.append({"id": f"AFDEU-{r.get('id_projet')}-{_slug(winner)}-{date}-{r.get('montant_en_keur') or ''}", "country": ccs[0], "published": date, "awarded": date,
                    "reference": f"AFD project {r.get('id_projet') or ''}", "authority": (r.get("titre_du_contrat_marche_titre_du_projet") or "")[:200],
                    "subject": (r.get("nature_et_finalite_du_marche") or "")[:300], "winner": winner[:300],
                    "winner_nationality": (r.get("nationalite_de_l_attributaire") or "").strip()[:60],
                    "financing": "AFD (with EU financial participation)", "amount": str(round(eur)) if eur else "", "currency": "EUR" if eur else "",
                    "pdf_url": "", "source_page": f"https://opendata.afd.fr/explore/dataset/{ds}/"})
    return out


def afd_group_contracts():
    """AFD open data: the AFD group's own purchase and grant contracts over EUR 15,000 that concern Franc Zone countries,
    with the financier of each one (EU, AFD, French ministries...). Multi-country contracts keep all their Franc Zone codes."""
    import ast as _ast
    ds = "donnees-des-contrats-dachats-et-de-subventions-dun-montant-superieur-a-15-000-ef"
    out = []
    for r in json.loads(get(f"{AFD_API}{ds}/exports/json?limit=-1", 240)):
        raw = r.get("lieu_d_execution_pays_beneficiaire_s_du_projet") or ""
        try:
            places = _ast.literal_eval(raw) if raw.startswith("[") else [raw]
        except Exception:
            places = [raw]
        ccs = sorted({cc for p in places for cc in fz_codes(p)})
        if not ccs:
            continue
        amount = re.sub(r"\.0$", "", str(r.get("montant_initial_maximal_eurht") or ""))
        date = str(r.get("date_d_entree_en_vigueur_du_contrat") or "")[:10]
        multi = len(places) > 1
        out.append({"id": f"AFDG-{r.get('ndeg_du_contrat')}", "country": "|".join(ccs), "published": date, "awarded": date,
                    "reference": f"{r.get('ndeg_du_contrat') or ''} ({r.get('type_d_acte') or ''}, {r.get('nature_du_besoin') or ''})",
                    "authority": f"AFD group: {(r.get('intitule_du_projet') or '')[:150]}" + (f" (contract covering {len(places)} countries)" if multi else ""),
                    "subject": (r.get("objet_du_contrat") or "")[:300], "winner": (r.get("attributaires") or "").strip()[:300],
                    "financing": r.get("bailleur") or "", "amount": amount if amount.replace(".", "").isdigit() else "",
                    "currency": "EUR" if amount else "", "pdf_url": "", "source_page": f"https://opendata.afd.fr/explore/dataset/{ds}/"})
    return out


FZ_EN = {"Benin": "BJ", "Burkina Faso": "BF", "Cote d'Ivoire": "CI", "Ivory Coast": "CI", "Guinea-Bissau": "GW", "Mali": "ML", "Niger": "NE",
         "Senegal": "SN", "Togo": "TG", "Cameroon": "CM", "Central African Republic": "CF", "Chad": "TD", "Congo": "CG",
         "Republic of the Congo": "CG", "Equatorial Guinea": "GQ", "Gabon": "GA"}
def fts_countries(text):
    """Franc Zone countries in an FTS 'Benefiting country' text ("Niger 100%", "Burkina Faso (12%), Benin (7%), ...") and their total share."""
    fold = lambda t: unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower().strip(" ,.")
    names = {fold(n): c for n, c in FZ_EN.items()}
    ccs, share = [], 0.0
    for name, pct in re.findall(r"([^,()%\d]+?)\s*\(?\s*(\d+(?:\.\d+)?)\s*%\)?", text) or [(text, "100")]:
        cc = names.get(fold(name))
        if cc and float(pct) > 0:
            ccs.append(cc); share += float(pct)
    return sorted(set(ccs)), share


FTS_FIRST_YEAR = 2014     # the FTS covers the EU budget; the European Development Fund (most EU aid before 2021) is outside it


def eu_fts():
    """EU Financial Transparency System: every recipient of EU-budget money for actions in Franc Zone countries
    (governments, member-state agencies such as AFD, GIZ, Expertise France, Enabel, UN agencies, NGOs, companies).
    Only the Franc Zone rows of each yearly file are kept in data/fts/; the two most recent years are refreshed each run."""
    import openpyxl
    folder = DATA / "fts"
    folder.mkdir(exist_ok=True)
    this_year = datetime.date.today().year
    out = []
    for y in range(FTS_FIRST_YEAR, this_year):
        keep = folder / f"fts_{y}_fz.json"
        if not keep.exists() or y >= this_year - 2:
            try:
                raw = get(f"https://ec.europa.eu/budget/financial-transparency-system/download/{y}_FTS_dataset_en.xlsx", 300)
            except Exception as e:
                print(f"   FTS {y}: not available ({e})")
                continue
            tmp = DATA / "fts" / "tmp.xlsx"
            tmp.write_bytes(raw)
            ws = openpyxl.load_workbook(tmp, read_only=True).worksheets[0]
            it = ws.iter_rows(values_only=True)
            hdr = None
            for r in it:
                if r and sum(1 for x in r if x) > 5:
                    hdr = [str(x).strip() if x else "" for x in r]
                    break
            col = lambda *w: next(i for i, h in enumerate(hdr) if all(x.lower() in h.lower() for x in w))
            idx = {k: col(*v) for k, v in {"ben": ("Benefiting country",), "name": ("Name of beneficiary",), "bctry": ("Beneficiary country",),
                   "bamt": ("Beneficiary", "contracted amount"), "camt": ("Commitment", "total amount"), "subj": ("Subject of grant",),
                   "dept": ("Responsible department",), "prog": ("Programme name",), "ctype": ("Type of contract",), "lc": ("Legal Commitment",),
                   "ref": ("Reference (Budget)",), "btype": ("Beneficiary type",)}.items()}
            rows = [{k: (str(r[i]) if r[i] is not None else "") for k, i in idx.items()} for r in it
                    if r[idx["ben"]] and fts_countries(str(r[idx["ben"]]))[0]]
            tmp.unlink()
            json.dump(rows, open(keep, "w", encoding="utf-8"), ensure_ascii=False)
            print(f"   FTS {y}: {len(rows)} rows for Franc Zone countries")
        for k, r in enumerate(json.load(open(keep, encoding="utf-8"))):
            # "Niger 100%" or "Mali 40%, Niger 30%, Burkina Faso 30%": keep the Franc Zone share of the amount
            ccs, share = fts_countries(r["ben"])
            if not ccs:
                continue
            num = lambda x: float(x) if re.fullmatch(r"-?\d+(?:\.\d+)?", x or "") else 0.0
            amount = (num(r["bamt"]) or num(r["camt"])) * min(share, 100) / 100
            out.append({"id": f"FTS-{y}-{r['ref'] or r['lc']}-{_slug(r['name'])}-{k}", "country": "|".join(sorted(set(ccs))),
                        "published": f"{y}", "awarded": f"{y}", "reference": f"{r['lc']} ({r['ctype']})",
                        "authority": f"{r['dept'][:60]}: {r['prog'][:80]}", "subject": r["subj"][:300], "winner": r["name"][:200],
                        "winner_nationality": r["bctry"], "financing": "European Union (EU budget, Financial Transparency System)",
                        "amount": str(round(amount)) if amount > 0 else "", "currency": "EUR" if amount > 0 else "",
                        "pdf_url": "", "source_page": "https://ec.europa.eu/budget/financial-transparency-system/index.html"})
    return out


ADAPTERS = {
    "FTS": eu_fts,                # EU budget money for actions in the Franc Zone (all recipients), 2014 onward
    "AFDEU": afd_eu_cofinanced,   # contracts under AFD projects co-financed by the EU (all winners)
    "AFDG": afd_group_contracts,  # the AFD group's own purchases and grants, with their financier
    "BJ": benin_portal,
    "CI": cote_divoire_portal,
    "WB": world_bank_awards,  # all 14 countries; each row keeps its own country code
    # "SN": senegal_portal,   # Senegal: its procurement portal (marchespublics.sn) was down when this was written (Nov 2026);
    #                         # an adapter will be added once it is back online.
}


# ---------------------------------------------------------------- reading the documents
def pdf_text(pdf_bytes, max_pages=8):
    """Text of a PDF: its own text layer if it has one, otherwise OCR (French) of the first pages."""
    with tempfile.TemporaryDirectory() as tmp:
        p = pathlib.Path(tmp) / "doc.pdf"
        p.write_bytes(pdf_bytes)
        txt = subprocess.run(["pdftotext", "-layout", "-l", str(max_pages), str(p), "-"], capture_output=True, text=True).stdout
        if len(re.sub(r"\s", "", txt)) > 300:
            return txt, False
        subprocess.run(["pdftoppm", "-r", "200", "-l", str(max_pages), "-png", str(p), str(pathlib.Path(tmp) / "pg")], capture_output=True)
        pages = sorted(pathlib.Path(tmp).glob("pg-*.png"))
        ocr = []
        for img in pages:
            ocr.append(subprocess.run(["tesseract", str(img), "-", "-l", "fra"], capture_output=True, text=True).stdout)
        return "\n".join(ocr), True


def line_after(label_rx, text):
    m = re.search(label_rx + r"\s*[:：]?\s*(.+)", text, re.I)
    return re.sub(r"\s+", " ", m.group(1)).strip(" .:-")[:200] if m else ""


def amount_xof(text):
    """The awarded amount in CFA francs: the TOTAL line if there is one, otherwise the largest amount written next to
    'FCFA' / 'Francs CFA', otherwise the largest large number just after 'Montant' or 'Prix' (tables often put FCFA in the heading)."""
    num = r"(\d{1,3}(?:[ .\u00a0]\d{3})+|\d{6,})"
    cur = r"(?:F\s*CFA|FCFA|F\.\s*CFA|XOF|Francs?\s+CFA)"
    nums = [(m.start(), int(re.sub(r"\D", "", m.group(1)))) for m in re.finditer(num + r"\s*" + cur, text, re.I)]
    if nums:
        total = [n for pos, n in nums if re.search(r"TOTAL", text[max(0, pos - 120):pos], re.I)]
        return str(total[-1] if total else max(n for _, n in nums))
    near = [int(re.sub(r"\D", "", m.group(1))) for k in re.finditer(r"Montant|Prix", text, re.I)
            for m in re.finditer(num, text[k.end():k.end() + 200])]
    near = [n for n in near if n >= 100000]          # ignore small numbers (lots, days, percentages)
    return str(max(near)) if near else ""


# ---------------------------------------------------------------- what counts as European
EU_FINANCIERS = [
    r"\bAFD\b", r"Agence Fran[cç]aise de D[ée]veloppement", r"\bBEI\b", r"Banque Europ[ée]enne d.Investissement", r"\bEIB\b",
    r"Union Europ[ée]enne", r"\bUE\b", r"\bFED\b", r"Fonds Europ[ée]en de D[ée]veloppement", r"Commission Europ[ée]enne", r"\bKfW\b", r"\bGIZ\b",
    r"\bEnabel\b", r"\bLuxDev\b", r"\bProparco\b", r"\bDEG\b", r"\bFMO\b", r"\bBIO\b", r"\bAECID\b", r"\bAICS\b",
    r"Coop[ée]ration (?:allemande|belge|fran[cç]aise|n[ée]erlandaise|danoise|su[ée]doise|luxembourgeoise|italienne|espagnole)",
    r"Royaume des Pays-Bas", r"Ambassade (?:de France|d.Allemagne|des Pays-Bas|de Belgique|du Danemark)", r"Expertise France",
    r"European Union", r"\bMEAE\b", r"\bMINEFI\b", r"Minist[èe]re Fran[cç]ais", r"Minist[èe]re de l.Europe et des Affaires [ée]trang[èe]res",
    # an EU member state named in the financing or loan line (for example "Don du Pays-Bas"): a bilateral European donor
    r"Pays.Bas", r"\bFrance\b", r"Allemagne", r"Belgique", r"Danemark", r"Su[èe]de", r"Luxembourg", r"Espagne", r"Italie",
    r"Autriche", r"Finlande", r"Irlande", r"Portugal", r"Tch[èe]quie", r"Pologne", r"Hongrie",
]
EU_FIRMS = [
    r"Eiffage", r"Sogea", r"Satom", r"\bColas\b", r"Razel", r"Bouygues", r"Vinci", r"Vergnet", r"\bSuez\b", r"Veolia", r"Degr[ée]mont",
    r"Mota.Engil", r"Webuild", r"Salini", r"Besix", r"Jan De Nul", r"Boskalis", r"Van Oord", r"Siemens", r"Schneider", r"\bEngie\b",
    r"\bEgis\b", r"Artelia", r"\bSetec\b", r"\bBRL\b", r"Strabag", r"\bSpie\b", r"Bollor[ée]", r"Sagemcom", r"Elecnor", r"Sener",
    r"Cegelec", r"Clemessy", r"Socofran", r"\bDEME\b", r"Tractebel", r"Haskoning", r"Arcadis",
]
EU_NATIONALITY = (r"\b(?:fran[cç]aise?|allemande?|belge|espagnole?|italienne?|portugaise?|n[ée]erlandaise?|danoise?|su[ée]doise?|luxembourgeoise?|autrichienne?|finlandaise?"
                  r"|France|Germany|Belgium|Spain|Italy|Portugal|Netherlands|Denmark|Sweden|Luxembourg|Austria|Finland|Ireland|Greece|Poland"
                  r"|Czech Republic|Czechia|Slovakia|Hungary|Romania|Bulgaria|Croatia|Slovenia|Estonia|Latvia|Lithuania|Cyprus|Malta)\b")


def _find(rx, text):
    """Short acronyms (AFD, UE, BIO, DEG...) must match in capitals; names match whatever the case."""
    acronym = re.fullmatch(r"\\b[A-Z]{2,6}\\b", rx)
    m = re.search(rx, text, 0 if acronym else re.I)
    return m.group(0) if m else ""


def load_eu_trust_funds():
    """Project numbers (P123456) of the World Bank trust funds your tracker COUNTS as European money: financed only by
    European donors. Mixed-donor funds (for example the Global Partnership for Education, also financed by non-European
    donors) are listed in the tracker but not counted, so they are left out here too."""
    try:
        t = json.loads(get(TRACKER_DATA, 120))
        counted = {a["investment_id"] for a in t.get("allocations", [])
                   if a.get("investment_id", "").startswith("wbtf:") and (a.get("amount_attributed_eur") or 0) > 0
                   and a.get("attribution_method") != "mixed_donor"}
        ids = {m.group(0) for x in t.get("investments", []) if x.get("investment_id") in counted
               and "not counted" not in (x.get("note") or "")
               for m in [re.search(r"P\d{6}", x.get("investment_id", ""))] if m}
        print(f"{len(ids)} World Bank trust-fund projects counted as European money in the tracker (mixed-donor funds left out)")
        return ids
    except Exception as e:
        print(f"!! could not read the tracker's trust-fund list ({e}); World Bank awards will not be matched this run")
        return set()


def paid_by(n, fl):
    """Who pays, in plain words, so European public money is never confused with a national budget or a World Bank credit."""
    eu = [f.split(": ", 1)[1] for f in fl if f.startswith("European financier")]
    fin = f"{n.get('financing', '')} {n.get('loan_agreement', '')}".strip()
    NOT_EU = ": not European public money"
    if n.get("id", "").startswith("WB-"):
        if eu:
            return ("Shared: EU-financed World Bank trust fund (European public money) + World Bank credit (not European public money)"
                    if re.search(r"\b(?:IDA|IBRD)\b", fin) else "European public money: EU-financed World Bank trust fund")
        return ("World Bank credit" if re.search(r"\b(?:IDA|IBRD)\b", fin) else "World Bank (credit or non-European trust fund)") + NOT_EU
    if eu:
        return "European public money: " + ", ".join(dict.fromkeys(eu))
    if not fin or re.fullmatch(r"(?i)n[ée]ant|ns/?a|-", fin):
        return "Financier not stated" + (" (this portal publishes no financier)" if n.get("country") == "CI" else "") + ": not counted as European public money"
    if re.search(r"(?i)budget|bn\b|\bba\b|autonome|tr[ée]sor|ressources propres|fonds propres|fadec|[ée]tat\b|national", fin):
        other = re.search(r"(?i)\b(?:BAD|BOAD|BID|IDA|banque|don|pr[êe]t|mixte|GAVI|UNICEF|UNFPA|OMS|PNUD|FAO|PAM|OOAS|Fonds mondial|BIRD)\b", fin)
        return "National budget" + (" + other non-European financier" if other else "") + NOT_EU
    return f"Other financier ({fin[:60]})" + NOT_EU


def flags(n):
    financing = f"{n['financing']} {n['loan_agreement']}"
    out = []
    # a World Bank award paid from a trust fund that the tracker counts as European money
    proj = re.search(r"P\d{6}", n.get("authority", "")) if n.get("id", "").startswith("WB-") else None
    if proj and proj.group(0) in EU_WBTF_PROJECTS and re.search(r"\bTF", n.get("financing", "")):
        mixed = re.search(r"\b(?:IDA|IBRD)\b", n["financing"])
        out.append(f"European financier: EU-financed World Bank trust fund ({proj.group(0)}){', shared with a World Bank credit' if mixed else ''}")
    for rx in EU_FINANCIERS:
        hit = _find(rx, financing)
        if hit:
            out.append("European financier: " + hit)
    for rx in EU_FIRMS:
        hit = _find(rx, n["winner"])
        if hit:
            out.append("European firm: " + hit)
    if re.search(EU_NATIONALITY, n.get("winner_nationality", ""), re.I):
        out.append("European nationality: " + n["winner_nationality"])
    return sorted(set(out))


# ---------------------------------------------------------------- the run
FIELDS = ["id", "country", "published", "awarded", "reference", "authority", "subject", "winner", "winner_nationality",
          "paid_by", "financing", "loan_agreement", "amount", "currency", "check", "flags", "ocr", "pdf_url", "source_page"]
IMPLAUSIBLE = 500e9   # an amount above 500 billion FCFA (about EUR 760m) for one notice is a reading error: left empty, to check by hand


def main():
    EU_WBTF_PROJECTS.update(load_eu_trust_funds())
    state_path = DATA / "processed.json"
    done = json.load(open(state_path)) if state_path.exists() else {}
    new_count = 0
    for cc, adapter in ADAPTERS.items():
        out_path = DATA / f"{cc}_all_notices.csv"
        rows = {r["id"]: r for r in csv.DictReader(open(out_path, encoding="utf-8"))} if out_path.exists() else {}
        try:
            notices = adapter()
        except Exception as e:
            print(f"!! {cc}: could not list notices ({e}); keeping what was saved before")
            continue
        print(f"{cc}: {len(notices)} notices listed, {sum(1 for n in notices if n['id'] in done)} already read")
        for n in notices:
            if n["id"] in done or (n["pdf_url"] and new_count >= MAX_NEW_PER_RUN):
                continue
            for k in ("winner_nationality", "financing", "loan_agreement", "amount", "currency", "ocr", "check"):
                n.setdefault(k, "")
            if n["pdf_url"]:
                try:
                    text, used_ocr = pdf_text(get(n["pdf_url"]))
                    n["financing"] = line_after(r"Sources?\s+de\s+financements?", text) or line_after(r"Financement", text)
                    n["loan_agreement"] = line_after(r"Accord\s+de\s+pr[êe]t", text)
                    n["winner_nationality"] = line_after(r"Nationalit[ée]", text)
                    n["amount"] = amount_xof(text)
                    if n["amount"] and int(n["amount"]) > IMPLAUSIBLE:
                        n["amount"], n["check"] = "", "amount unreadable: check the PDF"
                    elif not n["financing"]:
                        n["check"] = "source of financing not read: check the PDF"
                    n["currency"] = "XOF" if n["amount"] else ""
                    n["ocr"] = "yes" if used_ocr else "no"
                except Exception as e:
                    n["ocr"] = f"error: {e}"[:80]
                time.sleep(PAUSE)
            fl = flags(n)
            n["flags"] = " | ".join(fl)
            n["paid_by"] = paid_by(n, fl)
            rows[n["id"]] = {k: n.get(k, "") for k in FIELDS}
            done[n["id"]] = datetime.date.today().isoformat()
            if n["pdf_url"]:
                new_count += 1
                print(f"   read {n['id']}: {n['subject'][:60]} | financing: {n['financing'][:40]} | {n['flags'] or '-'}", flush=True)
            elif n["flags"]:
                print(f"   flagged {n['id']}: {n['subject'][:60]} | {n['flags']}", flush=True)
        for r in rows.values():                      # re-check notices read earlier with the current rules
            for k in FIELDS:
                r.setdefault(k, "")
            fl = flags(r)
            r["flags"] = " | ".join(fl)
            r["paid_by"] = paid_by(r, fl)
        with open(out_path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(sorted(rows.values(), key=lambda r: r["published"], reverse=True))
        json.dump(done, open(state_path, "w"), indent=0)
    # two files across all countries:
    #   relevant_for_review.csv     contracts paid with European public money (a European financier, or an EU-financed trust fund)
    #   context_european_firms.csv  contracts won by European firms but paid by others (national budgets, World Bank credits)
    money, context = [], []
    for p in sorted(DATA.glob("*_all_notices.csv")):
        for r in csv.DictReader(open(p, encoding="utf-8")):
            if "European financier" in r["flags"]:
                money.append(r)
            elif r["flags"]:
                context.append(r)
    for name, rows_out in (("relevant_for_review.csv", money), ("context_european_firms.csv", context)):
        with open(DATA / name, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(sorted(rows_out, key=lambda r: r["published"], reverse=True))
    print(f"done: {new_count} new notices read; {len(money)} paid with European public money (relevant_for_review.csv); "
          f"{len(context)} won by European firms but paid by others (context_european_firms.csv)")


if __name__ == "__main__":
    main()
