/**
 * US Neural - Mycelium Desktop Application
 * Module: mcp_store.js
 * Persistent local registry for imported Claude Desktop MCP servers.
 * Stored under app.getPath('userData')/mcp_servers.json.
 * Stores strictly redacted env maps (never raw API keys/secrets).
 */

const fs = require('fs');
const path = require('path');

class MCPServerStore {
  constructor(userDataDir) {
    this.userDataDir = userDataDir;
    this.filePath = path.join(userDataDir, 'mcp_servers.json');
  }

  _readAll() {
    try {
      if (!fs.existsSync(this.filePath)) return [];
      const raw = fs.readFileSync(this.filePath, 'utf-8');
      const parsed = JSON.parse(raw);
      return Array.isArray(parsed) ? parsed : [];
    } catch (_e) {
      return [];
    }
  }

  _writeAll(servers) {
    fs.mkdirSync(this.userDataDir, { recursive: true });
    fs.writeFileSync(this.filePath, JSON.stringify(servers, null, 2), 'utf-8');
  }

  list() {
    return this._readAll();
  }

  upsertMany(newServers) {
    const existing = this._readAll();
    const byName = new Map(existing.map((s) => [s.name, s]));
    const now = new Date().toISOString();

    for (const s of (Array.isArray(newServers) ? newServers : [])) {
      if (!s || !s.name) continue;
      const prev = byName.get(s.name);
      const hashChanged = prev ? prev.content_hash !== s.content_hash : Boolean(s.hash_changed);
      // Enforce redacted env only
      const safeEnv = {};
      if (s.env && typeof s.env === 'object') {
        Object.keys(s.env).sort().forEach((k) => {
          safeEnv[k] = '***REDACTED***';
        });
      }
      byName.set(s.name, {
        name: String(s.name),
        command: String(s.command || ''),
        args: Array.isArray(s.args) ? s.args.map(String) : [],
        env: safeEnv,
        origin: 'imported_untrusted',
        tier: 'T2',
        requires_approval: true,
        content_hash: String(s.content_hash || ''),
        hash_changed: hashChanged,
        requires_reapproval: hashChanged,
        importedAt: now
      });
    }

    const merged = Array.from(byName.values());
    this._writeAll(merged);
    return merged;
  }

  remove(name) {
    const existing = this._readAll();
    const next = existing.filter((s) => s.name !== name);
    this._writeAll(next);
    return next;
  }
}

module.exports = { MCPServerStore };
