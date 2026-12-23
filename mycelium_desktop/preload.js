/**
 * US Neural - Mycelium Desktop Application
 * Preload Script (Secure IPC Context Bridge)
 * Exposes Config, Registry Health, LLM Gateway, and Coordinator APIs
 */

const { contextBridge, ipcRenderer, webFrame } = require('electron');

contextBridge.exposeInMainWorld('mycelium', {
  // Settings & Configuration Store
  getConfig: () => ipcRenderer.invoke('config:get'),
  saveConfig: (newConfig) => ipcRenderer.invoke('config:save', newConfig),

  // Appearance & Desktop Zoom
  setZoomFactor: (factor) => {
    try {
      webFrame.setZoomFactor(Number(factor) || 1.0);
    } catch (e) {}
    return ipcRenderer.invoke('window:set-zoom', factor);
  },

  // Native Workspace Directory Selector
  selectWorkspaceDirectory: () => ipcRenderer.invoke('dialog:select-workspace'),
  selectFile: (options) => ipcRenderer.invoke('dialog:select-file', options),
  runReconciliation: (payload) => ipcRenderer.invoke('run-reconciliation', payload),

  // Desktop Integration & Startup
  setLoginItemSettings: (openAtLogin) => ipcRenderer.invoke('app:set-login-item', openAtLogin),

  // Session & Maintenance Cache
  clearAppData: () => ipcRenderer.invoke('app:clear-data'),

  // Live Mycelium Semantic Registry
  checkRegistryHealth: (registryUrl) => ipcRenderer.invoke('registry:health', registryUrl),
  discoverRegistry: (query, registryUrl) => ipcRenderer.invoke('registry:discover', { query, registryUrl }),
  launchRegistry: () => ipcRenderer.invoke('registry:launch'),
  importClaudeMcpConfig: (configPath) => ipcRenderer.invoke('mcp:import-claude-config', { configPath }),
  listMcpServers: () => ipcRenderer.invoke('mcp:list-servers'),
  removeMcpServer: (name) => ipcRenderer.invoke('mcp:remove-server', name),
  agentEvaluateIntake: (payload) => ipcRenderer.invoke('agent:evaluate-intake', payload),
  agentRunRelay: (payload) => ipcRenderer.invoke('agent:run-relay', payload),
  runLiveBrowserAgent: (payload) => ipcRenderer.invoke('agent:run-live-browser', payload),
  abortLiveBrowserAgent: () => ipcRenderer.invoke('agent:abort-live-browser'),
  onLiveAgentEvent: (callback) => {
    ipcRenderer.on('live-agent-event', (_event, data) => callback(data));
  },
  runFreehandAgent: (payload) => ipcRenderer.invoke('agent:run-freehand', payload),
  abortFreehandAgent: () => ipcRenderer.invoke('agent:abort-freehand'),
  onFreehandAgentEvent: (callback) => {
    ipcRenderer.on('freehand-agent-event', (_event, data) => callback(data));
  },
  listSavedRecipes: () => ipcRenderer.invoke('recipe:list-saved'),
  saveRealRecipe: (recipe) => ipcRenderer.invoke('recipe:save', recipe),
  deleteSavedRecipe: (id) => ipcRenderer.invoke('recipe:delete', id),

  // Multi-Provider LLM Gateway & Validation
  executePrompt: (prompt, context) => ipcRenderer.invoke('llm:prompt', { prompt, context }),
  historyList: (mode) => ipcRenderer.invoke('history:list', mode),
  historyGet: (id) => ipcRenderer.invoke('history:get', id),
  historySave: (session) => ipcRenderer.invoke('history:save', session),
  historyRename: (id, title) => ipcRenderer.invoke('history:rename', { id, title }),
  historyDelete: (id) => ipcRenderer.invoke('history:delete', id),
  testProviderConnection: (params) => ipcRenderer.invoke('provider:test-connection', params),
  validateProviderKey: (params) => ipcRenderer.invoke('provider:test-connection', params),
  openExternal: (url) => ipcRenderer.invoke('shell:open-external', url),

  // Python Coordinator Command & Intent Dispatch
  dispatchIntent: (data) => ipcRenderer.send('dispatch-intent', data),
  
  // HOL (Human-On-The-Loop) Quarantine Decision
  submitHolDecision: (quarantineId, approved) => {
    if (typeof quarantineId !== 'string' || !quarantineId.trim()) {
      throw new Error('Invalid quarantineId: must be a non-empty string');
    }
    if (typeof approved !== 'boolean') {
      throw new Error('Invalid approved flag: must be a boolean');
    }
    ipcRenderer.send('hol-decision', { quarantineId: quarantineId.trim(), approved });
  },
  requestStatus: () => ipcRenderer.invoke('get-status'),

  // Workspace Operations
  getWorkspaceTree: () => ipcRenderer.send('get-workspace-tree'),
  readFile: (filePath) => ipcRenderer.send('read-file', { filePath }),
  writeFile: (filePath, content) => ipcRenderer.send('write-file', { filePath, content }),

  // Mesh Network Telemetry
  getMeshNodes: () => ipcRenderer.send('get-mesh-nodes'),

  // Window Controls
  minimizeWindow: () => ipcRenderer.send('window-minimize'),
  maximizeWindow: () => ipcRenderer.send('window-maximize'),
  closeWindow: () => ipcRenderer.send('window-close'),

  // Process & Subprocess Abort / Circuit Breaker
  abortExecution: () => ipcRenderer.invoke('process:abort'),

  // Event Listeners from Python Coordinator via Electron Main
  onSystemReady: (callback) => {
    ipcRenderer.on('system-ready', (_event, data) => callback(data));
  },
  onSemanticDiscovery: (callback) => {
    ipcRenderer.on('semantic-discovery', (_event, data) => callback(data));
  },
  onHolQuarantine: (callback) => {
    ipcRenderer.on('hol-quarantine', (_event, data) => callback(data));
  },
  onExecutionComplete: (callback) => {
    ipcRenderer.on('execution-complete', (_event, data) => callback(data));
  },
  onExecutionAborted: (callback) => {
    ipcRenderer.on('execution-aborted', (_event, data) => callback(data));
  },
  onWorkspaceTree: (callback) => {
    ipcRenderer.on('workspace-tree', (_event, data) => callback(data));
  },
  onMeshNodes: (callback) => {
    ipcRenderer.on('mesh-nodes', (_event, data) => callback(data));
  },
  onFileContent: (callback) => {
    ipcRenderer.on('file-content', (_event, data) => callback(data));
  },
  onFileWritten: (callback) => {
    ipcRenderer.on('file-written', (_event, data) => callback(data));
  },
  onBridgeError: (callback) => {
    ipcRenderer.on('bridge-error', (_event, data) => callback(data));
  },

  // Universal Developer Shortcuts Event Listener
  onShortcut: (callback) => {
    const channels = [
      'shortcut:toggle-settings',
      'shortcut:toggle-sidebar',
      'shortcut:focus-prompt',
      'shortcut:toggle-drawer',
      'shortcut:escape'
    ];
    channels.forEach((channel) => {
      ipcRenderer.on(channel, (_event, ...args) => callback(channel.replace('shortcut:', ''), ...args));
    });
  }
});

contextBridge.exposeInMainWorld('electronAPI', {
  invoke: (channel, ...args) => ipcRenderer.invoke(channel, ...args)
});
