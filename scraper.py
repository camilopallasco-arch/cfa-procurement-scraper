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
MAX_NEW_PER_RUN = int(os.environ.get("MAX_NEW_PER_RUN", "400"))   # a cap so one run never takes hours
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


ADAPTERS = {
    "BJ": benin_portal,
    "CI": cote_divoire_portal,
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
EU_NATIONALITY = r"\b(?:fran[cç]aise?|allemande?|belge|espagnole?|italienne?|portugaise?|n[ée]erlandaise?|danoise?|su[ée]doise?|luxembourgeoise?|autrichienne?|finlandaise?)\b"


def _find(rx, text):
    """Short acronyms (AFD, UE, BIO, DEG...) must match in capitals; names match whatever the case."""
    acronym = re.fullmatch(r"\\b[A-Z]{2,6}\\b", rx)
    m = re.search(rx, text, 0 if acronym else re.I)
    return m.group(0) if m else ""


def flags(n):
    financing = f"{n['financing']} {n['loan_agreement']}"
    out = []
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
          "financing", "loan_agreement", "amount", "currency", "check", "flags", "ocr", "pdf_url", "source_page"]
IMPLAUSIBLE = 500e9   # an amount above 500 billion FCFA (about EUR 760m) for one notice is a reading error: left empty, to check by hand


def main():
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
            n["flags"] = " | ".join(flags(n))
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
            r["flags"] = " | ".join(flags(r))
        with open(out_path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(sorted(rows.values(), key=lambda r: r["published"], reverse=True))
        json.dump(done, open(state_path, "w"), indent=0)
    # one review file across all countries: only the notices flagged as European
    review = []
    for p in sorted(DATA.glob("*_all_notices.csv")):
        review += [r for r in csv.DictReader(open(p, encoding="utf-8")) if r["flags"]]
    with open(DATA / "relevant_for_review.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(sorted(review, key=lambda r: r["published"], reverse=True))
    print(f"done: {new_count} new notices read; {len(review)} flagged for review in data/relevant_for_review.csv")


if __name__ == "__main__":
    main()
