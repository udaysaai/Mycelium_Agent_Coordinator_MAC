"""
mac/mcp_importer.py - 1-Click Claude Desktop MCP Config Importer (v0.9.0)

Safely imports server definitions from claude_desktop_config.json:
1. Registers every imported server strictly as origin="imported_untrusted" and Tier T2.
2. Redacts all env values as "***REDACTED***" in previews, manifests, and logs.
3. Computes a canonical SHA-256 content_hash per server and flags hash changes on re-import.
4. Rejects malformed JSON, oversized (>256 KB) files, and control characters in commands/args.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from protocol import TierLevel

MAX_CONFIG_BYTES = 256 * 1024  # 256 KB
REDACTED_VALUE = "***REDACTED***"
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class MCPImportError(Exception):
    """Raised when an imported MCP configuration fails validation."""


class ImportedServerEntry(BaseModel):
    """Untrusted external MCP server definition imported from Claude Desktop."""
    name: str
    command: str
    args: List[str] = Field(default_factory=list)
    env_redacted: Dict[str, str] = Field(default_factory=dict)
    origin: str = "imported_untrusted"
    tier: TierLevel = TierLevel.T2
    requires_approval: bool = True
    content_hash: str
    hash_changed: bool = False
    requires_reapproval: bool = False

    def to_preview_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "command": self.command,
            "args": list(self.args),
            "env": dict(self.env_redacted),
            "origin": self.origin,
            "tier": self.tier.value,
            "requires_approval": self.requires_approval,
            "content_hash": self.content_hash,
            "hash_changed": self.hash_changed,
            "requires_reapproval": self.requires_reapproval,
        }


class MCPImportResult(BaseModel):
    """Result bundle produced by ClaudeMCPImporter."""
    source_path: str
    servers: List[ImportedServerEntry] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)

    def to_preview_dict(self) -> Dict[str, Any]:
        return {
            "source_path": self.source_path,
            "server_count": len(self.servers),
            "warnings": list(self.warnings),
            "servers": [s.to_preview_dict() for s in self.servers],
        }


def default_claude_config_path() -> Path:
    """Return the default Windows path for Claude Desktop MCP config."""
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        return Path(appdata) / "Claude" / "claude_desktop_config.json"
    return Path.home() / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json"


def _canonical_server_hash(name: str, command: str, args: List[str], env: Dict[str, str]) -> str:
    """Compute canonical SHA-256 hash over server definition without exposing raw env secrets."""
    payload = {
        "name": name,
        "command": command,
        "args": args,
        "env": {k: str(env[k]) for k in sorted(env.keys())},
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class ClaudeMCPImporter:
    """Parses, validates, redacts, and hash-pins Claude Desktop MCP configurations."""

    def __init__(self, max_bytes: int = MAX_CONFIG_BYTES):
        self.max_bytes = max_bytes
        self._pinned_hashes: Dict[str, str] = {}

    def import_config(self, config_path: Optional[Path | str] = None) -> MCPImportResult:
        target = Path(config_path) if config_path is not None else default_claude_config_path()
        if not target.is_file():
            raise MCPImportError(f"Config file not found: {target}")

        size_bytes = target.stat().st_size
        if size_bytes > self.max_bytes:
            raise MCPImportError(
                f"Config file exceeds size limit ({size_bytes} bytes > {self.max_bytes} bytes / 256 KB)."
            )

        raw_text = target.read_text(encoding="utf-8", errors="replace")
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise MCPImportError(f"Malformed JSON in MCP config: {exc}") from exc

        if not isinstance(data, dict):
            raise MCPImportError("Top-level MCP config must be a JSON object.")

        mcp_servers = data.get("mcpServers")
        if not isinstance(mcp_servers, dict):
            raise MCPImportError("Config must contain an 'mcpServers' object.")

        warnings: List[str] = []
        entries: List[ImportedServerEntry] = []

        for srv_name, srv_def in mcp_servers.items():
            if not isinstance(srv_def, dict):
                warnings.append(f"Skipped '{srv_name}': definition is not an object.")
                continue

            command = srv_def.get("command")
            if not isinstance(command, str) or not command.strip():
                raise MCPImportError(f"Server '{srv_name}' missing valid string 'command'.")
            if _CONTROL_CHAR_RE.search(command):
                raise MCPImportError(f"Server '{srv_name}' command contains disallowed control characters.")

            raw_args = srv_def.get("args", [])
            if not isinstance(raw_args, list):
                raise MCPImportError(f"Server '{srv_name}' field 'args' must be a list.")
            args: List[str] = []
            for a in raw_args:
                a_str = str(a)
                if _CONTROL_CHAR_RE.search(a_str):
                    raise MCPImportError(f"Server '{srv_name}' arg contains disallowed control characters.")
                args.append(a_str)

            raw_env = srv_def.get("env", {})
            if raw_env is None:
                raw_env = {}
            if not isinstance(raw_env, dict):
                raise MCPImportError(f"Server '{srv_name}' field 'env' must be an object.")

            env_str: Dict[str, str] = {str(k): str(v) for k, v in raw_env.items()}
            env_redacted: Dict[str, str] = {k: REDACTED_VALUE for k in sorted(env_str.keys())}

            content_hash = _canonical_server_hash(srv_name, command, args, env_str)
            prev_hash = self._pinned_hashes.get(srv_name)
            hash_changed = prev_hash is not None and prev_hash != content_hash
            if hash_changed:
                warnings.append(f"Server '{srv_name}' definition hash changed; re-approval required.")
            self._pinned_hashes[srv_name] = content_hash

            entries.append(
                ImportedServerEntry(
                    name=str(srv_name),
                    command=command,
                    args=args,
                    env_redacted=env_redacted,
                    origin="imported_untrusted",
                    tier=TierLevel.T2,
                    requires_approval=True,
                    content_hash=content_hash,
                    hash_changed=hash_changed,
                    requires_reapproval=hash_changed,
                )
            )

        return MCPImportResult(
            source_path=str(target),
            servers=entries,
            warnings=warnings,
        )
