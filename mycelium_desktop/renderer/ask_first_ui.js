/**
 * US Neural - Mycelium Desktop Application
 * Module: ask_first_ui.js
 * Pure rendering helpers for Ask-First Clarification Chips, Pre-Flight Plan Cards,
 * and Shareable Verified Run Receipt Cards.
 * Performs zero tool execution prior to explicit user approval.
 */

(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.AskFirstUI = factory();
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  function escapeHtml(val) {
    return String(val === null || val === undefined ? '' : val)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function renderClarificationCardHtml(questions, options) {
    const list = Array.isArray(questions) ? questions.slice(0, 3) : [];
    const opts = options || {};
    const title = opts.title || 'Quick Clarifications Before Running';

    const rowsHtml = list.map((q) => {
      const qid = escapeHtml(q.id || '');
      const label = escapeHtml(q.label || q.id || 'Option');
      const defVal = q.default;
      const chips = (Array.isArray(q.options) ? q.options : []).map((opt) => {
        const isDefault = opt === defVal;
        const valEsc = escapeHtml(opt);
        return (
          `<button type="button" class="clarify-option-chip${isDefault ? ' active' : ''}" ` +
          `data-question-id="${qid}" data-option-value="${valEsc}">${valEsc}</button>`
        );
      }).join('');

      return (
        `<div class="clarify-question-row" data-question-id="${qid}">` +
          `<div class="clarify-question-label">${label}</div>` +
          `<div class="clarify-option-chips">${chips}</div>` +
        `</div>`
      );
    }).join('');

    return (
      `<div class="clarification-card" data-testid="clarification-card">` +
        `<div class="clarification-card-header">` +
          `<span class="clarification-badge">ASK-FIRST GATE</span>` +
          `<h4>${escapeHtml(title)}</h4>` +
        `</div>` +
        `<div class="clarification-questions-list">${rowsHtml}</div>` +
        `<div class="clarification-card-actions">` +
          `<button type="button" class="btn-skip-defaults" data-action="skip-defaults">Skip &amp; use safe defaults</button>` +
          `<button type="button" class="btn-lock-plan" data-action="lock-answers">Build Pre-Flight Plan</button>` +
        `</div>` +
      `</div>`
    );
  }

  function _renderList(items, emptyLabel) {
    const arr = Array.isArray(items) ? items : [];
    if (arr.length === 0) {
      return `<li class="preflight-empty">${escapeHtml(emptyLabel || 'None')}</li>`;
    }
    return arr.map((item) => `<li><code>${escapeHtml(item)}</code></li>`).join('');
  }

  function isEmptyPreflightPlan(plan) {
    const p = plan || {};
    const reads = Array.isArray(p.reads) ? p.reads.filter(Boolean) : [];
    const writes = Array.isArray(p.writes) ? p.writes.filter(Boolean) : [];
    const commands = Array.isArray(p.commands) ? p.commands.filter(Boolean) : [];
    return (reads.length + writes.length + commands.length) === 0;
  }

  function renderPreflightPlanCardHtml(plan, meta) {
    const p = plan || {};
    const m = meta || {};
    const contractId = escapeHtml(m.contractId || 'pending');
    const tiers = (Array.isArray(p.tiers_required) ? p.tiers_required : ['T1']).map((t) => {
      return `<span class="preflight-tier-badge">${escapeHtml(t)}</span>`;
    }).join(' ');
    const steps = Number(p.estimated_steps || 1);
    const isEmpty = isEmptyPreflightPlan(p);
    const emptyWarning = isEmpty
      ? `<div class="preflight-empty-warning" style="margin:8px 0;padding:8px 10px;border:1px solid #d29922;border-radius:6px;background:rgba(210,153,34,0.12);color:#fde68a;font-size:12px;">Empty plan — no file reads, writes, or shell commands planned. Route as a Browser task or Chat instead.</div>`
      : '';

    return (
      `<div class="preflight-plan-card" data-testid="preflight-plan-card" data-contract-id="${contractId}"${isEmpty ? ' data-empty-plan="1"' : ''}>` +
        `<div class="preflight-card-header">` +
          `<span class="preflight-badge">PRE-FLIGHT PLAN</span>` +
          `<span class="preflight-contract-id">Contract: <code>${contractId}</code></span>` +
        `</div>` +
        `<div class="preflight-meta-row">` +
          `<div>Tiers: ${tiers}</div>` +
          `<div>Estimated steps: <strong>${steps}</strong></div>` +
        `</div>` +
        emptyWarning +
        `<div class="preflight-grid">` +
          `<div class="preflight-section"><h5>Reads</h5><ul>${_renderList(p.reads, 'No file reads')}</ul></div>` +
          `<div class="preflight-section"><h5>Writes</h5><ul>${_renderList(p.writes, 'No file writes')}</ul></div>` +
          `<div class="preflight-section"><h5>Commands</h5><ul>${_renderList(p.commands, 'No shell commands')}</ul></div>` +
          `<div class="preflight-section"><h5>Verification</h5><ul>${_renderList(p.verification_checks, 'run_manifest_sha256')}</ul></div>` +
        `</div>` +
        `<div class="preflight-card-actions">` +
          `<button type="button" class="btn-preflight-cancel" data-action="cancel-plan">Cancel</button>` +
          `<button type="button" class="btn-preflight-approve" data-action="approve-run"${isEmpty ? ' disabled aria-disabled="true" title="Empty plan cannot be approved"' : ''}>Approve &amp; Run</button>` +
        `</div>` +
      `</div>`
    );
  }

  function renderRunReceiptCardHtml(receipt) {
    const r = receipt || {};
    const verdictRaw = String(r.verdict || 'UNVERIFIED').toUpperCase();
    const verdictClass =
      verdictRaw === 'VERIFIED' ? 'verdict-verified' :
      verdictRaw === 'FAILED' ? 'verdict-failed' : 'verdict-unverified';

    const providerPath = escapeHtml(r.providerPath || 'local');
    const routingMode = escapeHtml(r.routingMode || 'semantic-edge');
    const latencyMs = escapeHtml(r.latencyMs !== undefined ? r.latencyMs : '0');
    const contractId = escapeHtml(r.contractId || 'N/A');
    const clarifications = escapeHtml(r.clarificationsCount !== undefined ? r.clarificationsCount : 0);
    const approvals = escapeHtml(r.t2Approvals !== undefined ? r.t2Approvals : 0);
    const rejections = escapeHtml(r.t2Rejections !== undefined ? r.t2Rejections : 0);
    const manifestHash = escapeHtml(r.manifestSha256 || 'N/A');
    const reasonHtml = r.reason
      ? `<div class="rr-reason" style="margin-top:8px;font-size:12px;color:#fde68a;">${escapeHtml(r.reason)}</div>`
      : '';

    return (
      `<div class="run-receipt-card" data-testid="run-receipt-card">` +
        `<div class="run-receipt-header">` +
          `<span class="run-receipt-badge">RUN RECEIPT</span>` +
          `<span class="run-receipt-verdict ${verdictClass}">${escapeHtml(verdictRaw)}</span>` +
        `</div>` +
        `<div class="run-receipt-grid">` +
          `<div><span class="rr-label">Contract ID</span><code class="rr-val">${contractId}</code></div>` +
          `<div><span class="rr-label">Clarifications</span><span class="rr-val">${clarifications}</span></div>` +
          `<div><span class="rr-label">Provider Path</span><span class="rr-val">${providerPath}</span></div>` +
          `<div><span class="rr-label">Routing / Latency</span><span class="rr-val">${routingMode} (${latencyMs} ms)</span></div>` +
          `<div><span class="rr-label">T2 Approvals / Rejections</span><span class="rr-val">${approvals} / ${rejections}</span></div>` +
          `<div><span class="rr-label">Manifest SHA-256</span><code class="rr-val rr-hash" title="${manifestHash}">${manifestHash}</code></div>` +
        `</div>` +
        reasonHtml +
        `<div class="run-receipt-actions">` +
          `<button type="button" class="btn-copy-receipt" data-action="copy-receipt">Copy Receipt</button>` +
          `<button type="button" class="btn-export-receipt" data-action="export-receipt">Export Receipt JSON</button>` +
        `</div>` +
      `</div>`
    );
  }

  return {
    escapeHtml,
    isEmptyPreflightPlan,
    renderClarificationCardHtml,
    renderPreflightPlanCardHtml,
    renderRunReceiptCardHtml,
  };
});
