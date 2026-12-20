/**
 * US Neural - Mycelium Desktop Application
 * Module: history_store.js
 * Local JSON conversation history store for Chat and Agent modes.
 * Stored strictly under Electron app.getPath('userData')/history.json.
 */

const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

class HistoryStore {
  constructor(userDataDir) {
    this.userDataDir = userDataDir;
    this.filePath = path.join(userDataDir, 'history.json');
  }

  _readAll() {
    try {
      if (!fs.existsSync(this.filePath)) return [];
      const raw = fs.readFileSync(this.filePath, 'utf-8');
      const parsed = JSON.parse(raw);
      return Array.isArray(parsed) ? parsed : [];
    } catch (_err) {
      return [];
    }
  }

  _writeAll(items) {
    fs.mkdirSync(this.userDataDir, { recursive: true });
    fs.writeFileSync(this.filePath, JSON.stringify(items, null, 2), 'utf-8');
  }

  list(mode) {
    const items = this._readAll();
    const filtered = mode ? items.filter((c) => (c.mode || 'chat') === mode) : items;
    return filtered.sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
  }

  get(id) {
    return this._readAll().find((c) => c.id === id) || null;
  }

  saveSession(session) {
    const items = this._readAll();
    const now = Date.now();
    const id = session.id || crypto.randomUUID();
    const existingIdx = items.findIndex((c) => c.id === id);

    const record = {
      id,
      mode: session.mode === 'agent' ? 'agent' : 'chat',
      title: String(session.title || 'New Conversation').slice(0, 80),
      messages: Array.isArray(session.messages) ? session.messages : [],
      provider: session.provider || '',
      model: session.model || '',
      createdAt: existingIdx >= 0 ? items[existingIdx].createdAt : now,
      updatedAt: now
    };

    if (existingIdx >= 0) {
      items[existingIdx] = record;
    } else {
      items.push(record);
    }

    this._writeAll(items);
    return record;
  }

  rename(id, newTitle) {
    const items = this._readAll();
    const item = items.find((c) => c.id === id);
    if (!item) return null;
    item.title = String(newTitle || item.title).trim().slice(0, 80) || item.title;
    item.updatedAt = Date.now();
    this._writeAll(items);
    return item;
  }

  delete(id) {
    const items = this._readAll();
    const next = items.filter((c) => c.id !== id);
    if (next.length === items.length) return false;
    this._writeAll(next);
    return true;
  }
}

module.exports = { HistoryStore };
