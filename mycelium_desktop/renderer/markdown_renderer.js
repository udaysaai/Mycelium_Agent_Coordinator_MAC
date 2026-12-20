/**
 * US Neural - Mycelium Desktop Application
 * Module: markdown_renderer.js
 * Offline Markdown + GFM Tables + Code Highlighting + KaTeX Math + DOMPurify Sanitization.
 * Works both in Electron Renderer (window globals from renderer/vendor/) and Node (require).
 */

(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.MarkdownRenderer = factory();
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  function getDeps() {
    let markedLib = typeof window !== 'undefined' ? window.marked : null;
    let katexLib = typeof window !== 'undefined' ? window.katex : null;
    let purifyLib = typeof window !== 'undefined' ? window.DOMPurify : null;
    let hljsLib = typeof window !== 'undefined' ? window.hljs : null;

    if (typeof require === 'function') {
      try { if (!markedLib) markedLib = require('marked'); } catch (_e) {}
      try { if (!katexLib) katexLib = require('katex'); } catch (_e) {}
      try { if (!hljsLib) hljsLib = require('highlight.js'); } catch (_e) {}
      try {
        if (!purifyLib) {
          const dp = require('dompurify');
          if (dp && typeof dp.sanitize === 'function') {
            purifyLib = dp;
          } else if (typeof window !== 'undefined' && typeof dp === 'function') {
            purifyLib = dp(window);
          }
        }
      } catch (_e) {}
    }

    return { markedLib, katexLib, purifyLib, hljsLib };
  }

  function escapeHtmlBasic(str) {
    return String(str === null || str === undefined ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function fallbackSanitize(html) {
    // Defense-in-depth sanitizer when DOMPurify lacks a DOM window (bare Node tests)
    return String(html || '')
      .replace(/<script[\s\S]*?<\/script>/gi, '')
      .replace(/<iframe[\s\S]*?<\/iframe>/gi, '')
      .replace(/<object[\s\S]*?<\/object>/gi, '')
      .replace(/\s+on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi, '')
      .replace(/\s+href\s*=\s*["']\s*javascript:[^"']*["']/gi, ' href="#"')
      .replace(/\s+src\s*=\s*["']\s*javascript:[^"']*["']/gi, '');
  }

  function renderMathPlaceholders(text, katexLib) {
    const blocks = [];
    const stash = (tex, displayMode) => {
      let rendered;
      if (katexLib && typeof katexLib.renderToString === 'function') {
        try {
          rendered = katexLib.renderToString(tex.trim(), {
            displayMode,
            throwOnError: false,
            strict: false,
            output: 'html'
          });
        } catch (_err) {
          rendered = escapeHtmlBasic(tex);
        }
      } else {
        rendered = `<span class="math-fallback">${escapeHtmlBasic(tex)}</span>`;
      }
      const token = `@@MAC_MATH_${blocks.length}@@`;
      blocks.push({ token, html: displayMode ? `<div class="katex-display-wrap">${rendered}</div>` : rendered });
      return token;
    };

    // Preserve fenced code blocks & inline code so $ inside code is NOT treated as math
    const codeSlots = [];
    let out = String(text || '').replace(/```[\s\S]*?```|`[^`\n]+`/g, (match) => {
      const token = `@@MAC_CODE_${codeSlots.length}@@`;
      codeSlots.push({ token, raw: match });
      return token;
    });

    // Display math: \[ ... \] and $$ ... $$
    out = out.replace(/\\\[([\s\S]+?)\\\]/g, (_m, tex) => stash(tex, true));
    out = out.replace(/\$\$([\s\S]+?)\$\$/g, (_m, tex) => stash(tex, true));
    // Inline math: \( ... \) and single $ ... $ (avoid prices like $100)
    out = out.replace(/\\\(([\s\S]+?)\\\)/g, (_m, tex) => stash(tex, false));
    out = out.replace(/\$([^\s$][^$\n]*?[^\s$]|\S)\$/g, (_m, tex) => {
      if (/^\d[\d,.]*$/.test(tex.trim())) return _m;
      return stash(tex, false);
    });

    // Restore code blocks before Markdown parses them
    codeSlots.forEach(({ token, raw }) => {
      out = out.replace(token, raw);
    });

    return { text: out, blocks };
  }

  function renderMarkdown(rawText) {
    if (!rawText) return '';
    const { markedLib, katexLib, purifyLib, hljsLib } = getDeps();
    const { text: mathProtected, blocks } = renderMathPlaceholders(String(rawText), katexLib);

    let html = '';
    const markedParse =
      markedLib && typeof markedLib.parse === 'function'
        ? markedLib.parse.bind(markedLib)
        : (markedLib && markedLib.marked && typeof markedLib.marked.parse === 'function'
          ? markedLib.marked.parse.bind(markedLib.marked)
          : null);

    if (markedParse) {
      const renderer = markedLib.Renderer ? new markedLib.Renderer() : null;
      if (renderer) {
        renderer.code = function (codeArg, langArg) {
          const codeText = typeof codeArg === 'object' && codeArg !== null ? String(codeArg.text || '') : String(codeArg || '');
          const rawLang = typeof codeArg === 'object' && codeArg !== null ? String(codeArg.lang || '') : String(langArg || '');
          const safeLang = rawLang.trim().replace(/[^a-zA-Z0-9_+-]/g, '');
          let highlighted = escapeHtmlBasic(codeText);
          if (hljsLib && typeof hljsLib.highlight === 'function' && safeLang && hljsLib.getLanguage && hljsLib.getLanguage(safeLang)) {
            try {
              highlighted = hljsLib.highlight(codeText, { language: safeLang }).value;
            } catch (_e) {}
          } else if (hljsLib && typeof hljsLib.highlightAuto === 'function') {
            try {
              highlighted = hljsLib.highlightAuto(codeText).value;
            } catch (_e) {}
          }
          const langLabel = safeLang || 'code';
          return (
            `<div class="md-code-block">` +
              `<div class="md-code-header">` +
                `<span class="md-code-lang">${escapeHtmlBasic(langLabel)}</span>` +
                `<button type="button" class="md-copy-btn" data-copy-code="true">Copy</button>` +
              `</div>` +
              `<pre><code class="hljs language-${escapeHtmlBasic(langLabel)}">${highlighted}</code></pre>` +
            `</div>`
          );
        };
      }

      const opts = { gfm: true, breaks: true };
      if (renderer) opts.renderer = renderer;
      html = markedParse(mathProtected, opts);
    } else {
      html = `<p>${escapeHtmlBasic(mathProtected).replace(/\n/g, '<br>')}</p>`;
    }

    // Wrap tables for horizontal overflow scrolling
    html = html.replace(/<table([\s\S]*?)<\/table>/gi, '<div class="md-table-wrap"><table$1</table></div>');

    // Sanitize EVERY output with DOMPurify (plus fallback in bare Node)
    if (purifyLib && typeof purifyLib.sanitize === 'function') {
      html = purifyLib.sanitize(html, {
        USE_PROFILES: { html: true },
        FORBID_TAGS: ['script', 'iframe', 'object', 'embed', 'style'],
        FORBID_ATTR: ['onerror', 'onload', 'onclick', 'onmouseover', 'onfocus', 'onblur']
      });
    } else {
      html = fallbackSanitize(html);
    }

    // Re-inject KaTeX HTML (already generated safely from KaTeX, never raw user HTML)
    blocks.forEach(({ token, html: katexHtml }) => {
      html = html.replace(token, katexHtml);
    });

    return html;
  }

  return {
    renderMarkdown,
    renderMathPlaceholders,
    fallbackSanitize
  };
});
