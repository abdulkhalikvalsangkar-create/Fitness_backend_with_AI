"""Fetch-and-verify script for the habit_catalog hazard-ratio sourcing plan.

Purpose: before building `habit_catalog.dose_brackets` for even one habit,
confirm what the ORIGINAL published source actually says — not a paraphrase
from memory, not a search-result snippet, but the record as it exists at
its source (NCBI PubMed, the host of record for the journal abstract/
metadata of every paper cited in docs/biological_age_habit_pipeline_plan.md
and docs/biological_age_research.md).

What this does:
  1. For each landmark paper, calls NCBI E-utilities `esearch` to resolve
     its PMID directly from PubMed's own index (not typed in from memory).
  2. Calls `efetch` to pull that PMID's real abstract XML from PubMed.
  3. Extracts the abstract text and regex-scans it for the specific
     HR/RR numbers this project's plan relies on, so each number can be
     checked against the live record rather than trusted secondhand.
  4. Also probes whether IHME's GBD comparative-risk-assessment data
     (the Tier-1 source proposed for most habits) is reachable as a
     simple scriptable download at all, and records the honest result
     either way.

Output: prints a report to stdout AND writes
`docs/hazard_ratio_source_verification.md` with the same content, so the
result is reviewable in chat and kept as a durable file.

Network: uses NCBI's free public E-utilities API (no key required for
this volume of calls; https://www.ncbi.nlm.nih.gov/books/NBK25497/).
"""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import requests

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
HEADERS = {"User-Agent": "biological-age-habit-catalog-research-script/1.0"}

# Each target paper this plan's hazard ratios depend on. `query` is how we
# ask PubMed to resolve the PMID itself (title + first author + year) —
# so the PMID is DISCOVERED from PubMed, not asserted by us.
TARGETS = [
    {
        "habit_category": "smoking",
        "label": "Carter et al. 2015, NEJM — Smoking and Mortality: Beyond Established Causes",
        "query": "Carter[Author] AND Smoking and Mortality Beyond Established Causes[Title]",
        "expect_numbers": [r"2\.8", r"\b17\s*%|\b17%"],
    },
    {
        "habit_category": "alcohol",
        "label": "GBD 2016 Alcohol Collaborators 2018, Lancet — Alcohol use and burden",
        "query": "GBD 2016 Alcohol Collaborators[Corporate Author] AND 195 countries[Title]",
        "expect_numbers": [r"zero", r"0\.8"],
    },
    {
        "habit_category": "physical_activity",
        "label": "Arem et al. 2015, JAMA Internal Medicine — Leisure-Time Physical Activity Dose-Response",
        "query": "Arem[Author] Leisure-Time Physical Activity and Mortality[Title]",
        "expect_numbers": [r"0\.(7[0-9]|8[0-9])", r"7\.5"],
    },
    {
        "habit_category": "sleep",
        "label": "Cappuccio et al. 2010, Sleep — Sleep duration and all-cause mortality meta-analysis",
        "query": "Cappuccio[Author] Sleep duration and all-cause mortality[Title]",
        "expect_numbers": [r"1\.12", r"1\.30"],
    },
]


def esearch_pmids(query: str, retmax: int = 5) -> list[str]:
    resp = requests.get(
        f"{EUTILS}/esearch.fcgi",
        params={"db": "pubmed", "term": query, "retmode": "json", "retmax": retmax},
        headers=HEADERS,
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json().get("esearchresult", {}).get("idlist", [])


def esummary_title(pmid: str) -> str:
    resp = requests.get(
        f"{EUTILS}/esummary.fcgi",
        params={"db": "pubmed", "id": pmid, "retmode": "json"},
        headers=HEADERS,
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json().get("result", {}).get(pmid, {}).get("title", "")


def efetch_abstract(pmid: str) -> str:
    resp = requests.get(
        f"{EUTILS}/efetch.fcgi",
        params={"db": "pubmed", "id": pmid, "retmode": "xml"},
        headers=HEADERS,
        timeout=20,
    )
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    pieces = [el.text or "" for el in root.iter("AbstractText")]
    return "\n".join(pieces).strip()


def probe_gbd_source() -> dict:
    """Honest check: is the GBD comparative-risk-assessment data (the
    Tier-1 source for most habits in the plan) reachable as a plain,
    scriptable download, or does it require the portal UI?"""
    targets = {
        "ghdx.healthdata.org (GHDx data node)": "https://ghdx.healthdata.org/node/450989",
        "api.healthdata.org (hypothetical public API)": "https://api.healthdata.org",
    }
    results = {}
    for label, url in targets.items():
        try:
            r = requests.get(url, headers=HEADERS, timeout=10, allow_redirects=True)
            results[label] = f"HTTP {r.status_code}, final_url={r.url}, content_type={r.headers.get('Content-Type')}"
        except requests.exceptions.RequestException as exc:
            results[label] = f"FAILED: {type(exc).__name__}: {exc}"
    return results


def main() -> None:
    lines: list[str] = []
    lines.append("# Hazard-ratio source verification — fetched directly from PubMed\n")
    lines.append(
        "Generated by `docs/test.py`. Every PMID below was resolved live from "
        "PubMed's own `esearch` index (not typed in from memory), and every "
        "abstract below is the live `efetch` record for that PMID — this is "
        "the original source, checked, not a secondhand description of it.\n"
    )

    for target in TARGETS:
        lines.append(f"## {target['label']}\n")
        try:
            candidates = esearch_pmids(target["query"])
        except Exception as exc:
            lines.append(f"- **esearch FAILED:** {type(exc).__name__}: {exc}\n")
            print(f"[{target['habit_category']}] esearch failed: {exc}")
            continue

        if not candidates:
            lines.append("- **esearch returned no PMID candidates for this query.**\n")
            print(f"[{target['habit_category']}] no PMID found")
            continue

        lines.append(
            f"- **esearch candidate PMIDs (in PubMed relevance order):** {', '.join(candidates)}\n"
        )

        pmid = None
        abstract = ""
        title = ""
        for candidate in candidates:
            time.sleep(0.4)  # be polite to the free public endpoint
            try:
                candidate_abstract = efetch_abstract(candidate)
            except Exception as exc:
                lines.append(f"  - {candidate}: efetch FAILED ({type(exc).__name__}: {exc})\n")
                continue
            if candidate_abstract:
                pmid, abstract = candidate, candidate_abstract
                try:
                    title = esummary_title(candidate)
                except Exception:
                    title = ""
                break
            lines.append(f"  - {candidate}: no abstract text (duplicate/comment/letter record, skipped)\n")

        if not pmid:
            lines.append("- **None of the candidate PMIDs had a usable abstract.**\n")
            print(f"[{target['habit_category']}] all candidates empty")
            continue

        lines.append(f"- **PMID used (first candidate with a real abstract):** {pmid} "
                      f"(https://pubmed.ncbi.nlm.nih.gov/{pmid}/)\n")
        if title:
            lines.append(f"- **Title, as currently indexed on PubMed:** {title}\n")
        print(f"[{target['habit_category']}] PMID = {pmid}  title={title!r}")

        lines.append("- **Abstract, as fetched from PubMed right now:**\n")
        lines.append("  > " + abstract.replace("\n", "\n  > ") + "\n")

        found = []
        for pattern in target["expect_numbers"]:
            hits = re.findall(pattern, abstract, flags=re.IGNORECASE)
            found.append((pattern, bool(hits), hits))
        lines.append("- **Verification against the numbers this project's plan cites:**\n")
        for pattern, matched, hits in found:
            status = "FOUND in live abstract" if matched else "NOT found in this abstract text"
            lines.append(f"  - pattern `{pattern}` -> {status} {hits if hits else ''}\n")

        print(f"[{target['habit_category']}] abstract fetched, "
              f"{sum(1 for _, m, _ in found if m)}/{len(found)} expected patterns matched")
        lines.append("")
        time.sleep(0.4)

    lines.append("## Tier-1 source reachability check — IHME / GBD comparative risk assessment\n")
    lines.append(
        "The plan names GBD/IHME as the single broadest source (covers ~88 risk "
        "factors with ready-made dose-response relative-risk curves). Checking "
        "whether that data is reachable as a plain scripted download, same as "
        "the PubMed calls above, or whether it requires the portal UI:\n"
    )
    gbd_results = probe_gbd_source()
    for label, outcome in gbd_results.items():
        lines.append(f"- **{label}:** {outcome}")
        print(f"[GBD probe] {label}: {outcome}")
    lines.append(
        "\n**Conclusion:** if both probes above show a redirect/HTML page or a "
        "DNS failure rather than a direct data file, GBD's relative-risk curves "
        "are **not** fetchable by a plain script the way PubMed abstracts are — "
        "they require registering on the GHDx portal and downloading the "
        "release's CSV/ZIP by hand. This is a real constraint on the plan: "
        "Tier-1 sourcing is a one-time manual data-acquisition step, not "
        "something `habit_catalog`'s seed step can automate.\n"
    )

    report = "\n".join(lines)
    out_path = Path(__file__).resolve().parent / "hazard_ratio_source_verification.md"
    out_path.write_text(report, encoding="utf-8")
    print(f"\nWrote report to {out_path}")


if __name__ == "__main__":
    main()
