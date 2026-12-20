/**
 * US Neural - Mycelium Desktop Application
 * Module: model_display.js
 * Single source of truth for displaying the active provider and model ID.
 * Zero hardcoded fallback model names.
 */

(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.ModelDisplay = factory();
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const PROVIDER_LABELS = {
    groq: 'Groq',
    gemini: 'Google Gemini',
    openai: 'OpenAI',
    claude: 'Anthropic Claude',
    anthropic: 'Anthropic Claude',
    ollama: 'Ollama (Local)',
    custom: 'Custom'
  };

  const MODEL_CONFIG_KEY = {
    groq: 'groqModel',
    gemini: 'geminiModel',
    openai: 'openaiModel',
    claude: 'anthropicModel',
    anthropic: 'anthropicModel',
    ollama: 'ollamaModel',
    custom: 'customModel'
  };

  function getActiveModelDisplay(cfg) {
    const c = cfg || {};
    const rawProv = String(c.provider || '').toLowerCase().trim();
    const provider = rawProv === 'anthropic' ? 'claude' : (rawProv || 'unknown');
    const providerLabel = PROVIDER_LABELS[provider] || (rawProv ? rawProv.toUpperCase() : 'No Provider');
    const key = MODEL_CONFIG_KEY[provider];
    const model = (key && c[key] ? String(c[key]).trim() : '') || String(c.activeModel || '').trim();
    const display = model ? `${providerLabel} · ${model}` : providerLabel;
    return {
      provider,
      providerLabel,
      model,
      display
    };
  }

  return {
    PROVIDER_LABELS,
    MODEL_CONFIG_KEY,
    getActiveModelDisplay
  };
});
