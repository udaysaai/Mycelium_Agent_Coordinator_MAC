"""
tests/test_run_receipt_card.py - v0.9.0 Step 4: Shareable Verified Run Receipt Card.
"""

import json
import subprocess
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_run_receipt_card_renders_all_required_fields_and_buttons():
    helper_path = ROOT_DIR / "mycelium_desktop" / "renderer" / "ask_first_ui.js"
    node_script = r"""
const path = require('path');
const helper = require(path.resolve(process.argv[1]));
const html = helper.renderRunReceiptCardHtml({
  contractId: 'ctr-v09-001',
  clarificationsCount: 2,
  providerPath: 'Groq -> (429 relay) -> Gemini',
  routingMode: 'semantic-edge',
  latencyMs: 8,
  t2Approvals: 1,
  t2Rejections: 0,
  verdict: 'VERIFIED',
  manifestSha256: 'abc123def4567890abc123def4567890abc123def4567890abc123def4567890'
});
console.log(JSON.stringify({ html }));
"""
    proc = subprocess.run(
        ["node", "-e", node_script, str(helper_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    html = json.loads(proc.stdout.strip())["html"]
    assert "ctr-v09-001" in html
    assert "Groq -&gt; (429 relay) -&gt; Gemini" in html
    assert "semantic-edge (8 ms)" in html
    assert "VERIFIED" in html
    assert "abc123def4567890" in html
    assert "Copy Receipt" in html
    assert "Export Receipt JSON" in html


def test_desktop_package_version_is_0_9_0():
    pkg = json.loads((ROOT_DIR / "mycelium_desktop" / "package.json").read_text(encoding="utf-8"))
    assert pkg["version"] == "0.9.0"
