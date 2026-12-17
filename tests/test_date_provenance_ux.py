"""
tests/test_date_provenance_ux.py - Date-Inference Provenance & UI Badge Tests (MAC v0.8.0)

Uses purely synthetic Adarshgaon Gram Panchayat test rows (Rule R11).
"""

from __future__ import annotations

import csv
import json
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

from reconciliation_engine import DeterministicReconciliationEngine, ReconciliationConfig


ROOT_DIR = Path(__file__).resolve().parent.parent
RENDERER_JS = ROOT_DIR / "mycelium_desktop" / "renderer" / "app.js"
RENDERER_CSS = ROOT_DIR / "mycelium_desktop" / "renderer" / "style.css"


def test_ledger_row_and_result_json_preserve_date_provenance(tmp_path):
    """
    Parsed rows and serialized matched/exception records in reconciliation_result.json
    must preserve `raw_date_cell` and `date_inference_reason` without altering totals.
    """
    cb_csv = tmp_path / "adarshgaon_provenance_cb.csv"
    cb_csv.write_text(
        "ग्रामपंचायत आदर्शगाव (काल्पनिक चाचणी) - ग्रामनिधी सन 2024-25\n"
        "सुरुवातीची शिल्लक,,,,,,10000.00\n"
        "अनामत जमा नमुना\n"
        "पावती क्रं,दिनांक,रक्कम,नाव/तपशील\n"
        "101,०९.१२.२०२४,1500,अनामत रक्कम देवनागरी\n"
        "102,03..07.2024,2500,दुरुस्ती शुध्द टायपो तारीख\n"
        "103,,3500,सलग नोंद रिकामी तारीख\n"
        "104,2024-08-10,4500,नियमित अचूक तारीख\n"
        ",,12000\n"
        "एकुण जमा,,,,,,12000.00\n"
        "एकुण खर्च,,,,,,0.00\n"
        "अखेरची शिल्लक,,,,,,22000.00\n"
        "एकुण एकंदर,,,,,,22000.00\n",
        encoding="utf-8",
    )

    bs_csv = tmp_path / "adarshgaon_provenance_bank.csv"
    with open(bs_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Date", "Narration", "Cheque / Ref No", "Withdrawal (Dr)", "Deposit (Cr)"])
        # Matches 101 (Devanagari) & 102 (double-dot); leaves 103 (blank inherited) & 104 (exact) as exceptions
        w.writerow(["09/12/2024", "DEPOSIT 101", "101", "0.00", "1500.00"])
        w.writerow(["03/07/2024", "DEPOSIT 102", "102", "0.00", "2500.00"])

    out_dir = tmp_path / "out"
    config = ReconciliationConfig(
        period_from="2024-04-01",
        period_to="2025-03-31",
        date_tolerance_days=3,
        amount_exact=True,
        output_folder=str(out_dir),
    )
    engine = DeterministicReconciliationEngine(config=config)

    parsed = engine.load_ledger(cb_csv, "cashbook")
    assert len(parsed) == 4

    # Check parsed LedgerRow provenance
    assert parsed[0].date == date(2024, 12, 9)
    assert parsed[0].raw_date_cell == "०९.१२.२०२४"
    assert parsed[0].date_inference_reason == "devanagari_normalized"

    assert parsed[1].date == date(2024, 7, 3)
    assert parsed[1].raw_date_cell == "03..07.2024"
    assert parsed[1].date_inference_reason == "separator_normalized"

    assert parsed[2].date == date(2024, 7, 3)
    assert parsed[2].raw_date_cell == ""
    assert parsed[2].date_inference_reason == "blank_inherited"

    assert parsed[3].date == date(2024, 8, 10)
    assert parsed[3].raw_date_cell == "2024-08-10"
    assert parsed[3].date_inference_reason == "exact"

    # Run full deterministic reconciliation and inspect serialized JSON
    engine.reconcile(cb_csv, bs_csv, out_dir)
    result_data = json.loads((out_dir / "reconciliation_result.json").read_text(encoding="utf-8"))

    # Totals preserved with Decimal precision
    assert result_data["summary"]["cashbook_total_credits"] == "12000.00"
    assert len(result_data["matched"]) == 2
    assert len(result_data["exceptions"]) == 2

    valid_reasons = {"exact", "blank_inherited", "separator_normalized", "devanagari_normalized"}
    for m in result_data["matched"]:
        assert "raw_date_cell" in m
        assert m["date_inference_reason"] in valid_reasons
    for exc in result_data["exceptions"]:
        assert "raw_date_cell" in exc
        assert exc["date_inference_reason"] in valid_reasons

    matched_by_ref = {m["reference"]: m for m in result_data["matched"]}
    assert matched_by_ref["101"]["raw_date_cell"] == "०९.१२.२०२४"
    assert matched_by_ref["101"]["date_inference_reason"] == "devanagari_normalized"
    assert matched_by_ref["102"]["raw_date_cell"] == "03..07.2024"
    assert matched_by_ref["102"]["date_inference_reason"] == "separator_normalized"

    exc_by_ref = {e["reference"]: e for e in result_data["exceptions"]}
    assert exc_by_ref["103"]["date"] == "2024-07-03"
    assert exc_by_ref["103"]["raw_date_cell"] == ""
    assert exc_by_ref["103"]["date_inference_reason"] == "blank_inherited"
    assert exc_by_ref["104"]["date"] == "2024-08-10"
    assert exc_by_ref["104"]["raw_date_cell"] == "2024-08-10"
    assert exc_by_ref["104"]["date_inference_reason"] == "exact"


def test_renderer_shows_date_provenance_pill_for_inferred_dates(tmp_path):
    """
    Electron UI renderer renders an inline `.date-provenance-pill` next to any
    inferred or normalized date showing `raw_date_cell` alongside the parsed date.
    """
    js_src = RENDERER_JS.read_text(encoding="utf-8")
    css_src = RENDERER_CSS.read_text(encoding="utf-8")

    assert "formatDateWithProvenance" in js_src
    assert "date-provenance-pill" in js_src
    assert ".date-provenance-pill" in css_src

    node_script = """
    const fs = require('fs');
    const vm = require('vm');
    const code = fs.readFileSync(process.argv[2], 'utf-8');

    const sandbox = {
      console,
      document: { addEventListener: () => {}, getElementById: () => null, querySelectorAll: () => [], querySelector: () => null, documentElement: { style: { setProperty: () => {} }, setAttribute: () => {} }, body: { style: {} } },
      window: {},
      setTimeout: () => {},
      clearTimeout: () => {},
      localStorage: { getItem: () => null, setItem: () => {} },
    };
    sandbox.window = sandbox;
    vm.runInNewContext(code, sandbox);

    const fn = sandbox.formatDateWithProvenance;
    if (typeof fn !== 'function') throw new Error('formatDateWithProvenance missing');

    const blankHtml = fn({ date: '2024-07-03', raw_date_cell: '', date_inference_reason: 'blank_inherited' });
    const typoHtml = fn({ date: '2024-07-03', raw_date_cell: '03..07.2024', date_inference_reason: 'separator_normalized' });
    const devHtml = fn({ date: '2024-12-09', raw_date_cell: '\\u0966\\u096f.\\u0967\\u0968.\\u0968\\u0966\\u0968\\u096a', date_inference_reason: 'devanagari_normalized' });
    const exactHtml = fn({ date: '2024-08-10', raw_date_cell: '2024-08-10', date_inference_reason: 'exact' });

    console.log(JSON.stringify({ blankHtml, typoHtml, devHtml, exactHtml }));
    """
    script_file = tmp_path / "verify_dom.js"
    script_file.write_text(node_script, encoding="utf-8")

    proc = subprocess.run(
        ["node", str(script_file), str(RENDERER_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    out = json.loads(proc.stdout.strip())
    assert "date-provenance-pill" in out["blankHtml"]
    assert "2024-07-03" in out["blankHtml"]
    assert "blank" in out["blankHtml"].lower()

    assert "date-provenance-pill" in out["typoHtml"]
    assert "2024-07-03" in out["typoHtml"]
    assert "03..07.2024" in out["typoHtml"]

    assert "date-provenance-pill" in out["devHtml"]
    assert "2024-12-09" in out["devHtml"]
    assert "०९.१२.२०२४" in out["devHtml"]

    assert "date-provenance-pill" not in out["exactHtml"]
    assert "2024-08-10" in out["exactHtml"]
