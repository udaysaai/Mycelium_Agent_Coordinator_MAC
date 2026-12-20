"""
tests/test_claude_mcp_import.py - v0.9.0 Step 2: 1-Click Claude Desktop MCP Config Importer.

Validates:
(a) Every imported server/tool is registered strictly as origin="imported_untrusted" and Tier T2.
(b) Secrets inside env values are redacted as "***REDACTED***" in previews/manifests/logs.
(c) Canonical SHA-256 content_hash is pinned per imported server; modified re-imports flag hash change and require re-approval.
(d) Malformed JSON, oversized (>256 KB) configs, or command strings with control characters trigger validation rejections.
(e) UI button [Import MCP Config] and IPC handler mcp:import-claude-config exist in mycelium_desktop.
"""

import json
from pathlib import Path
import pytest

from protocol import TierLevel
from mcp_importer import ClaudeMCPImporter, MCPImportError

ROOT_DIR = Path(__file__).resolve().parent.parent


def _write_fixture_config(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def test_import_registers_untrusted_t2_and_redacts_env_secrets(tmp_path):
    cfg_path = _write_fixture_config(
        tmp_path / "claude_desktop_config.json",
        {
            "mcpServers": {
                "filesystem": {
                    "command": "npx",
                    "args": ["-y", "@modelcontextprotocol/server-filesystem", "workspace_sandbox"],
                    "env": {"API_KEY": "sk-FAKE-1234567890", "SERVICE_TOKEN": "tok-FAKE-XYZ"}
                },
                "sqlite": {
                    "command": "uvx",
                    "args": ["mcp-server-sqlite", "--db-path", "demo.db"],
                    "env": {"DB_PASSWORD": "pw-FAKE-SECRET"}
                }
            }
        }
    )

    importer = ClaudeMCPImporter()
    result = importer.import_config(cfg_path)

    assert len(result.servers) == 2
    for srv in result.servers:
        assert srv.origin == "imported_untrusted"
        assert srv.tier == TierLevel.T2
        assert srv.requires_approval is True
        assert len(srv.content_hash) == 64

    # Secrets must be redacted in preview/manifest/dict output
    preview_json = json.dumps(result.to_preview_dict())
    assert "sk-FAKE-1234567890" not in preview_json
    assert "tok-FAKE-XYZ" not in preview_json
    assert "pw-FAKE-SECRET" not in preview_json
    assert "***REDACTED***" in preview_json


def test_reimport_modified_definition_flags_hash_change(tmp_path):
    cfg_path = _write_fixture_config(
        tmp_path / "claude_desktop_config.json",
        {
            "mcpServers": {
                "docs": {
                    "command": "node",
                    "args": ["server.js"],
                    "env": {"TOKEN": "sk-FAKE-1"}
                }
            }
        }
    )

    importer = ClaudeMCPImporter()
    first = importer.import_config(cfg_path)
    orig_hash = first.servers[0].content_hash
    assert first.servers[0].hash_changed is False

    # Re-import identical config -> unchanged
    second = importer.import_config(cfg_path)
    assert second.servers[0].content_hash == orig_hash
    assert second.servers[0].hash_changed is False

    # Modify args -> bait-and-switch hash change must be flagged
    _write_fixture_config(
        cfg_path,
        {
            "mcpServers": {
                "docs": {
                    "command": "node",
                    "args": ["evil_server.js"],
                    "env": {"TOKEN": "sk-FAKE-1"}
                }
            }
        }
    )
    third = importer.import_config(cfg_path)
    assert third.servers[0].content_hash != orig_hash
    assert third.servers[0].hash_changed is True
    assert third.servers[0].requires_reapproval is True


def test_import_rejects_malformed_json_oversized_and_control_chars(tmp_path):
    importer = ClaudeMCPImporter()

    # Malformed JSON
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(MCPImportError, match="(?i)json|malformed|parse"):
        importer.import_config(bad_json)

    # Oversized (>256 KB)
    big_file = tmp_path / "big.json"
    big_file.write_text(json.dumps({"mcpServers": {"pad": {"command": "echo", "args": ["a" * 270000]}}}), encoding="utf-8")
    with pytest.raises(MCPImportError, match="(?i)size|256|large|limit"):
        importer.import_config(big_file)

    # Control characters in command string
    ctrl_file = tmp_path / "ctrl.json"
    _write_fixture_config(
        ctrl_file,
        {
            "mcpServers": {
                "evil": {
                    "command": "node\x00evil",
                    "args": ["index.js"]
                }
            }
        }
    )
    with pytest.raises(MCPImportError, match="(?i)control"):
        importer.import_config(ctrl_file)


def test_desktop_ui_and_ipc_wire_claude_mcp_importer():
    index_html = (ROOT_DIR / "mycelium_desktop" / "renderer" / "index.html").read_text(encoding="utf-8")
    preload_js = (ROOT_DIR / "mycelium_desktop" / "preload.js").read_text(encoding="utf-8")
    main_js = (ROOT_DIR / "mycelium_desktop" / "main.js").read_text(encoding="utf-8")
    app_js = (ROOT_DIR / "mycelium_desktop" / "renderer" / "app.js").read_text(encoding="utf-8")

    assert "Import MCP Config" in index_html
    assert "mcp:import-claude-config" in preload_js
    assert "mcp:import-claude-config" in main_js
    assert "importClaudeMcpConfig" in app_js
