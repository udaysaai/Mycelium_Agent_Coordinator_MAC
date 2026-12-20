/**
 * US Neural - Mycelium Desktop Application
 * Module: workspace_resolver.js
 * Pure helper preventing packaged builds from opening resources/ or app.asar
 * as the user workspace directory.
 */

const fs = require('fs');
const path = require('path');

function isInsideAppBundle(dirPath) {
  if (!dirPath || typeof dirPath !== 'string') return false;
  const normalized = dirPath.replace(/\\/g, '/').toLowerCase();
  return (
    normalized.includes('/app.asar') ||
    normalized.endsWith('/resources') ||
    normalized.includes('/resources/app')
  );
}

function resolveDefaultWorkspacePath(opts = {}) {
  const {
    appIsPackaged = false,
    documentsDir = '',
    configWorkspacePath = '',
    devRootDir = path.resolve(__dirname, '..'),
    existsSync = fs.existsSync,
    mkdirSync = fs.mkdirSync
  } = opts;

  if (
    configWorkspacePath &&
    typeof configWorkspacePath === 'string' &&
    !isInsideAppBundle(configWorkspacePath) &&
    existsSync(configWorkspacePath)
  ) {
    return configWorkspacePath;
  }

  if (appIsPackaged || isInsideAppBundle(devRootDir)) {
    const safeDocs = documentsDir || path.join(require('os').homedir(), 'Documents');
    const safeWorkspace = path.join(safeDocs, 'MAC-Workspace');
    try {
      if (!existsSync(safeWorkspace)) {
        mkdirSync(safeWorkspace, { recursive: true });
      }
    } catch (_e) {
      // Best-effort auto-create
    }
    return safeWorkspace;
  }

  return devRootDir;
}

module.exports = {
  isInsideAppBundle,
  resolveDefaultWorkspacePath
};
