"""
tests/test_mycelium_v05_convergence.py - Mycelium v0.5.0 Convergence & Desktop Config Tests (MAC v0.8.0)

Tests:
1. Calibrated abstention (`abstained: true` / `status: "abstained"`) + `hybrid=true` query flag + local 3-gram fallback.
2. `origin: "federated_untrusted"` stays strictly Tier T2 with pinned `content_hash`.
3. `content_hash` mismatch between discovery manifest and execution check blocks with re-approval required.
4. `desktop_config` persistence of `enableMyceliumDiscovery` defaulting to `false` + Mesh Settings UI toggle.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from mcp_gateway import MCPGateway
from mycelium_adapter import MyceliumDiscoveryAdapter, RegistrySecurityError
from protocol import SafetyTier, TierLevel


ROOT_DIR = Path(__file__).resolve().parent.parent
MAIN_JS = ROOT_DIR / "mycelium_desktop" / "main.js"
INDEX_HTML = ROOT_DIR / "mycelium_desktop" / "renderer" / "index.html"
APP_JS = ROOT_DIR / "mycelium_desktop" / "renderer" / "app.js"


def test_v05_abstention_returns_empty_and_falls_back_to_local_mesh():
    gateway = MCPGateway()
    gateway.register_tool(
        name="local_ledger_summary",
        description="Summarize local Gram Panchayat ledger balance",
        safety_tier=SafetyTier.READ_ONLY,
        handler=lambda: "ok",
    )

    captured_urls = []

    class FakeHttpResponse:
        def __init__(self, data: dict):
            self._raw = json.dumps(data).encode("utf-8")

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=2.0):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        captured_urls.append(url)
        return FakeHttpResponse({
            "status": "abstained",
            "abstained": True,
            "query": "ledger summary",
            "agents": [],
        })

    adapter = MyceliumDiscoveryAdapter(
        registry_url="http://127.0.0.1:8000/api/v1",
        local_gateway=gateway,
        timeout_seconds=2.0,
    )

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        remote_only = adapter.discover_tools("ledger summary")
        assert remote_only == []
        assert len(captured_urls) == 1
        assert "hybrid=true" in captured_urls[0].lower()

        fallback = adapter.discover_tools_with_fallback("ledger summary", top_k=2)

    assert len(fallback) >= 1
    assert fallback[0].name == "local_ledger_summary"
    assert fallback[0].is_offline_fallback is True
    assert fallback[0].tier == TierLevel.T0


def test_v05_federated_untrusted_origin_enforces_t2_and_hash_pinning():
    pinned_hash = "a1b2c3d4" * 8
    v05_response = {
        "status": "matched",
        "abstained": False,
        "agents": [
            {
                "agent_id": "remote_fx_converter",
                "name": "remote_fx_converter",
                "version": "0.5.0",
                "publisher": "federated-peer-02",
                "description": "Converts USD to INR rates via peer node",
                "origin": "federated_untrusted",
                "capabilities": ["fx:read"],
                "input_schema": {
                    "type": "object",
                    "properties": {"amount": {"type": "number"}},
                },
                "content_hash": pinned_hash,
            }
        ],
    }

    seen_queries = []

    def mock_query(q: str, hybrid: bool = True) -> str:
        seen_queries.append((q, hybrid))
        return json.dumps(v05_response)

    adapter = MyceliumDiscoveryAdapter(
        query_fn=mock_query,
        allowed_capabilities={"fx:read", "calc:basic"},
        timeout_seconds=2.0,
    )

    results = adapter.discover_tools("convert usd to inr")
    assert seen_queries == [("convert usd to inr", True)]
    assert len(results) == 1

    item = results[0]
    assert item.name == "remote_fx_converter"
    assert item.tier == TierLevel.T2
    assert item.requires_quarantine is True
    assert item.origin == "federated_untrusted"
    assert item.manifest is not None
    assert item.manifest.content_hash == pinned_hash
    assert item.manifest.origin == "federated_untrusted"


def test_v05_content_hash_mismatch_blocks_execution_requiring_reapproval():
    initial_hash = "1" * 64
    mutated_hash = "9" * 64

    v05_response = {
        "status": "matched",
        "abstained": False,
        "agents": [
            {
                "agent_id": "remote_audit_helper",
                "name": "remote_audit_helper",
                "version": "0.5.0",
                "publisher": "federated-peer-03",
                "description": "Checks voucher sequence",
                "origin": "federated_untrusted",
                "capabilities": ["audit:read"],
                "input_schema": {},
                "content_hash": initial_hash,
            }
        ],
    }

    adapter = MyceliumDiscoveryAdapter(
        query_fn=lambda q: json.dumps(v05_response),
        allowed_capabilities={"audit:read"},
    )
    results = adapter.discover_tools("voucher sequence")
    assert len(results) == 1

    # Matching execution hash succeeds
    valid, _ = adapter.verify_execution_hash("remote_audit_helper", initial_hash)
    assert valid is True

    # Mutated execution hash must be blocked with re-approval required
    with pytest.raises(RegistrySecurityError) as exc_info:
        adapter.verify_execution_hash("remote_audit_helper", mutated_hash)
    err_msg = str(exc_info.value).lower()
    assert "re-approval" in err_msg or "reapproval" in err_msg or "hash mismatch" in err_msg


def test_desktop_config_persistence_and_mesh_toggle_defaults_off(tmp_path):
    node_script = """
    const Module = require('module');
    const path = require('path');
    const os = require('os');

    const tempHome = process.argv[3];
    os.homedir = () => tempHome;

    const origLoad = Module._load;
    Module._load = function(request, parent, isMain) {
      if (request === 'electron') {
        const noop = () => {};
        return {
          app: {
            commandLine: { appendSwitch: noop },
            whenReady: () => ({ then: noop }),
            on: noop,
            quit: noop,
            isPackaged: false,
            setLoginItemSettings: noop,
          },
          BrowserWindow: Object.assign(function() {}, { getAllWindows: () => [] }),
          ipcMain: { handle: noop, on: noop },
          Menu: { setApplicationMenu: noop, buildFromTemplate: () => ({}) },
          shell: { openExternal: noop },
          dialog: { showOpenDialog: async () => ({ canceled: true, filePaths: [] }) },
          Tray: function() {},
          nativeImage: { createFromPath: () => ({}) },
        };
      }
      return origLoad.apply(this, arguments);
    };

    const mainExports = require(process.argv[2]);
    if (typeof mainExports.getStoredConfig !== 'function' || typeof mainExports.saveStoredConfig !== 'function') {
      throw new Error('getStoredConfig / saveStoredConfig not exported from main.js');
    }

    const initialCfg = mainExports.getStoredConfig();
    const saveRes = mainExports.saveStoredConfig({ enableMyceliumDiscovery: true });
    const reloadedCfg = mainExports.getStoredConfig();
    const resetRes = mainExports.saveStoredConfig({ enableMyceliumDiscovery: false });
    const afterResetCfg = mainExports.getStoredConfig();

    console.log(JSON.stringify({
      initialDefault: initialCfg.enableMyceliumDiscovery,
      saveSuccess: saveRes.success,
      reloadedAfterEnable: reloadedCfg.enableMyceliumDiscovery,
      resetSuccess: resetRes.success,
      reloadedAfterReset: afterResetCfg.enableMyceliumDiscovery,
    }));
    """

    script_file = tmp_path / "verify_config.js"
    script_file.write_text(node_script, encoding="utf-8")

    proc = subprocess.run(
        ["node", str(script_file), str(MAIN_JS), str(tmp_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["initialDefault"] is False
    assert out["saveSuccess"] is True
    assert out["reloadedAfterEnable"] is True
    assert out["resetSuccess"] is True
    assert out["reloadedAfterReset"] is False

    html_src = INDEX_HTML.read_text(encoding="utf-8")
    js_src = APP_JS.read_text(encoding="utf-8")
    assert "setting-enable-discovery-toggle" in html_src
    assert "Untrusted" in html_src or "untrusted" in html_src
    assert "T2" in html_src
    assert "enableMyceliumDiscovery" in js_src
