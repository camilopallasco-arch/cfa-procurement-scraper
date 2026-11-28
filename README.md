# CFA procurement scraper

Reads public-procurement award notices in the CFA franc countries, extracts the source of financing, the loan
agreement, the winner and the amount (with text recognition for scanned PDFs), and flags the notices that
involve a European financier or a European firm.

- `data/BJ_all_notices.csv`: every notice read for Benin, with the extracted fields.
- `data/relevant_for_review.csv`: only the notices flagged as European, to check by hand before adding them
  to the contractor log or the tracker.
- The `check` column marks notices whose amount or source of financing could not be read: open the PDF.
- Amounts are those of the whole notice; when a notice has several lots, the amount may be the total for all lots.

Countries covered: Benin (national procurement portal). Add a country by writing one adapter function in
`scraper.py` (see `benin_portal`) and listing it in `ADAPTERS`.
