/* Antigravity CLI Conversation Sync — Native Settings Modal Integration (zero deps, DOM-safe, CSP-free) */
(() => {
  'use strict';

  const BRIDGE_VERSION = '__CLI_SYNC_BRIDGE_VERSION__';
  const BINDING_NAME = '__cliSyncBridgeCall';
  const STYLE_ID = 'cli-sync-modal-style';
  const DIVIDER_ID = 'cli-sync-settings-nav-divider';
  const NAV_WRAP_ID = 'cli-sync-settings-nav-wrap';
  const NAV_BTN_ID = 'cli-sync-settings-nav-btn';
  const PANE_ID = 'cli-sync-settings-pane';
  const ATTR_OPEN = 'data-cli-sync-settings-open';
  const ATTR_RIGHT = 'data-cli-sync-right-pane';

  if (typeof document === 'undefined' || !document.documentElement) {
    return;
  }

  // Tear down any previous injection cleanly before mounting this version
  if (typeof window.__cliSyncModalCleanup === 'function') {
    try {
      window.__cliSyncModalCleanup();
    } catch {
      // Ignore cleanup errors from older revisions
    }
  }

  const I18N = {
    zh: {
      navLabel: 'CLI 同步設置',
      title: 'CLI 對話同步設置',
      subtitle: '管理 agy CLI 對話自動同步、側邊欄可讀性、過濾條件與批次操作。',
      refresh: '重新整理',
      syncNow: '立即同步',
      statSynced: '已同步總數',
      statVisible: '側邊欄顯示',
      statArchived: '已封存隱藏',
      statCli: 'CLI 來源數',
      tabGeneral: '一般與可讀性',
      tabFilters: '篩選條件',
      tabActions: '批次操作',
      tabHistory: '已同步清單',
      statusRunning: '同步服務運行中',
      statusPaused: '已暫停自動同步',
      statusStopped: '同步服務未執行',
      syncErrorPrefix: '同步失敗：',
      limitReached: '已達導入上限：還有 {n} 筆新對話等待導入。',
      limitEvicted: '已移除 {n} 筆較舊的導入對話以符合上限。',
      masterTitle: '啟用自動背景同步',
      masterDesc: '關閉後 Sidecar 維持待命，不再自動導入新 CLI 對話；已同步對話不受影響。',
      secPresets: '一鍵推薦預設（Quick Presets）',
      presetCleanTitle: '清爽零時間偏移（Standalone）',
      presetCleanDesc: '全部 CLI 歸入底部可折疊 Standalone 區，零改時間戳、不佔各專案前 6 筆名額，自動已讀並濾除 -p 腳本。',
      presetBottomTitle: '同專案置底＋還原真實時間',
      presetBottomDesc: '留在原屬專案底部，由側邊欄即時把 10y 還原為真實相對時間，自動已讀並濾除 -p 腳本。',
      presetApplyBtn: '套用此預設',
      presetApplied: '已套用預設至草稿，請點擊下方「儲存並熱套用」（或到批次操作套用至既有對話）。',
      secReadability: '側邊欄可讀性與整理',
      autoReadTitle: '導入時自動標為已讀',
      autoReadDesc: '新導入或更新的 CLI 對話不顯示未讀標記。',
      inboxResolveTitle: 'Inbox 模式自動歸入已解決',
      inboxResolveDesc: '同時寫入 resolved 時間戳，讓 CLI 對話自動摺疊於 Inbox 底部。',
      sortBottomTitle: '排序時置底於原生 App 對話下方',
      sortBottomDesc: '統一平移導入副本的時間戳，完整保留 CLI 對話間的相對順序。',
      sortYearsTitle: '置底時間位移（年）',
      sortYearsDesc: '範圍 1–25 年（預設 10 年），絕不修改來源 CLI 資料庫。',
      restoreDisplayTsTitle: '側邊欄還原真實時間顯示',
      restoreDisplayTsDesc: '搭配排序置底使用：將側邊欄的 10y 顯示還原為真實相對時間（如 5m / 2h / 3d），零改動底層排序。',
      archiveTitle: '導入後自動封存隱藏（Archived）',
      archiveDesc: '主側邊欄不顯示新導入的 CLI 對話，隨時可於 Archived Only 或 Ctrl+K 檢視。',
      secRouting: '專案歸類與標籤',
      routingTitle: '專案歸類模式',
      routingMatch: '自動匹配現有 App 專案（match）',
      routingStandalone: '全部收進底部可折疊 Standalone 區（standalone · 零時間偏移）',
      routingDedicated: '全部歸入單一指定專案（dedicated）',
      routingKeep: '保留原始 CLI 專案 ID（keep）',
      fallbackTitle: '未匹配專案時歸入 Standalone 區',
      fallbackDesc: '將未匹配的 default-cli-project 對應為 outside-of-project 避免遺失。',
      dedicatedTitle: '指定目標專案',
      pickProject: '選擇現有 App 專案…',
      tagsTitle: '導入自動標籤（逗號分隔）',
      tagsDesc: '寫入 annotations.tags（預設 cli-sync），方便區分同步來源。',
      secEngine: '同步引擎選項',
      intervalTitle: '輪詢監看間隔（秒）',
      intervalDesc: '背景 Sidecar 掃描新 CLI 對話的頻率（0.5–3600 秒，預設 3 秒）。',
      copyBrainTitle: '增量複製 brain/ 產物與日誌',
      copyBrainDesc: '同步 CLI 產生的報告、圖片與工作紀錄至 App。',
      autoTitleTitle: '自動補全無標題對話名稱',
      autoTitleDesc: '為無標題（如 -p 單次執行）對話產生 [CLI · 資料夾] 標題。',
      hotReloadTitle: '即時熱重載（免重啟 App）',
      hotReloadDesc: '即時將新對話載入側邊欄與全文搜尋索引。',
      includeActiveTitle: '包含進行中的 CLI 會話',
      includeActiveDesc: '預設關閉，跳過正被鎖定或含 -wal 的活動會話。',
      reimportDeletedTitle: '重新導入已在 App 手動刪除的對話',
      reimportDeletedDesc: '預設關閉，尊重在 App 中手動刪除的紀錄。',
      resetDefaults: '恢復預設值',
      secFilterType: '會話類型與長度過濾',
      exclNonIntTitle: '排除非互動式（-p / headless）CLI 對話',
      exclNonIntDesc: '僅保留互動式終端機對話，大幅濾除自動化腳本雜訊。',
      modeTitle: '互動模式精細過濾',
      modeAll: '不限制（全部互動模式）',
      modeInteractive: '僅互動式會話（mode = 1）',
      modeNonInteractive: '僅非互動式 -p 會話（mode = 2）',
      minStepsTitle: '最少步驟門檻（min_steps）',
      minStepsDesc: '步驟數低於此值的空白或極短對話將被略過（預設 1）。',
      maxAgeDaysTitle: '只保留最近 N 天內的對話（max_age_days）',
      maxAgeDaysDesc: '設為 0 表示不限制；設為 7 / 14 / 30 可避免過舊的 CLI 紀錄進入側邊欄。',
      maxImportedTotalTitle: '已導入總筆數上限（max_imported_total）',
      maxImportedTotalDesc: '設為 0 表示不限制；超額時僅保留最新的 N 筆。',
      secFilterRules: '專案、工作區與標題過濾規則',
      incProjTitle: '專案白名單（每行一個 ID 或名稱）',
      excProjTitle: '專案黑名單（每行一個 ID 或名稱）',
      incWsTitle: '工作區路徑白名單（每行一條 glob / 子字串）',
      excWsTitle: '工作區路徑黑名單（每行一條 glob / 子字串）',
      excRegexTitle: '標題排除正規表達式（每行一條）',
      secActions: '既有已同步對話一鍵操作',
      actApplyTitle: '立即套用目前設定至既有對話',
      actApplyDesc: '先儲存目前設定，再對所有已導入 CLI 對話一次套用已讀、封存、歸類與置底。',
      actApplyBtn: '套用至既有對話',
      actHideTitle: '一鍵隱藏全部 CLI 對話',
      actHideDesc: '標記全部已導入 CLI 對話為 Archived（不刪資料）。',
      actHideBtn: '全部隱藏（封存）',
      actShowTitle: '一鍵顯示全部 CLI 對話',
      actShowDesc: '取消封存全部已導入 CLI 對話，恢復顯示於側邊欄。',
      actShowBtn: '全部顯示',
      actReadTitle: '一鍵全部標為已讀',
      actReadDesc: '原地補寫閱讀時間戳消除未讀提示，不改動 UUID。',
      actReadBtn: '全部標已讀',
      actBottomTitle: '一鍵全部排序置底',
      actBottomDesc: '依目前設定位移年數透過安全 Hot-Replace 沉底。',
      actBottomBtn: '套用排序置底',
      actRestoreTitle: '還原原始時間戳',
      actRestoreDesc: '取消置底並還原來源 CLI 原始時間順序。',
      actRestoreBtn: '還原原始時間',
      actSyncTitle: '強制立即同步一次',
      actSyncDesc: '立即掃描同步最新 CLI 對話（即使暫停自動同步仍單次執行）。',
      actSyncBtn: '強制同步',
      actPruneTitle: '預覽並清理不符合篩選的已導入副本',
      actPruneDesc: '先預覽數字再確認：僅刪 App 克隆副本，絕不碰原 CLI 來源檔；自動保護星標/釘選/已續聊。',
      actPruneBtn: '預覽並清理不符合項目',
      actRemoveAllTitle: '清空全部已導入副本（保護重要對話）',
      actRemoveAllDesc: '先預覽數字再確認：清空由外掛導入的 App 副本（保留星標/釘選/已續聊），絕不碰原 CLI 檔且不自動重導。',
      actRemoveAllBtn: '預覽並清空全部副本',
      pruneNoneFound: '目前沒有符合清理條件的未受保護副本',
      pruneConfirmHeader: '【安全清理確認（絕不刪除原 CLI 來源檔）】',
      pruneConfirmStats: '將移除 App 克隆副本：{prune} 筆\n將保留：{keep} 筆（其中受保護跳過：{prot} 筆）\n目前 App 內已導入總數：{total} 筆',
      pruneConfirmReasons: '篩除原因明細：{reasons}',
      pruneConfirmAsk: '確定要繼續移除上述 App 克隆副本嗎？',
      lastActionTitle: '最近執行結果',
      noActionYet: '尚未執行任何批次操作。',
      searchPh: '搜尋標題、UUID、專案…',
      histAll: '全部狀態',
      histVisible: '顯示中',
      histArchived: '已封存',
      histDeleted: 'App 已刪除',
      badgeVisible: '顯示中',
      badgeArchived: '已封存',
      badgeDeleted: '已刪除',
      badgeRead: '已讀',
      badgeBottom: '已置底',
      emptyHistory: '沒有符合條件的已同步 CLI 對話。',
      untitled: '（無標題）',
      stepsUnit: '步驟',
      unsaved: '有尚未儲存的設定變更',
      discard: '放棄變更',
      saveApply: '儲存並熱套用',
      savedOk: '已儲存設定，Sidecar 將自動熱套用。',
      resetOk: '已恢復預設設定。',
      resetConfirm: '確定要將 CLI 對話同步設定恢復為預設值嗎？',
      actionRunning: '正在執行操作…',
      actionDone: '操作完成',
      actionQueued: '已交付背景 Sidecar 處理中…',
      actionFailed: '操作失敗',
      errDedicated: '選擇「指定專案」模式時，請指定目標專案 ID。',
      errRegex: '正規表達式語法錯誤：',
      errBridge: '與本機設定服務連線中斷，請確認 cli-conversation-sync 插件已啟用。',
    },
    en: {
      navLabel: 'CLI Sync',
      title: 'CLI Conversation Sync',
      subtitle: 'Configure agy CLI sync, sidebar readability, pre-import filters, and one-click batch actions.',
      refresh: 'Refresh',
      syncNow: 'Sync Now',
      statSynced: 'Total Synced',
      statVisible: 'Visible',
      statArchived: 'Archived',
      statCli: 'CLI Sources',
      tabGeneral: 'General & Readability',
      tabFilters: 'Filters',
      tabActions: 'Batch Actions',
      tabHistory: 'Synced History',
      statusRunning: 'Sidecar Running',
      statusPaused: 'Auto-Sync Paused',
      statusStopped: 'Sidecar Stopped',
      syncErrorPrefix: 'Sync failed: ',
      limitReached: 'Import limit reached: {n} new conversation(s) waiting.',
      limitEvicted: '{n} older imported conversation(s) removed to stay within the limit.',
      masterTitle: 'Enable Automatic Background Sync',
      masterDesc: 'When off, the sidecar stays idle without importing new CLI chats; existing chats stay untouched.',
      secPresets: 'Quick Presets',
      presetCleanTitle: 'Clean Zero-Shift (Standalone)',
      presetCleanDesc: 'Routes all CLI chats to the collapsible bottom Standalone section with real timestamps untouched, auto-read, and -p runs excluded.',
      presetBottomTitle: 'Project Bottom + Real Time Display',
      presetBottomDesc: 'Keeps CLI chats at the bottom of their project while restoring real relative time labels (replacing 10y), with auto-read and -p runs excluded.',
      presetApplyBtn: 'Apply Preset',
      presetApplied: 'Preset applied to draft. Click "Save & Hot-Apply" below (or apply to existing chats in Batch Actions).',
      secReadability: 'Sidebar Readability & Cleanup',
      autoReadTitle: 'Auto Mark as Read on Import',
      autoReadDesc: 'Newly imported or updated CLI chats will not trigger unread badges.',
      inboxResolveTitle: 'Auto-Resolve in Inbox Mode',
      inboxResolveDesc: 'Sets inbox_resolved_at so CLI chats collapse into Inbox Resolved.',
      sortBottomTitle: 'Sort CLI Chats Below Native App Chats',
      sortBottomDesc: 'Shifts cloned timestamps backwards while preserving exact relative order among CLI chats.',
      sortYearsTitle: 'Bottom Sort Offset (Years)',
      sortYearsDesc: 'Range 1–25 years (default 10). Source CLI databases are never modified.',
      restoreDisplayTsTitle: 'Restore Real Relative Time Labels in Sidebar',
      restoreDisplayTsDesc: 'Works with Sort to Bottom: restores 10y labels in the sidebar back to real relative ages (5m / 2h / 3d) without changing bottom order.',
      archiveTitle: 'Archive (Hide) on Import',
      archiveDesc: 'Hides newly imported CLI chats from the main sidebar; always available in Archived Only or Ctrl+K.',
      secRouting: 'Project Routing & Tags',
      routingTitle: 'Project Routing Mode',
      routingMatch: 'Match existing App project (match)',
      routingStandalone: 'Collapsible Standalone section at bottom (standalone · zero shift)',
      routingDedicated: 'Single dedicated project (dedicated)',
      routingKeep: 'Keep original CLI project ID (keep)',
      fallbackTitle: 'Fallback Unmatched CLI Sessions to Standalone',
      fallbackDesc: 'Routes unmatched default-cli-project chats to outside-of-project so they stay visible.',
      dedicatedTitle: 'Dedicated Target Project',
      pickProject: 'Pick an existing App project…',
      tagsTitle: 'Import Tags (comma-separated)',
      tagsDesc: 'Written to annotations.tags (default: cli-sync) for easy identification.',
      secEngine: 'Sync Engine Options',
      intervalTitle: 'Watch Poll Interval (seconds)',
      intervalDesc: 'How often the background sidecar scans for completed CLI chats (0.5–3600s, default 3s).',
      copyBrainTitle: 'Copy brain/ Artifacts & Logs',
      copyBrainDesc: 'Incrementally copies reports, images, and logs from CLI brain directories.',
      autoTitleTitle: 'Auto-Title Untitled CLI Sessions',
      autoTitleDesc: 'Generates readable [CLI · folder] titles for untitled sessions like -p runs.',
      hotReloadTitle: 'Live Hot-Reload (No Restart)',
      hotReloadDesc: 'Loads new and updated conversations straight into the sidebar and search index.',
      includeActiveTitle: 'Include Active CLI Sessions',
      includeActiveDesc: 'Off by default (skips locked or -wal sessions for crash-safe snapshots).',
      reimportDeletedTitle: 'Re-import Manually Deleted Conversations',
      reimportDeletedDesc: 'Off by default (respects conversations deleted inside the App).',
      resetDefaults: 'Reset Defaults',
      secFilterType: 'Session Type & Length',
      exclNonIntTitle: 'Exclude Non-Interactive (-p / headless) Sessions',
      exclNonIntDesc: 'Imports only interactive terminal chats, filtering out scripted runs.',
      modeTitle: 'Explicit Interaction Mode Filter',
      modeAll: 'Any interaction mode',
      modeInteractive: 'Interactive only (mode = 1)',
      modeNonInteractive: 'Non-interactive -p only (mode = 2)',
      minStepsTitle: 'Minimum Steps Threshold (min_steps)',
      minStepsDesc: 'Skip empty or trivial sessions with fewer than N steps (default 1).',
      maxAgeDaysTitle: 'Max Conversation Age in Days (max_age_days)',
      maxAgeDaysDesc: '0 = unlimited. Set to 7, 14, or 30 to skip older CLI sessions.',
      maxImportedTotalTitle: 'Max Total Imported Conversations (max_imported_total)',
      maxImportedTotalDesc: '0 = unlimited. Keeps only the newest N imported conversations.',
      secFilterRules: 'Project, Workspace & Title Rules',
      incProjTitle: 'Include Projects (one ID or name per line)',
      excProjTitle: 'Exclude Projects (one ID or name per line)',
      incWsTitle: 'Include Workspace Patterns (one glob/substring per line)',
      excWsTitle: 'Exclude Workspace Patterns (one glob/substring per line)',
      excRegexTitle: 'Exclude Title Regex (one pattern per line)',
      secActions: 'One-Click Actions for Existing Synced Chats',
      actApplyTitle: 'Apply Current Settings to Existing Chats',
      actApplyDesc: 'Saves current draft if needed, then applies read, archive, routing, and sort-to-bottom settings.',
      actApplyBtn: 'Apply to Existing',
      actHideTitle: 'Hide All CLI Chats (Archive)',
      actHideDesc: 'Marks all imported CLI chats as archived without deleting data.',
      actHideBtn: 'Hide All',
      actShowTitle: 'Show All CLI Chats (Unarchive)',
      actShowDesc: 'Unarchives all imported CLI chats so they reappear in the sidebar.',
      actShowBtn: 'Show All',
      actReadTitle: 'Mark All CLI Chats as Read',
      actReadDesc: 'Updates read timestamps in place without changing UUIDs.',
      actReadBtn: 'Mark All Read',
      actBottomTitle: 'Sort All Existing CLI Chats to Bottom',
      actBottomDesc: 'Applies the configured year offset via atomic Hot-Replace.',
      actBottomBtn: 'Sort to Bottom',
      actRestoreTitle: 'Restore Original Timestamps',
      actRestoreDesc: 'Reverses sort-to-bottom using source CLI timestamps.',
      actRestoreBtn: 'Restore Timestamps',
      actSyncTitle: 'Force One-Shot Sync Now',
      actSyncDesc: 'Runs a single sync pass immediately even when auto-sync is paused.',
      actSyncBtn: 'Run Sync Now',
      actPruneTitle: 'Preview & Prune Clones Not Matching Filters',
      actPruneDesc: 'Previews exact counts before removing anything. Deletes App clones only (never touches CLI source DBs) and protects pinned, starred, and diverged chats.',
      actPruneBtn: 'Preview & Prune Filtered',
      actRemoveAllTitle: 'Clear All Imported Clones (Keep Protected)',
      actRemoveAllDesc: 'Previews counts before clearing imported App clones (protects pinned, starred, and diverged chats). Source CLI files stay untouched and will not re-import.',
      actRemoveAllBtn: 'Preview & Clear All Clones',
      pruneNoneFound: 'No unprotected imported clones match removal criteria',
      pruneConfirmHeader: '[Safe Cleanup Confirmation — Original CLI files are NEVER deleted]',
      pruneConfirmStats: 'App clones to remove: {prune}\nWill keep: {keep} (protected & skipped: {prot})\nTotal currently imported in App: {total}',
      pruneConfirmReasons: 'Filter breakdown: {reasons}',
      pruneConfirmAsk: 'Proceed with removing these App clones?',
      lastActionTitle: 'Last Action Result',
      noActionYet: 'No batch action has been run yet.',
      searchPh: 'Search title, UUID, project…',
      histAll: 'All states',
      histVisible: 'Visible',
      histArchived: 'Archived',
      histDeleted: 'Deleted in App',
      badgeVisible: 'Visible',
      badgeArchived: 'Archived',
      badgeDeleted: 'Deleted',
      badgeRead: 'Read',
      badgeBottom: 'Bottom',
      emptyHistory: 'No synced CLI conversations match the current filter.',
      untitled: '(Untitled)',
      stepsUnit: 'steps',
      unsaved: 'You have unsaved changes',
      discard: 'Discard',
      saveApply: 'Save & Hot-Apply',
      savedOk: 'Saved. Running sidecar will hot-reload automatically.',
      resetOk: 'Configuration reset to defaults.',
      resetConfirm: 'Reset all CLI sync settings back to defaults?',
      actionRunning: 'Running action…',
      actionDone: 'Action completed',
      actionQueued: 'Accepted by background sidecar…',
      actionFailed: 'Action failed',
      errDedicated: 'Dedicated project ID is required when routing mode is "dedicated".',
      errRegex: 'Invalid regular expression: ',
      errBridge: 'Connection to local settings service unavailable.',
    },
  };

  function detectLang() {
    try {
      const saved = window.localStorage.getItem('cli_sync_modal_lang');
      if (saved === 'zh' || saved === 'en') return saved;
    } catch {
      // Ignore storage access errors
    }
    const nav = String((navigator && navigator.language) || '').toLowerCase();
    const docLang = String((document.documentElement && document.documentElement.lang) || '').toLowerCase();
    if (nav.startsWith('zh') || docLang.startsWith('zh')) return 'zh';
    const sample = document.querySelector('[data-testid="settings-sidebar"] h1, [data-testid="settings-sidebar"] h2');
    if (sample && /[\u4e00-\u9fff]/.test(sample.textContent || '')) return 'zh';
    return 'en';
  }

  const state = {
    disposed: false,
    lang: detectLang(),
    tab: 'general',
    tabOpen: false,
    serverConfig: null,
    draft: null,
    projects: [],
    status: null,
    summary: null,
    configError: '',
    configPath: '',
    importedItems: [],
    importedFiltered: 0,
    histQuery: '',
    histState: 'all',
    busyAction: false,
    saving: false,
    stateReqSeq: 0,
    stateLoadsInFlight: 0,
    importedReqSeq: 0,
    tsReqSeq: 0,
    inFlightTs: false,
    toastMsg: '',
    toastErr: false,
    toastTimer: null,
    renderTimer: null,
    activeDlg: null,
    activeSidebar: null,
    boundSidebarNav: null,
    scanTimer: null,
    secondaryScanTimer: null,
    rootMutationTimer: null,
    pollTimer: null,
    reqSeq: 0,
    pendingReqs: new Map(),
    tsEnabled: true,
    tsSortToBottom: false,
    tsMap: {},
    tsSyncTimer: null,
    tsTickTimer: null,
    sidebarApplyTimer: null,
    sidebarEl: null,
    sidebarObserver: null,
    applyingTimestamps: false,
  };
  const MAX_PENDING_BRIDGE_REQS = 64;

  const t = (key) => (I18N[state.lang] && I18N[state.lang][key]) || I18N.en[key] || key;

  function deepClone(v) {
    return JSON.parse(JSON.stringify(v));
  }

  function isDirty() {
    if (!state.serverConfig || !state.draft) return false;
    return JSON.stringify(state.serverConfig) !== JSON.stringify(state.draft);
  }

  function linesToList(text) {
    const out = [];
    for (const raw of String(text || '').split(/\r?\n/)) {
      const s = raw.trim();
      if (s && !out.includes(s)) out.push(s);
    }
    return out;
  }

  function commaToList(text) {
    const out = [];
    for (const raw of String(text || '').split(',')) {
      const s = raw.trim();
      if (s && !out.includes(s)) out.push(s);
    }
    return out;
  }

  function validateRegexes(patterns) {
    for (const pat of patterns || []) {
      try {
        new RegExp(pat);
      } catch (err) {
        return `${pat} (${err.message})`;
      }
    }
    return '';
  }

  // ---------- CDP Bridge RPC ----------
  window.__cliSyncBridgeReply = (reply) => {
    if (!reply || typeof reply !== 'object') return;
    const id = String(reply.id || '');
    const entry = state.pendingReqs.get(id);
    if (!entry) return;
    state.pendingReqs.delete(id);
    if (entry.timer) clearTimeout(entry.timer);
    entry.resolve(reply);
  };

  function bridgeCall(method, payload = {}, timeoutMs = 20000) {
    return new Promise((resolve) => {
      if (state.disposed) {
        resolve({ ok: false, status: 499, data: { ok: false, error: 'Disposed' } });
        return;
      }
      const fn = window[BINDING_NAME];
      if (typeof fn !== 'function') {
        resolve({ ok: false, status: 503, data: { ok: false, error: t('errBridge') } });
        return;
      }
      if (state.pendingReqs.size >= MAX_PENDING_BRIDGE_REQS) {
        resolve({ ok: false, status: 429, data: { ok: false, error: 'Too many pending bridge requests' } });
        return;
      }
      const id = `r${++state.reqSeq}_${Date.now()}`;
      const timer = setTimeout(() => {
        state.pendingReqs.delete(id);
        resolve({ ok: false, status: 504, data: { ok: false, error: 'Bridge timeout' } });
      }, timeoutMs);
      state.pendingReqs.set(id, { resolve, timer });
      try {
        fn(JSON.stringify({ id, method, payload }));
      } catch (err) {
        clearTimeout(timer);
        state.pendingReqs.delete(id);
        resolve({ ok: false, status: 500, data: { ok: false, error: String(err && err.message ? err.message : err) } });
      }
    });
  }

  // ---------- Styles (scoped exclusively to cli-sync-* selectors) ----------
  const MODAL_CSS = `
#${DIVIDER_ID} {
  margin: 6px 16px 6px 16px;
  border-top: 1px solid var(--sidebar-border, var(--border, rgba(128, 128, 128, 0.14)));
}
#${NAV_WRAP_ID} {
  margin: 0 8px;
}
#${NAV_BTN_ID} {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  padding: 4px 8px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: var(--foreground, inherit);
  font-family: inherit;
  font-size: 14px;
  line-height: 20px;
  font-weight: 400;
  text-align: left;
  cursor: pointer;
  outline: none;
  user-select: none;
  transition: background-color 120ms ease, color 120ms ease;
}
#${NAV_BTN_ID}:hover {
  background-color: var(--sidebar-muted, var(--muted, rgba(128, 128, 128, 0.10)));
}
#${NAV_BTN_ID}:focus-visible {
  outline: 2px solid var(--primary, #2563eb);
  outline-offset: -2px;
}
#${NAV_BTN_ID} .cs-nav-left {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}
#${NAV_BTN_ID} .cs-nav-label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
#${NAV_BTN_ID} .cs-nav-ver {
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 11px;
  color: var(--muted-foreground, #888);
  flex-shrink: 0;
}
[${ATTR_OPEN}="1"] #${NAV_BTN_ID} {
  background-color: var(--sidebar-secondary, var(--secondary, rgba(128, 128, 128, 0.16))) !important;
  color: var(--foreground, inherit) !important;
  font-weight: 500 !important;
}
[${ATTR_OPEN}="1"] [data-testid="settings-sidebar"] button:not(#${NAV_BTN_ID}):not(:hover) {
  background-color: transparent !important;
  font-weight: 400 !important;
}
[${ATTR_OPEN}="1"] [${ATTR_RIGHT}="1"] > :not(#${PANE_ID}):not(button):not([data-testid*="close"]) {
  display: none !important;
}
#${PANE_ID} {
  display: none;
  box-sizing: border-box;
  width: 100%;
  height: 100%;
  overflow-y: auto;
  padding: 32px 24px 88px 24px;
  background: transparent;
  color: var(--foreground, inherit);
  font-family: var(--font-sans, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif);
  font-size: 13.5px;
  line-height: 1.48;
  -webkit-font-smoothing: antialiased;
}
[${ATTR_OPEN}="1"] #${PANE_ID} {
  display: block;
}
#${PANE_ID} *, #${PANE_ID} *::before, #${PANE_ID} *::after {
  box-sizing: border-box;
}
#${PANE_ID} .cs-wrap {
  width: 100%;
  max-width: 640px;
  margin: 0 auto;
}
#${PANE_ID} .cs-hdr {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 16px;
}
#${PANE_ID} .cs-title {
  margin: 0;
  font-size: 18px;
  line-height: 26px;
  font-weight: 600;
  letter-spacing: -0.015em;
}
#${PANE_ID} .cs-sub {
  margin: 3px 0 0;
  font-size: 12.5px;
  color: var(--muted-foreground, #71717a);
}
#${PANE_ID} .cs-hdr-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
#${PANE_ID} .cs-badges {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-top: 6px;
}
#${PANE_ID} .cs-badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 550;
  background: var(--secondary, rgba(128, 128, 128, 0.12));
  color: var(--secondary-foreground, var(--foreground, inherit));
}
#${PANE_ID} .cs-badge-ok {
  background: rgba(16, 185, 129, 0.14);
  color: var(--success, #10b981);
}
#${PANE_ID} .cs-badge-warn {
  background: rgba(217, 119, 6, 0.15);
  color: var(--warning, #d97706);
}
#${PANE_ID} .cs-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}
#${PANE_ID} .cs-alert {
  padding: 9px 12px;
  margin-bottom: 12px;
  border-radius: 8px;
  font-size: 12.5px;
  background: rgba(220, 38, 38, 0.12);
  color: var(--error, #dc2626);
  border: 1px solid rgba(220, 38, 38, 0.25);
  overflow-wrap: anywhere;
}
#${PANE_ID} .cs-alert.warn {
  background: rgba(217, 119, 6, 0.12);
  color: var(--warning, #d97706);
  border-color: rgba(217, 119, 6, 0.25);
}
#${PANE_ID} .cs-stats {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
  margin-bottom: 14px;
}
#${PANE_ID} .cs-stat {
  background: var(--card, var(--muted, rgba(128, 128, 128, 0.05)));
  border: 1px solid var(--card-border, var(--border, rgba(128, 128, 128, 0.14)));
  border-radius: 9px;
  padding: 9px 11px;
}
#${PANE_ID} .cs-stat-val {
  font-size: 16px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}
#${PANE_ID} .cs-stat-lbl {
  font-size: 11px;
  color: var(--muted-foreground, #71717a);
  margin-top: 2px;
}
#${PANE_ID} .cs-tabs {
  display: flex;
  gap: 4px;
  border-bottom: 1px solid var(--border, rgba(128, 128, 128, 0.14));
  margin-bottom: 14px;
  overflow-x: auto;
}
#${PANE_ID} .cs-tab {
  appearance: none;
  border: none;
  border-bottom: 2px solid transparent;
  background: transparent;
  color: var(--muted-foreground, #71717a);
  font-family: inherit;
  font-size: 13px;
  font-weight: 500;
  padding: 8px 10px 9px;
  cursor: pointer;
  white-space: nowrap;
}
#${PANE_ID} .cs-tab:hover {
  color: var(--foreground, inherit);
}
#${PANE_ID} .cs-tab.active {
  color: var(--primary, #2563eb);
  border-bottom-color: var(--primary, #2563eb);
  font-weight: 600;
}
#${PANE_ID} .cs-card {
  background: var(--card, var(--muted, rgba(128, 128, 128, 0.04)));
  border: 1px solid var(--card-border, var(--border, rgba(128, 128, 128, 0.14)));
  border-radius: 12px;
  padding: 14px 16px;
  margin-bottom: 12px;
}
#${PANE_ID} .cs-card-title {
  margin: 0 0 10px;
  font-size: 13.5px;
  font-weight: 600;
}
#${PANE_ID} .cs-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 9px 0;
  border-top: 1px solid var(--border, rgba(128, 128, 128, 0.10));
}
#${PANE_ID} .cs-row:first-child,
#${PANE_ID} .cs-col:first-child {
  border-top: none;
  padding-top: 2px;
}
#${PANE_ID} .cs-row-sub {
  padding-left: 12px;
  margin-left: 3px;
  border-left: 2px solid var(--border, rgba(128, 128, 128, 0.18));
}
#${PANE_ID} .cs-col {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 9px 0;
  border-top: 1px solid var(--border, rgba(128, 128, 128, 0.10));
}
#${PANE_ID} .cs-meta {
  min-width: 0;
  flex: 1 1 auto;
}
#${PANE_ID} .cs-lbl {
  font-size: 13px;
  font-weight: 500;
  display: block;
}
#${PANE_ID} .cs-desc {
  font-size: 12px;
  color: var(--muted-foreground, #71717a);
  margin-top: 2px;
}
#${PANE_ID} .cs-switch {
  position: relative;
  display: inline-flex;
  align-items: center;
  cursor: pointer;
  flex-shrink: 0;
}
#${PANE_ID} .cs-switch input {
  position: absolute;
  opacity: 0;
  width: 1px;
  height: 1px;
}
#${PANE_ID} .cs-track {
  width: 36px;
  height: 20px;
  border-radius: 999px;
  background: rgba(128, 128, 128, 0.32);
  position: relative;
  transition: background-color 140ms ease;
}
#${PANE_ID} .cs-track::after {
  content: "";
  position: absolute;
  top: 2px;
  left: 2px;
  width: 16px;
  height: 16px;
  border-radius: 50%;
  background: #ffffff;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.25);
  transition: transform 140ms ease;
}
#${PANE_ID} .cs-switch input:checked + .cs-track {
  background: var(--primary, #2563eb);
}
#${PANE_ID} .cs-switch input:checked + .cs-track::after {
  transform: translateX(16px);
}
#${PANE_ID} .cs-input,
#${PANE_ID} .cs-select,
#${PANE_ID} .cs-textarea {
  font-family: inherit;
  font-size: 12.5px;
  color: var(--foreground, inherit);
  background: var(--background, transparent);
  border: 1px solid var(--border, rgba(128, 128, 128, 0.22));
  border-radius: 7px;
  padding: 6px 9px;
  width: 100%;
  min-width: 0;
}
#${PANE_ID} .cs-num {
  width: 84px;
  text-align: right;
  font-variant-numeric: tabular-nums;
  flex-shrink: 0;
}
#${PANE_ID} .cs-textarea {
  resize: vertical;
  min-height: 62px;
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 12px;
}
#${PANE_ID} .cs-split {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
#${PANE_ID} .cs-split > * {
  flex: 1 1 180px;
}
#${PANE_ID} .cs-btn {
  appearance: none;
  border: 1px solid var(--border, rgba(128, 128, 128, 0.22));
  border-radius: 7px;
  background: var(--secondary, rgba(128, 128, 128, 0.10));
  color: var(--foreground, inherit);
  font-family: inherit;
  font-size: 12.5px;
  font-weight: 500;
  padding: 5px 11px;
  cursor: pointer;
  white-space: nowrap;
}
#${PANE_ID} .cs-btn:hover:not(:disabled) {
  background: var(--muted, rgba(128, 128, 128, 0.18));
}
#${PANE_ID} .cs-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
#${PANE_ID} .cs-btn-primary {
  background: var(--primary, #2563eb);
  border-color: var(--primary, #2563eb);
  color: var(--primary-foreground, #ffffff);
}
#${PANE_ID} .cs-btn-primary:hover:not(:disabled) {
  filter: brightness(1.06);
  background: var(--primary, #2563eb);
}
#${PANE_ID} .cs-btn-danger {
  background: transparent;
  border-color: rgba(220, 38, 38, 0.35);
  color: var(--error, #dc2626);
}
#${PANE_ID} .cs-action-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}
#${PANE_ID} .cs-action-card {
  border: 1px solid var(--border, rgba(128, 128, 128, 0.16));
  border-radius: 10px;
  padding: 11px 12px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  align-items: flex-start;
  background: var(--background, transparent);
}
#${PANE_ID} .cs-action-card.cs-wide {
  grid-column: 1 / -1;
  border-color: var(--primary, #2563eb);
}
#${PANE_ID} .cs-action-card.cs-danger {
  border-color: rgba(220, 38, 38, 0.35);
}
#${PANE_ID} .cs-preset-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}
#${PANE_ID} .cs-preset-card {
  border: 1px solid var(--border, rgba(128, 128, 128, 0.16));
  border-radius: 10px;
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  align-items: flex-start;
  background: var(--background, transparent);
}
#${PANE_ID} .cs-action-desc {
  font-size: 12px;
  color: var(--muted-foreground, #71717a);
  flex: 1 1 auto;
}
#${PANE_ID} .cs-box {
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 11.5px;
  white-space: pre-wrap;
  word-break: break-word;
  padding: 9px 11px;
  border-radius: 8px;
  background: var(--background, transparent);
  border: 1px solid var(--border, rgba(128, 128, 128, 0.14));
  color: var(--muted-foreground, #71717a);
}
#${PANE_ID} .cs-hist-row {
  padding: 9px 2px;
  border-top: 1px solid var(--border, rgba(128, 128, 128, 0.10));
}
#${PANE_ID} .cs-hist-row:first-child {
  border-top: none;
}
#${PANE_ID} .cs-hist-title {
  font-size: 13px;
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
#${PANE_ID} .cs-hist-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-top: 4px;
  font-size: 11.5px;
  color: var(--muted-foreground, #71717a);
}
#${PANE_ID} .cs-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--border, rgba(128, 128, 128, 0.12));
}
#${PANE_ID} .cs-mono {
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 11px;
  color: var(--muted-foreground, #71717a);
  word-break: break-all;
}
#${PANE_ID} .cs-savebar {
  position: sticky;
  bottom: 12px;
  margin-top: 14px;
  padding: 10px 14px;
  border-radius: 10px;
  background: var(--card, var(--background, #ffffff));
  border: 1px solid var(--primary, #2563eb);
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.18);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
#${PANE_ID} .cs-toast {
  margin-bottom: 12px;
  padding: 8px 12px;
  border-radius: 8px;
  font-size: 12.5px;
  background: var(--foreground, #18181b);
  color: var(--background, #ffffff);
}
#${PANE_ID} .cs-toast.err {
  background: var(--error, #dc2626);
  color: #ffffff;
}
@media (max-width: 640px) {
  #${PANE_ID} .cs-stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  #${PANE_ID} .cs-action-grid, #${PANE_ID} .cs-preset-grid { grid-template-columns: 1fr; }
}
`;

  function ensureStyle() {
    let style = document.getElementById(STYLE_ID);
    if (!style) {
      style = document.createElement('style');
      style.id = STYLE_ID;
      style.textContent = MODAL_CSS;
      (document.head || document.documentElement).appendChild(style);
    }
  }

  function createSvgTerminalIcon() {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('width', '13');
    svg.setAttribute('height', '13');
    svg.setAttribute('viewBox', '0 0 16 16');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '1.6');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.setAttribute('aria-hidden', 'true');
    svg.style.opacity = '0.85';
    svg.style.flexShrink = '0';

    const poly = document.createElementNS(ns, 'polyline');
    poly.setAttribute('points', '2.5 5 6.5 8 2.5 11');
    svg.appendChild(poly);

    const line = document.createElementNS(ns, 'line');
    line.setAttribute('x1', '8');
    line.setAttribute('y1', '11');
    line.setAttribute('x2', '13.5');
    line.setAttribute('y2', '11');
    svg.appendChild(line);
    return svg;
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function showToast(msg, isErr = false) {
    state.toastMsg = String(msg || '');
    state.toastErr = Boolean(isErr);
    if (state.toastTimer) clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => {
      state.toastMsg = '';
      renderPaneSoon();
    }, isErr ? 5000 : 3200);
    renderPaneSoon();
  }

  // Only the toast; for the time in which the pane itself must stay as it is.
  function placeToast() {
    const wrap = document.querySelector(`#${PANE_ID} .cs-wrap`);
    if (!wrap) return;
    const old = wrap.querySelector('.cs-toast');
    if (old) old.remove();
    if (state.toastMsg) {
      const toast = el('div', state.toastErr ? 'cs-toast err' : 'cs-toast', state.toastMsg);
      wrap.insertBefore(toast, wrap.children[1] || null);
    }
  }

  // For every render the user did not ask for: it waits until no field is being edited.
  // Two free checks in a row, so that a click that ends the editing still finds its button.
  function renderPaneSoon() {
    if (state.disposed) return;
    if (!isEditingInPane()) {
      renderPane();
      return;
    }
    placeToast();
    if (state.renderTimer) return;
    let free = 0;
    const check = () => {
      free = isEditingInPane() ? 0 : free + 1;
      if (free >= 2) {
        state.renderTimer = null;
        renderPane();
      } else {
        state.renderTimer = setTimeout(check, 250);
      }
    };
    state.renderTimer = setTimeout(check, 250);
  }

  // The fields on screen write into the draft they were rendered for. While one is being
  // edited that object has to stay, or the typed value would go nowhere.
  function adoptDraft(config) {
    const next = deepClone(config);
    const cur = state.draft;
    if (cur && next && isEditingInPane()) {
      if (cur.filters && next.filters) next.filters = Object.assign(cur.filters, next.filters);
      Object.assign(cur, next);
    } else {
      state.draft = next;
    }
  }

  // ---------- Data Loading & Actions ----------
  // Rendering rebuilds the pane, so a background poll waits while a field is being edited:
  // its text only reaches the draft with the `change` event and would be lost.
  function isEditingInPane() {
    const el = document.activeElement;
    return Boolean(
      el &&
        el.matches &&
        el.matches('input, textarea, select') &&
        el.type !== 'checkbox' &&
        el.closest(`#${PANE_ID}`)
    );
  }

  // A reply is applied only when it is still the latest request and no save/reset
  // completed after it was sent (both advance `stateReqSeq`); anything older would roll
  // the form back. Background polls (`fromPoll`) never stack on a pending request and
  // never replace the last good state with an error banner.
  async function loadState(preserveDraft = true, fromPoll = false) {
    if (state.disposed || (fromPoll && (state.stateLoadsInFlight > 0 || isEditingInPane()))) return;
    const reqSeq = ++state.stateReqSeq;
    state.stateLoadsInFlight += 1;
    try {
      const reply = await bridgeCall('get_state', {});
      if (state.disposed || reqSeq !== state.stateReqSeq || (fromPoll && isEditingInPane())) return;
      if (!reply || !reply.ok || !reply.data) {
        if (!fromPoll) {
          state.configError = (reply && reply.data && reply.data.error) || t('errBridge');
          renderPaneSoon();
        }
        return;
      }
      const data = reply.data;
      const hadDirty = preserveDraft && isDirty();
      state.projects = Array.isArray(data.projects) ? data.projects : [];
      state.status = data.status || null;
      state.summary = data.summary || null;
      state.configPath = data.config_path || '';
      state.configError =
        data.config_parse_error ||
        (data.status && data.status.raw && data.status.raw.config_error) ||
        '';
      state.serverConfig = deepClone(data.config);
      if (!hadDirty || !state.draft) {
        adoptDraft(data.config);
      }
      renderNavLabel();
      renderPaneSoon();
    } finally {
      state.stateLoadsInFlight -= 1;
    }
  }

  async function loadImported(fromSearch = false) {
    if (state.disposed) return;
    const reqSeq = ++state.importedReqSeq;
    const reply = await bridgeCall('get_imported', {
      query: state.histQuery,
      state: state.histState === 'all' ? '' : state.histState,
      limit: 120,
      offset: 0,
    });
    if (state.disposed || reqSeq !== state.importedReqSeq || !reply || !reply.ok || !reply.data) return;
    state.importedItems = Array.isArray(reply.data.items) ? reply.data.items : [];
    state.importedFiltered = Number(reply.data.filtered || 0);
    if (reply.data.counts) {
      state.summary = Object.assign({}, state.summary || {}, reply.data.counts);
    }
    if (fromSearch) renderPane();
    else renderPaneSoon();
  }

  // Save, reset and batch actions exclude each other: `saving` covers a save/reset in
  // flight, `busyAction` a batch action. Only an action that already holds
  // `busyAction` may save (its implicit "save the form first" step).
  async function saveConfig(allowDuringAction = false) {
    if (!state.draft || state.saving || (!allowDuringAction && state.busyAction)) return false;
    if (state.draft.project_routing === 'dedicated' && !String(state.draft.dedicated_project_id || '').trim()) {
      showToast(t('errDedicated'), true);
      return false;
    }
    const rxErr = validateRegexes(state.draft.filters && state.draft.filters.exclude_title_regex);
    if (rxErr) {
      showToast(t('errRegex') + rxErr, true);
      return false;
    }
    state.saving = true;
    try {
      const reply = await bridgeCall('save_config', state.draft);
      if (state.disposed) return false;
      if (!reply || !reply.ok || !reply.data || !reply.data.ok) {
        showToast((reply && reply.data && reply.data.error) || t('actionFailed'), true);
        return false;
      }
      state.stateReqSeq += 1; // discard state snapshots requested before this save
      state.serverConfig = deepClone(reply.data.config);
      adoptDraft(reply.data.config);
      state.configError = '';
      showToast(t('savedOk'), false);
      refreshDisplayTimestamps();
      return true;
    } finally {
      state.saving = false;
      // The toast above rendered the Save button while `saving` was still set.
      if (!state.disposed) renderPaneSoon();
    }
  }

  async function resetConfig() {
    if (state.saving || state.busyAction) return;
    if (!window.confirm(t('resetConfirm'))) return;
    state.saving = true;
    try {
      const reply = await bridgeCall('reset_config', {});
      if (state.disposed) return;
      if (!reply || !reply.ok || !reply.data || !reply.data.ok) {
        showToast((reply && reply.data && reply.data.error) || t('actionFailed'), true);
        return;
      }
      state.stateReqSeq += 1; // discard state snapshots requested before this reset
      state.serverConfig = deepClone(reply.data.config);
      adoptDraft(reply.data.config);
      state.configError = '';
      showToast(t('resetOk'), false);
      refreshDisplayTimestamps();
    } finally {
      state.saving = false;
      if (!state.disposed) renderPaneSoon();
    }
  }

  function applyQuickPreset(presetName) {
    if (!state.draft) return;
    if (!state.draft.filters) state.draft.filters = {};
    if (presetName === 'clean_standalone') {
      state.draft.project_routing = 'standalone';
      state.draft.sort_to_bottom = false;
      state.draft.auto_mark_read = true;
      state.draft.filters.exclude_non_interactive = true;
      if (
        Array.isArray(state.draft.filters.interaction_modes) &&
        state.draft.filters.interaction_modes.length === 1 &&
        state.draft.filters.interaction_modes[0] === 2
      ) {
        state.draft.filters.interaction_modes = [];
      }
    } else if (presetName === 'project_bottom') {
      state.draft.project_routing = 'match';
      state.draft.sort_to_bottom = true;
      state.draft.restore_display_timestamps = true;
      state.draft.auto_mark_read = true;
      state.draft.filters.exclude_non_interactive = true;
      if (
        Array.isArray(state.draft.filters.interaction_modes) &&
        state.draft.filters.interaction_modes.length === 1 &&
        state.draft.filters.interaction_modes[0] === 2
      ) {
        state.draft.filters.interaction_modes = [];
      }
    }
    showToast(t('presetApplied'), false);
  }

  // Runs one action request and reports its outcome. The caller holds `busyAction`
  // and refreshes afterwards.
  async function _executeActionLocked(action, extraParams = {}) {
    showToast(t('actionRunning'), false);

    const params = Object.assign({}, extraParams);
    if (action === 'apply_sort_to_bottom' && params.sort_to_bottom === undefined) {
      params.sort_to_bottom = true;
    }
    if (action === 'apply_existing' && params.sync_archive === undefined) {
      params.sync_archive = true;
    }
    if (state.draft) {
      if (action === 'apply_sort_to_bottom' || action === 'apply_existing') {
        params.sort_to_bottom_years = state.draft.sort_to_bottom_years;
      }
      if (action === 'mark_imported_read' || action === 'apply_existing') {
        params.inbox_auto_resolve = Boolean(state.draft.inbox_auto_resolve);
      }
      if (action === 'apply_existing') {
        params.sort_to_bottom = Boolean(state.draft.sort_to_bottom);
      }
    }

    // Longer than the server may take: waiting for the daemon, then up to 180 s for a direct sync
    const reply = await bridgeCall('dispatch_action', { action, params }, 200000);
    if (state.disposed) return;
    if (!reply || !reply.ok || !reply.data || !reply.data.ok) {
      const msg =
        (reply && reply.data && (reply.data.error || (reply.data.result && reply.data.result.message))) ||
        t('actionFailed');
      showToast(`${t('actionFailed')}: ${msg}`, true);
    } else if (reply.data.pending) {
      showToast(t('actionQueued'), false);
    } else {
      const detail =
        (reply.data.result && reply.data.result.message) || reply.data.message || action;
      showToast(`${t('actionDone')}: ${detail}`, false);
    }
  }

  async function runTwoStepPrune(removeAll) {
    if (state.busyAction || state.saving) return;
    state.busyAction = true;
    renderPane();
    let executed = false;
    try {
      if (!removeAll && isDirty()) {
        const ok = await saveConfig(true);
        if (!ok) return;
      }
      const reply = await bridgeCall(
        'dispatch_action',
        {
          action: 'preview_prune',
          params: removeAll ? { remove_all: true } : {},
        },
        20000
      );
      if (state.disposed) return;
      if (!reply || !reply.ok || !reply.data || !reply.data.ok || !reply.data.result || !reply.data.result.stats) {
        const msg =
          (reply && reply.data && (reply.data.error || (reply.data.result && reply.data.result.message))) ||
          t('actionFailed');
        showToast(`${t('actionFailed')}: ${msg}`, true);
        return;
      }
      const previewStats = reply.data.result.stats;

      const wouldPrune = Number(previewStats.would_prune || 0);
      const wouldKeep = Number(previewStats.would_keep || 0);
      const prot = Number(previewStats.protected || 0);
      const total = Number(previewStats.total_alive || 0);
      if (wouldPrune <= 0) {
        showToast(`${t('pruneNoneFound')} (${wouldKeep} / ${total}, protected=${prot}).`, false);
        return;
      }

      const reasonPairs = Object.entries(previewStats.reasons || {})
        .map(([k, v]) => `${k}: ${v}`)
        .join(', ');
      const lines = [
        t('pruneConfirmHeader'),
        '',
        t('pruneConfirmStats')
          .replace('{prune}', String(wouldPrune))
          .replace('{keep}', String(wouldKeep))
          .replace('{prot}', String(prot))
          .replace('{total}', String(total)),
      ];
      if (reasonPairs) {
        lines.push(t('pruneConfirmReasons').replace('{reasons}', reasonPairs));
      }
      lines.push('', t('pruneConfirmAsk'));
      if (!window.confirm(lines.join('\n'))) {
        return;
      }

      executed = true;
      await _executeActionLocked(removeAll ? 'remove_imported' : 'prune_filtered', {});
    } finally {
      state.busyAction = false;
      if (!state.disposed) {
        if (executed) {
          await loadState(true);
          await loadImported();
          refreshDisplayTimestamps();
        } else {
          renderPaneSoon();
        }
      }
    }
  }

  async function runAction(action, extraParams = {}) {
    if (state.busyAction || state.saving) return;
    state.busyAction = true;
    try {
      if (action === 'apply_existing' && isDirty()) {
        const ok = await saveConfig(true);
        if (!ok) return;
      }
      await _executeActionLocked(action, extraParams);
    } finally {
      state.busyAction = false;
      if (!state.disposed) {
        await loadState(true);
        await loadImported();
        refreshDisplayTimestamps();
      }
    }
  }

  // ---------- Form Builders ----------
  function makeSwitchRow(title, desc, checked, onChange, isSub = false) {
    const row = el('div', isSub ? 'cs-row cs-row-sub' : 'cs-row');
    const meta = el('div', 'cs-meta');
    meta.appendChild(el('span', 'cs-lbl', title));
    if (desc) meta.appendChild(el('div', 'cs-desc', desc));
    row.appendChild(meta);

    const label = el('label', 'cs-switch');
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.checked = Boolean(checked);
    input.addEventListener('change', () => onChange(Boolean(input.checked)));
    label.appendChild(input);
    label.appendChild(el('span', 'cs-track'));
    row.appendChild(label);
    return row;
  }

  function makeNumberRow(title, desc, value, min, max, step, onChange, isSub = false) {
    const row = el('div', isSub ? 'cs-row cs-row-sub' : 'cs-row');
    const meta = el('div', 'cs-meta');
    meta.appendChild(el('span', 'cs-lbl', title));
    if (desc) meta.appendChild(el('div', 'cs-desc', desc));
    row.appendChild(meta);

    const input = el('input', 'cs-input cs-num');
    input.type = 'number';
    input.min = String(min);
    input.max = String(max);
    input.step = String(step);
    input.value = String(value);
    input.addEventListener('change', () => {
      const parsed = Number(input.value);
      if (Number.isFinite(parsed)) {
        const clamped = Math.min(max, Math.max(min, parsed));
        onChange(clamped);
      }
    });
    row.appendChild(input);
    return row;
  }

  function makeTextareaCol(title, values, placeholder, onChange) {
    const col = el('div', 'cs-col');
    col.appendChild(el('label', 'cs-lbl', title));
    const ta = el('textarea', 'cs-textarea');
    ta.rows = 3;
    ta.placeholder = placeholder;
    ta.value = (values || []).join('\n');
    ta.addEventListener('change', () => onChange(linesToList(ta.value)));
    col.appendChild(ta);
    return col;
  }

  function renderNavLabel() {
    const btn = document.getElementById(NAV_BTN_ID);
    if (!btn) return;
    const lbl = btn.querySelector('.cs-nav-label');
    const ver = btn.querySelector('.cs-nav-ver');
    if (lbl) lbl.textContent = t('navLabel');
    if (ver) ver.textContent = `v${BRIDGE_VERSION}`;
  }

  // Sync problems the daemon reports in its status file. All fields are optional: an older
  // daemon, or a value of the wrong type, yields no notice.
  function describeSyncProblems(raw) {
    const stats = (raw && raw.last_sync_stats) || {};
    const count = (v) => (Number.isInteger(v) && v > 0 ? v : 0);
    const skipped = count(stats.skipped_cap);
    const evicted = count(stats.evicted);
    const limit = [];
    if (skipped) limit.push(t('limitReached').replace('{n}', String(skipped)));
    if (evicted) limit.push(t('limitEvicted').replace('{n}', String(evicted)));
    const err = raw && typeof raw.sync_error === 'string' ? raw.sync_error.trim() : '';
    return { error: err ? t('syncErrorPrefix') + err : '', limit: limit.join(' ') };
  }

  function renderPane() {
    if (state.renderTimer) {
      clearTimeout(state.renderTimer);
      state.renderTimer = null;
    }
    const pane = document.getElementById(PANE_ID);
    if (!pane || !state.tabOpen) return;
    const prevScroll = pane.scrollTop;
    pane.textContent = '';

    const wrap = el('div', 'cs-wrap');

    // Header
    const hdr = el('div', 'cs-hdr');
    const hdrLeft = el('div');
    hdrLeft.appendChild(el('h2', 'cs-title', t('title')));
    hdrLeft.appendChild(el('p', 'cs-sub', t('subtitle')));

    const badges = el('div', 'cs-badges');
    const st = state.status || {};
    const statusBadge = el('span', 'cs-badge');
    statusBadge.appendChild(el('span', 'cs-dot'));
    if (st.running && state.serverConfig && state.serverConfig.enabled === false) {
      statusBadge.classList.add('cs-badge-warn');
      statusBadge.appendChild(document.createTextNode(t('statusPaused')));
    } else if (st.running) {
      statusBadge.classList.add('cs-badge-ok');
      statusBadge.appendChild(document.createTextNode(t('statusRunning')));
    } else {
      statusBadge.appendChild(document.createTextNode(t('statusStopped')));
    }
    badges.appendChild(statusBadge);
    if (st.raw && st.raw.has_ls_env) {
      badges.appendChild(el('span', 'cs-badge', 'Live Hot-Reload'));
    }
    hdrLeft.appendChild(badges);
    hdr.appendChild(hdrLeft);

    const hdrActions = el('div', 'cs-hdr-actions');
    const langBtn = el('button', 'cs-btn', state.lang === 'zh' ? 'EN' : '繁中');
    langBtn.type = 'button';
    langBtn.addEventListener('click', () => {
      state.lang = state.lang === 'zh' ? 'en' : 'zh';
      try {
        window.localStorage.setItem('cli_sync_modal_lang', state.lang);
      } catch {
        // Ignore
      }
      renderNavLabel();
      renderPane();
    });
    hdrActions.appendChild(langBtn);

    const refBtn = el('button', 'cs-btn', t('refresh'));
    refBtn.type = 'button';
    refBtn.addEventListener('click', () => {
      loadState(true);
      loadImported();
    });
    hdrActions.appendChild(refBtn);

    const syncBtn = el('button', 'cs-btn cs-btn-primary', t('syncNow'));
    syncBtn.type = 'button';
    syncBtn.disabled = state.busyAction;
    syncBtn.addEventListener('click', () => runAction('sync_now', { force: true }));
    hdrActions.appendChild(syncBtn);
    hdr.appendChild(hdrActions);
    wrap.appendChild(hdr);

    if (state.toastMsg) {
      wrap.appendChild(el('div', state.toastErr ? 'cs-toast err' : 'cs-toast', state.toastMsg));
    }
    if (state.configError) {
      wrap.appendChild(el('div', 'cs-alert', state.configError));
    }
    const problems = describeSyncProblems(st.raw);
    if (problems.error) wrap.appendChild(el('div', 'cs-alert', problems.error));
    if (problems.limit) wrap.appendChild(el('div', 'cs-alert warn', problems.limit));

    // Stats strip
    const sum = state.summary || {};
    const stats = el('div', 'cs-stats');
    for (const [val, lbl] of [
      [sum.total_synced ?? '-', t('statSynced')],
      [sum.active_in_app ?? '-', t('statVisible')],
      [sum.archived ?? '-', t('statArchived')],
      [sum.cli_source_dbs ?? '-', t('statCli')],
    ]) {
      const card = el('div', 'cs-stat');
      card.appendChild(el('div', 'cs-stat-val', String(val)));
      card.appendChild(el('div', 'cs-stat-lbl', lbl));
      stats.appendChild(card);
    }
    wrap.appendChild(stats);

    // Tabs
    const tabs = el('div', 'cs-tabs');
    for (const [key, lbl] of [
      ['general', t('tabGeneral')],
      ['filters', t('tabFilters')],
      ['actions', t('tabActions')],
      ['history', `${t('tabHistory')} (${sum.total_synced ?? 0})`],
    ]) {
      const tb = el('button', state.tab === key ? 'cs-tab active' : 'cs-tab', lbl);
      tb.type = 'button';
      tb.addEventListener('click', () => {
        state.tab = key;
        if (key === 'history') loadImported();
        renderPane();
      });
      tabs.appendChild(tb);
    }
    wrap.appendChild(tabs);

    const cfg = state.draft;
    if (!cfg) {
      wrap.appendChild(el('div', 'cs-card', 'Loading…'));
      pane.appendChild(wrap);
      return;
    }

    if (state.tab === 'general') {
      const cMaster = el('div', 'cs-card');
      cMaster.appendChild(
        makeSwitchRow(t('masterTitle'), t('masterDesc'), cfg.enabled, (v) => {
          cfg.enabled = v;
          renderPane();
        })
      );
      wrap.appendChild(cMaster);

      const cPresets = el('div', 'cs-card');
      cPresets.appendChild(el('h3', 'cs-card-title', t('secPresets')));
      const pGrid = el('div', 'cs-preset-grid');
      for (const [presetKey, pTitle, pDesc] of [
        ['clean_standalone', t('presetCleanTitle'), t('presetCleanDesc')],
        ['project_bottom', t('presetBottomTitle'), t('presetBottomDesc')],
      ]) {
        const pCard = el('div', 'cs-preset-card');
        pCard.appendChild(el('span', 'cs-lbl', pTitle));
        pCard.appendChild(el('div', 'cs-action-desc', pDesc));
        const pBtn = el('button', 'cs-btn', t('presetApplyBtn'));
        pBtn.type = 'button';
        pBtn.addEventListener('click', () => applyQuickPreset(presetKey));
        pCard.appendChild(pBtn);
        pGrid.appendChild(pCard);
      }
      cPresets.appendChild(pGrid);
      wrap.appendChild(cPresets);

      const cRead = el('div', 'cs-card');
      cRead.appendChild(el('h3', 'cs-card-title', t('secReadability')));
      cRead.appendChild(
        makeSwitchRow(t('autoReadTitle'), t('autoReadDesc'), cfg.auto_mark_read, (v) => {
          cfg.auto_mark_read = v;
          renderPane();
        })
      );
      cRead.appendChild(
        makeSwitchRow(
          t('inboxResolveTitle'),
          t('inboxResolveDesc'),
          cfg.inbox_auto_resolve,
          (v) => {
            cfg.inbox_auto_resolve = v;
            renderPane();
          },
          true
        )
      );
      cRead.appendChild(
        makeSwitchRow(t('sortBottomTitle'), t('sortBottomDesc'), cfg.sort_to_bottom, (v) => {
          cfg.sort_to_bottom = v;
          renderPane();
        })
      );
      cRead.appendChild(
        makeNumberRow(
          t('sortYearsTitle'),
          t('sortYearsDesc'),
          cfg.sort_to_bottom_years,
          1,
          25,
          1,
          (v) => {
            cfg.sort_to_bottom_years = Math.round(v);
            renderPane();
          },
          true
        )
      );
      cRead.appendChild(
        makeSwitchRow(
          t('restoreDisplayTsTitle'),
          t('restoreDisplayTsDesc'),
          cfg.restore_display_timestamps !== false,
          (v) => {
            cfg.restore_display_timestamps = v;
            renderPane();
          },
          true
        )
      );
      cRead.appendChild(
        makeSwitchRow(t('archiveTitle'), t('archiveDesc'), cfg.archive_on_import, (v) => {
          cfg.archive_on_import = v;
          renderPane();
        })
      );
      wrap.appendChild(cRead);

      const cRoute = el('div', 'cs-card');
      cRoute.appendChild(el('h3', 'cs-card-title', t('secRouting')));

      const rCol = el('div', 'cs-col');
      rCol.appendChild(el('label', 'cs-lbl', t('routingTitle')));
      const rSel = el('select', 'cs-select');
      for (const [val, lbl] of [
        ['match', t('routingMatch')],
        ['standalone', t('routingStandalone')],
        ['dedicated', t('routingDedicated')],
        ['keep', t('routingKeep')],
      ]) {
        const opt = document.createElement('option');
        opt.value = val;
        opt.textContent = lbl;
        rSel.appendChild(opt);
      }
      rSel.value = cfg.project_routing || 'match';
      rSel.addEventListener('change', () => {
        cfg.project_routing = rSel.value;
        renderPane();
      });
      rCol.appendChild(rSel);
      cRoute.appendChild(rCol);

      if (cfg.project_routing === 'match') {
        cRoute.appendChild(
          makeSwitchRow(
            t('fallbackTitle'),
            t('fallbackDesc'),
            cfg.fallback_unmatched_to_standalone,
            (v) => {
              cfg.fallback_unmatched_to_standalone = v;
              renderPane();
            },
            true
          )
        );
      }

      if (cfg.project_routing === 'dedicated') {
        const dCol = el('div', 'cs-col cs-row-sub');
        dCol.appendChild(el('label', 'cs-lbl', t('dedicatedTitle')));
        const split = el('div', 'cs-split');
        const pSel = el('select', 'cs-select');
        const defOpt = document.createElement('option');
        defOpt.value = '';
        defOpt.textContent = t('pickProject');
        pSel.appendChild(defOpt);
        for (const p of state.projects) {
          const opt = document.createElement('option');
          opt.value = p.id;
          opt.textContent = `${p.name} (${p.id})`;
          pSel.appendChild(opt);
        }
        if (state.projects.some((p) => p.id === cfg.dedicated_project_id)) {
          pSel.value = cfg.dedicated_project_id;
        }
        pSel.addEventListener('change', () => {
          if (pSel.value) {
            cfg.dedicated_project_id = pSel.value;
            renderPane();
          }
        });
        const pInp = el('input', 'cs-input');
        pInp.type = 'text';
        pInp.placeholder = 'project-id';
        pInp.value = cfg.dedicated_project_id || '';
        pInp.addEventListener('change', () => {
          cfg.dedicated_project_id = pInp.value.trim();
          renderPane();
        });
        split.appendChild(pSel);
        split.appendChild(pInp);
        dCol.appendChild(split);
        cRoute.appendChild(dCol);
      }

      const tCol = el('div', 'cs-col');
      tCol.appendChild(el('label', 'cs-lbl', t('tagsTitle')));
      const tInp = el('input', 'cs-input');
      tInp.type = 'text';
      tInp.placeholder = 'cli-sync';
      tInp.value = (cfg.import_tags || []).join(', ');
      tInp.addEventListener('change', () => {
        cfg.import_tags = commaToList(tInp.value);
        renderPane();
      });
      tCol.appendChild(tInp);
      tCol.appendChild(el('div', 'cs-desc', t('tagsDesc')));
      cRoute.appendChild(tCol);
      wrap.appendChild(cRoute);

      const cEng = el('div', 'cs-card');
      cEng.appendChild(el('h3', 'cs-card-title', t('secEngine')));
      cEng.appendChild(
        makeNumberRow(t('intervalTitle'), t('intervalDesc'), cfg.interval, 0.5, 3600, 0.5, (v) => {
          cfg.interval = Math.round(v * 100) / 100;
          renderPane();
        })
      );
      cEng.appendChild(
        makeSwitchRow(t('copyBrainTitle'), t('copyBrainDesc'), cfg.copy_brain, (v) => {
          cfg.copy_brain = v;
          renderPane();
        })
      );
      cEng.appendChild(
        makeSwitchRow(t('autoTitleTitle'), t('autoTitleDesc'), cfg.auto_title, (v) => {
          cfg.auto_title = v;
          renderPane();
        })
      );
      cEng.appendChild(
        makeSwitchRow(t('hotReloadTitle'), t('hotReloadDesc'), cfg.hot_reload, (v) => {
          cfg.hot_reload = v;
          renderPane();
        })
      );
      cEng.appendChild(
        makeSwitchRow(t('includeActiveTitle'), t('includeActiveDesc'), cfg.include_active, (v) => {
          cfg.include_active = v;
          renderPane();
        })
      );
      cEng.appendChild(
        makeSwitchRow(t('reimportDeletedTitle'), t('reimportDeletedDesc'), cfg.reimport_deleted, (v) => {
          cfg.reimport_deleted = v;
          renderPane();
        })
      );

      const foot = el('div', 'cs-foot');
      foot.appendChild(el('span', 'cs-mono', state.configPath));
      const resetBtn = el('button', 'cs-btn cs-btn-danger', t('resetDefaults'));
      resetBtn.type = 'button';
      resetBtn.addEventListener('click', resetConfig);
      foot.appendChild(resetBtn);
      cEng.appendChild(foot);
      wrap.appendChild(cEng);
    } else if (state.tab === 'filters') {
      const f = cfg.filters || (cfg.filters = {});
      const cType = el('div', 'cs-card');
      cType.appendChild(el('h3', 'cs-card-title', t('secFilterType')));
      cType.appendChild(
        makeSwitchRow(t('exclNonIntTitle'), t('exclNonIntDesc'), f.exclude_non_interactive, (v) => {
          f.exclude_non_interactive = v;
          if (v && Array.isArray(f.interaction_modes) && f.interaction_modes.length === 1 && f.interaction_modes[0] === 2) {
            f.interaction_modes = [];
          }
          renderPane();
        })
      );

      const mCol = el('div', 'cs-col');
      mCol.appendChild(el('label', 'cs-lbl', t('modeTitle')));
      const mSel = el('select', 'cs-select');
      for (const [val, lbl] of [
        ['all', t('modeAll')],
        ['interactive', t('modeInteractive')],
        ['non_interactive', t('modeNonInteractive')],
      ]) {
        const opt = document.createElement('option');
        opt.value = val;
        opt.textContent = lbl;
        mSel.appendChild(opt);
      }
      const curModes = Array.isArray(f.interaction_modes) ? f.interaction_modes : [];
      mSel.value =
        curModes.length === 1 && curModes[0] === 1
          ? 'interactive'
          : curModes.length === 1 && curModes[0] === 2
          ? 'non_interactive'
          : 'all';
      mSel.addEventListener('change', () => {
        if (mSel.value === 'interactive') {
          f.interaction_modes = [1];
        } else if (mSel.value === 'non_interactive') {
          f.interaction_modes = [2];
          f.exclude_non_interactive = false;
        } else {
          f.interaction_modes = [];
        }
        renderPane();
      });
      mCol.appendChild(mSel);
      cType.appendChild(mCol);

      cType.appendChild(
        makeNumberRow(t('minStepsTitle'), t('minStepsDesc'), f.min_steps ?? 1, 0, 10000, 1, (v) => {
          f.min_steps = Math.round(v);
          renderPane();
        })
      );
      cType.appendChild(
        makeNumberRow(t('maxAgeDaysTitle'), t('maxAgeDaysDesc'), f.max_age_days ?? 0, 0, 3650, 1, (v) => {
          f.max_age_days = Math.round(v);
          renderPane();
        })
      );
      cType.appendChild(
        makeNumberRow(
          t('maxImportedTotalTitle'),
          t('maxImportedTotalDesc'),
          f.max_imported_total ?? 0,
          0,
          10000,
          1,
          (v) => {
            f.max_imported_total = Math.round(v);
            renderPane();
          }
        )
      );
      wrap.appendChild(cType);

      const cRules = el('div', 'cs-card');
      cRules.appendChild(el('h3', 'cs-card-title', t('secFilterRules')));
      cRules.appendChild(
        makeTextareaCol(t('incProjTitle'), f.include_projects, 'project-id', (arr) => {
          f.include_projects = arr;
          renderPane();
        })
      );
      cRules.appendChild(
        makeTextareaCol(t('excProjTitle'), f.exclude_projects, 'project-id', (arr) => {
          f.exclude_projects = arr;
          renderPane();
        })
      );
      cRules.appendChild(
        makeTextareaCol(t('incWsTitle'), f.include_workspace_patterns, '*/projects/*', (arr) => {
          f.include_workspace_patterns = arr;
          renderPane();
        })
      );
      cRules.appendChild(
        makeTextareaCol(t('excWsTitle'), f.exclude_workspace_patterns, '*/tmp/*\n*/scratch/*', (arr) => {
          f.exclude_workspace_patterns = arr;
          renderPane();
        })
      );
      cRules.appendChild(
        makeTextareaCol(t('excRegexTitle'), f.exclude_title_regex, '^\\[test\\]\n^ping$', (arr) => {
          f.exclude_title_regex = arr;
          renderPane();
        })
      );
      wrap.appendChild(cRules);
    } else if (state.tab === 'actions') {
      const cAct = el('div', 'cs-card');
      cAct.appendChild(el('h3', 'cs-card-title', t('secActions')));
      const grid = el('div', 'cs-action-grid');

      const actionSpecs = [
        ['apply_existing', t('actApplyTitle'), t('actApplyDesc'), t('actApplyBtn'), true, {}],
        ['hide_imported', t('actHideTitle'), t('actHideDesc'), t('actHideBtn'), false, {}],
        ['show_imported', t('actShowTitle'), t('actShowDesc'), t('actShowBtn'), false, {}],
        ['mark_imported_read', t('actReadTitle'), t('actReadDesc'), t('actReadBtn'), false, {}],
        ['apply_sort_to_bottom', t('actBottomTitle'), t('actBottomDesc'), t('actBottomBtn'), false, { sort_to_bottom: true }],
        ['restore_timestamps', t('actRestoreTitle'), t('actRestoreDesc'), t('actRestoreBtn'), false, {}],
        ['sync_now', t('actSyncTitle'), t('actSyncDesc'), t('actSyncBtn'), false, { force: true }],
      ];

      for (const [act, title, desc, btnLbl, isWide, extra] of actionSpecs) {
        const card = el('div', isWide ? 'cs-action-card cs-wide' : 'cs-action-card');
        card.appendChild(el('span', 'cs-lbl', title));
        card.appendChild(el('div', 'cs-action-desc', desc));
        const btn = el('button', isWide ? 'cs-btn cs-btn-primary' : 'cs-btn', btnLbl);
        btn.type = 'button';
        btn.disabled = state.busyAction;
        btn.addEventListener('click', () => runAction(act, extra));
        card.appendChild(btn);
        grid.appendChild(card);
      }

      for (const [isAll, title, desc, btnLbl] of [
        [false, t('actPruneTitle'), t('actPruneDesc'), t('actPruneBtn')],
        [true, t('actRemoveAllTitle'), t('actRemoveAllDesc'), t('actRemoveAllBtn')],
      ]) {
        const card = el('div', 'cs-action-card cs-danger');
        card.appendChild(el('span', 'cs-lbl', title));
        card.appendChild(el('div', 'cs-action-desc', desc));
        const btn = el('button', 'cs-btn cs-btn-danger', btnLbl);
        btn.type = 'button';
        btn.disabled = state.busyAction;
        btn.addEventListener('click', () => runTwoStepPrune(isAll));
        card.appendChild(btn);
        grid.appendChild(card);
      }

      cAct.appendChild(grid);
      wrap.appendChild(cAct);

      const cRes = el('div', 'cs-card');
      cRes.appendChild(el('h3', 'cs-card-title', t('lastActionTitle')));
      const la = state.status && state.status.raw && state.status.raw.last_action;
      let summaryText = t('noActionYet');
      if (la && typeof la === 'object') {
        const lines = [];
        if (la.action) lines.push(`action: ${la.action} | status: ${la.status || '-'}`);
        if (la.completed_at) lines.push(`at: ${la.completed_at}`);
        if (la.message) lines.push(la.message);
        summaryText = lines.join('\n') || summaryText;
      }
      cRes.appendChild(el('div', 'cs-box', summaryText));
      wrap.appendChild(cRes);
    } else if (state.tab === 'history') {
      const cHist = el('div', 'cs-card');
      const bar = el('div', 'cs-split');
      bar.style.marginBottom = '10px';

      const search = el('input', 'cs-input');
      search.type = 'search';
      search.placeholder = t('searchPh');
      search.value = state.histQuery;
      search.addEventListener('change', () => {
        state.histQuery = search.value.trim();
        loadImported(true);
      });

      const stSel = el('select', 'cs-select');
      for (const [v, l] of [
        ['all', t('histAll')],
        ['visible', t('histVisible')],
        ['archived', t('histArchived')],
        ['deleted', t('histDeleted')],
      ]) {
        const opt = document.createElement('option');
        opt.value = v;
        opt.textContent = l;
        stSel.appendChild(opt);
      }
      stSel.value = state.histState;
      stSel.addEventListener('change', () => {
        state.histState = stSel.value;
        loadImported(true);
      });

      bar.appendChild(search);
      bar.appendChild(stSel);
      cHist.appendChild(bar);

      if (!state.importedItems.length) {
        cHist.appendChild(el('div', 'cs-desc', t('emptyHistory')));
      } else {
        for (const item of state.importedItems) {
          const row = el('div', 'cs-hist-row');
          const title = el('div', 'cs-hist-title', item.title || t('untitled'));
          title.title = `CLI: ${item.cli_uuid}\nApp: ${item.app_uuid}`;
          row.appendChild(title);

          const meta = el('div', 'cs-hist-meta');
          const stB = el(
            'span',
            item.state === 'visible'
              ? 'cs-badge cs-badge-ok'
              : item.state === 'archived'
              ? 'cs-badge cs-badge-warn'
              : 'cs-badge',
            item.state === 'visible'
              ? t('badgeVisible')
              : item.state === 'archived'
              ? t('badgeArchived')
              : t('badgeDeleted')
          );
          meta.appendChild(stB);
          if (item.read_hint) meta.appendChild(el('span', 'cs-badge', t('badgeRead')));
          if (item.sorted_bottom) meta.appendChild(el('span', 'cs-badge', t('badgeBottom')));
          meta.appendChild(el('span', '', item.project_label || '-'));
          meta.appendChild(el('span', '', `${item.steps || 0} ${t('stepsUnit')}`));
          row.appendChild(meta);
          cHist.appendChild(row);
        }
      }
      wrap.appendChild(cHist);
    }

    if (isDirty()) {
      const saveBar = el('div', 'cs-savebar');
      saveBar.appendChild(el('span', 'cs-lbl', t('unsaved')));
      const acts = el('div', 'cs-hdr-actions');
      const discBtn = el('button', 'cs-btn', t('discard'));
      discBtn.type = 'button';
      discBtn.addEventListener('click', () => {
        if (state.serverConfig) {
          state.draft = deepClone(state.serverConfig);
          renderPane();
        }
      });
      const saveBtn = el('button', 'cs-btn cs-btn-primary', t('saveApply'));
      saveBtn.type = 'button';
      saveBtn.disabled = state.busyAction || state.saving;
      saveBtn.addEventListener('click', () => saveConfig(false));
      acts.appendChild(discBtn);
      acts.appendChild(saveBtn);
      saveBar.appendChild(acts);
      wrap.appendChild(saveBar);
    }

    pane.appendChild(wrap);
    pane.scrollTop = prevScroll;
  }

  // ---------- Modal Mounting & Coexistence with Native / Third-Party Tabs ----------
  function setTabOpen(open) {
    state.tabOpen = Boolean(open);
    if (state.activeDlg) {
      if (state.tabOpen) {
        state.activeDlg.setAttribute(ATTR_OPEN, '1');
      } else {
        state.activeDlg.removeAttribute(ATTR_OPEN);
      }
    }
    if (state.tabOpen) {
      renderPane();
      loadState(true);
      loadImported();
      if (!state.pollTimer) {
        state.pollTimer = setInterval(() => {
          if (!state.disposed && state.tabOpen && document.visibilityState === 'visible') {
            loadState(true, true);
          }
        }, 5000);
      }
    } else if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  // The first section of the native navigation: the list of entries that follows a section
  // heading. Entries outside a section do not count ("Provide Feedback" stays visible while
  // Settings Search hides the sections), so during a search there is no group to mount in.
  function findFirstNavGroup(sidebar) {
    const listRoot = sidebar.firstElementChild;
    if (!listRoot) return null;
    return (
      Array.from(listRoot.children).find((child) => {
        if (!child.querySelector('[data-testid^="settings-nav-item-"]')) return false;
        const heading = child.previousElementSibling;
        return child.classList.contains('flex-col') || Boolean(heading && heading.querySelector('h1, h2'));
      }) || null
    );
  }

  // Keep our nodes in one fixed place whatever order the plugins mount in: right after the
  // native entries and the shared divider, before other plugins' nodes (the only children
  // with an id). Nodes already in place are not touched, so a scan never triggers itself.
  function placeInNavGroup(group, divider, navWrap) {
    const own = divider ? [divider, navWrap] : [navWrap];
    const rest = Array.from(group.children).filter((n) => n !== divider && n !== navWrap);
    const sharedAt = rest.findIndex((n) => n.id === 'ag-settings-nav-divider');
    const foreignAt = rest.findIndex((n) => n.id);
    const at = sharedAt >= 0 ? sharedAt + 1 : foreignAt >= 0 ? foreignAt : rest.length;
    const wanted = [...rest.slice(0, at), ...own, ...rest.slice(at)];
    if (wanted.every((n, i) => group.children[i] === n)) return;
    for (const n of own) group.insertBefore(n, rest[at] || null);
  }

  function unbindSidebar() {
    if (state.activeSidebar && state.boundSidebarNav) {
      state.activeSidebar.removeEventListener('click', state.boundSidebarNav, true);
      state.activeSidebar.removeEventListener('keydown', state.boundSidebarNav, true);
    }
    state.activeSidebar = null;
    state.boundSidebarNav = null;
  }

  function tryMountInSettingsModal() {
    if (state.disposed) return;
    const sidebar = document.querySelector('[data-testid="settings-sidebar"]');
    const dlg = sidebar
      ? sidebar.closest('.settings-modal-container') || sidebar.closest('[role="dialog"]')
      : null;

    if (!dlg || !sidebar) {
      if (state.activeDlg) {
        state.activeDlg = null;
        unbindSidebar();
        setTabOpen(false);
      }
      return;
    }

    const firstNavGroup = findFirstNavGroup(sidebar);
    const splitRow =
      sidebar.closest('.relative.flex.w-full.h-full') || dlg.querySelector('.relative.flex.w-full.h-full');
    const rightPane = splitRow && splitRow.children && splitRow.children[1];
    if (!firstNavGroup || !rightPane) return;

    ensureStyle();
    const justMounted = state.activeDlg !== dlg;
    state.activeDlg = dlg;
    rightPane.setAttribute(ATTR_RIGHT, '1');

    // Capture-phase listeners ensure that ANY native or third-party navigation cleanly closes
    // our tab: a click on another entry, or a Settings Search result chosen by click or Enter
    if (state.activeSidebar !== sidebar) {
      unbindSidebar();
      state.activeSidebar = sidebar;
      state.boundSidebarNav = (ev) => {
        if (!state.tabOpen || !ev.target || !ev.target.closest) return;
        if (ev.type === 'keydown') {
          if (ev.key !== 'Enter' || ev.isComposing) return;
          if (!ev.target.closest('[data-settings-search="true"]') || !sidebar.querySelector('[role="option"]')) return;
          setTabOpen(false);
          return;
        }
        const entry = ev.target.closest('button, [role="option"]');
        if (entry && entry.id !== NAV_BTN_ID) setTabOpen(false);
      };
      sidebar.addEventListener('click', state.boundSidebarNav, true);
      sidebar.addEventListener('keydown', state.boundSidebarNav, true);
    }

    // Add a subtle divider only when no existing plugin divider is present in the nav group
    const hasOtherDivider = Boolean(firstNavGroup.querySelector('#ag-settings-nav-divider'));
    let divider = document.getElementById(DIVIDER_ID);
    if (hasOtherDivider) {
      if (divider) divider.remove();
      divider = null;
    } else {
      if (!divider) {
        divider = document.createElement('div');
        divider.id = DIVIDER_ID;
      }
    }

    let navWrap = document.getElementById(NAV_WRAP_ID);
    if (!navWrap) {
      navWrap = document.createElement('div');
      navWrap.id = NAV_WRAP_ID;
      navWrap.className = 'relative group/nav-item';

      const btn = document.createElement('button');
      btn.id = NAV_BTN_ID;
      btn.type = 'button';
      btn.setAttribute('data-testid', 'settings-nav-item-CliSync');

      const left = el('span', 'cs-nav-left');
      left.appendChild(createSvgTerminalIcon());
      left.appendChild(el('span', 'cs-nav-label', t('navLabel')));
      btn.appendChild(left);
      btn.appendChild(el('span', 'cs-nav-ver', `v${BRIDGE_VERSION}`));

      btn.addEventListener('click', (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        setTabOpen(true);
      });
      navWrap.appendChild(btn);
    }
    placeInNavGroup(firstNavGroup, divider, navWrap);

    let pane = document.getElementById(PANE_ID);
    if (!pane) {
      pane = document.createElement('div');
      pane.id = PANE_ID;
    }
    if (pane.parentElement !== rightPane) {
      rightPane.appendChild(pane);
    }

    renderNavLabel();
    if (justMounted && state.tabOpen) {
      dlg.setAttribute(ATTR_OPEN, '1');
      renderPane();
    }
  }

  function scheduleScan(delayMs) {
    if (state.disposed || state.scanTimer) return;
    state.scanTimer = setTimeout(() => {
      state.scanTimer = null;
      tryMountInSettingsModal();
    }, delayMs);
  }

  function scheduleSecondaryScan(delayMs) {
    if (state.disposed) return;
    if (state.secondaryScanTimer) clearTimeout(state.secondaryScanTimer);
    state.secondaryScanTimer = setTimeout(() => {
      state.secondaryScanTimer = null;
      if (!state.disposed) tryMountInSettingsModal();
    }, delayMs);
  }

  const onDocClick = (ev) => {
    if (state.disposed) return;
    if (ev.target && ev.target.closest && ev.target.closest('[data-testid="settings-button"]')) {
      scheduleScan(50);
      scheduleSecondaryScan(180);
    }
  };

  const onKeyDown = (ev) => {
    if (state.disposed || state.activeDlg || !ev || ev.isComposing || ev.altKey) return;
    if ((ev.metaKey || ev.ctrlKey) && (ev.key === ',' || ev.code === 'Comma')) {
      scheduleScan(80);
      scheduleSecondaryScan(220);
    }
  };

  // ---------- Sidebar Real Relative Timestamp Restoration (Track B1, zero Redux intrusion) ----------
  const REL_TIME_RE = /^(?:just now|<\s*1m|\d+\s*(?:s|m|h|d|w|mo|y))$/i;

  function formatRelativeTime(sourceSec, nowSec) {
    const src = Number(sourceSec);
    if (!Number.isFinite(src) || src <= 0) return '';
    const now = Number.isFinite(nowSec) ? nowSec : Math.floor(Date.now() / 1000);
    const diff = Math.max(0, Math.floor(now - src));
    if (diff < 60) return 'just now';
    if (diff < 3600) return `${Math.floor(diff / 60)}m`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h`;
    if (diff < 86400 * 7) return `${Math.floor(diff / 86400)}d`;
    if (diff < 86400 * 30) return `${Math.floor(diff / (86400 * 7))}w`;
    if (diff < 86400 * 365) return `${Math.floor(diff / (86400 * 30))}mo`;
    return `${Math.floor(diff / (86400 * 365))}y`;
  }

  function findRowTimeSpan(row) {
    if (!row || !row.querySelector) return null;
    const direct = row.querySelector('span.tabular-nums.text-right');
    if (direct && direct.childElementCount === 0) return direct;
    const candidates = row.querySelectorAll('span.tabular-nums');
    for (let i = candidates.length - 1; i >= 0; i -= 1) {
      const sp = candidates[i];
      if (!sp || sp.childElementCount > 0) continue;
      if (sp.dataset.cliSyncRestored === '1') return sp;
      const txt = (sp.textContent || '').trim();
      if (REL_TIME_RE.test(txt)) return sp;
    }
    return null;
  }

  function restoreTimeSpan(span, currentCid) {
    if (!span || span.dataset.cliSyncRestored !== '1') return;
    const savedCid = span.dataset.cliSyncCid || '';
    const orig = span.dataset.cliSyncOrigText;
    const restoredTxt = span.dataset.cliSyncRestoredText;
    if (
      savedCid &&
      savedCid === currentCid &&
      typeof orig === 'string' &&
      (span.textContent || '') === restoredTxt
    ) {
      span.textContent = orig;
    }
    delete span.dataset.cliSyncRestored;
    delete span.dataset.cliSyncCid;
    delete span.dataset.cliSyncOrigText;
    delete span.dataset.cliSyncRestoredText;
  }

  function restoreAllSidebarTimestamps() {
    state.applyingTimestamps = true;
    try {
      document.querySelectorAll('[data-cli-sync-restored="1"]').forEach((span) => {
        const row = span.closest ? span.closest('[data-testid="conversation-row-sidebar"]') : null;
        const rowCid = row ? row.getAttribute('data-cascade-id') || '' : '';
        restoreTimeSpan(span, rowCid);
      });
    } finally {
      state.applyingTimestamps = false;
    }
  }

  function applySidebarTimestamps() {
    if (state.disposed) return;
    const mapKeys = state.tsMap ? Object.keys(state.tsMap) : [];
    const active = Boolean(state.tsEnabled && mapKeys.length > 0);
    if (!active) {
      restoreAllSidebarTimestamps();
      return;
    }
    const container = document.querySelector('[data-testid="conversation-list-sidebar"]');
    if (!container) return;

    const nowSec = Math.floor(Date.now() / 1000);
    state.applyingTimestamps = true;
    try {
      const rows = container.querySelectorAll('[data-testid="conversation-row-sidebar"][data-cascade-id]');
      rows.forEach((row) => {
        const cid = row.getAttribute('data-cascade-id') || '';
        const span = findRowTimeSpan(row);
        if (!span) return;

        if (cid && Object.prototype.hasOwnProperty.call(state.tsMap, cid)) {
          const srcSec = state.tsMap[cid];
          const formatted = formatRelativeTime(srcSec, nowSec);
          if (!formatted) return;

          const curText = span.textContent || '';
          if (span.dataset.cliSyncCid !== cid) {
            span.dataset.cliSyncOrigText = curText;
            span.dataset.cliSyncCid = cid;
          } else if (curText !== span.dataset.cliSyncRestoredText) {
            span.dataset.cliSyncOrigText = curText;
          }
          if (curText !== formatted) {
            span.textContent = formatted;
          }
          span.dataset.cliSyncRestored = '1';
          span.dataset.cliSyncRestoredText = formatted;
        } else if (span.dataset.cliSyncRestored === '1') {
          restoreTimeSpan(span, cid);
        }
      });
    } finally {
      state.applyingTimestamps = false;
    }
  }

  function scheduleSidebarTimestampApply(delayMs = 60) {
    if (state.disposed || state.sidebarApplyTimer) return;
    state.sidebarApplyTimer = setTimeout(() => {
      state.sidebarApplyTimer = null;
      applySidebarTimestamps();
    }, delayMs);
  }

  function ensureSidebarObserver() {
    if (state.disposed || typeof MutationObserver === 'undefined') return;
    const container = document.querySelector('[data-testid="conversation-list-sidebar"]');
    if (!container) {
      if (state.sidebarObserver) {
        state.sidebarObserver.disconnect();
        state.sidebarObserver = null;
      }
      state.sidebarEl = null;
      return;
    }
    if (state.sidebarEl === container && state.sidebarObserver) return;
    if (state.sidebarObserver) {
      state.sidebarObserver.disconnect();
    }
    state.sidebarEl = container;
    state.sidebarObserver = new MutationObserver(() => {
      if (state.disposed || state.applyingTimestamps) return;
      scheduleSidebarTimestampApply(60);
    });
    state.sidebarObserver.observe(container, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ['data-cascade-id'],
    });
    scheduleSidebarTimestampApply(20);
  }

  async function refreshDisplayTimestamps(fromPoll = false) {
    if (state.disposed || (fromPoll && state.inFlightTs)) return;
    const reqSeq = ++state.tsReqSeq;
    state.inFlightTs = true;
    try {
      const reply = await bridgeCall('get_display_timestamps', {}, 8000);
      if (state.disposed || reqSeq !== state.tsReqSeq || !reply || !reply.ok || !reply.data) return;
      const d = reply.data;
      state.tsEnabled = Boolean(d.enabled);
      state.tsSortToBottom = Boolean(d.sort_to_bottom);
      state.tsMap = d.map && typeof d.map === 'object' ? d.map : {};
      ensureSidebarObserver();
      applySidebarTimestamps();
    } finally {
      if (reqSeq === state.tsReqSeq) {
        state.inFlightTs = false;
      }
    }
  }

  function startSidebarTimestampSync() {
    ensureSidebarObserver();
    refreshDisplayTimestamps(false);
    if (!state.tsSyncTimer) {
      state.tsSyncTimer = setInterval(() => {
        if (!state.disposed && document.visibilityState === 'visible') {
          refreshDisplayTimestamps(true);
        }
      }, 15000);
    }
    if (!state.tsTickTimer) {
      state.tsTickTimer = setInterval(() => {
        if (!state.disposed && state.tsEnabled && Object.keys(state.tsMap || {}).length > 0) {
          applySidebarTimestamps();
        }
      }, 30000);
    }
  }

  function handleRootDomMutation() {
    if (state.disposed) return;
    ensureSidebarObserver();
    if (state.activeDlg) {
      const navOk = document.getElementById(NAV_WRAP_ID);
      const paneOk = document.getElementById(PANE_ID);
      const twoDividers =
        document.getElementById(DIVIDER_ID) && document.getElementById('ag-settings-nav-divider');
      if (
        !state.activeDlg.isConnected ||
        !navOk ||
        !navOk.isConnected ||
        !paneOk ||
        !paneOk.isConnected ||
        twoDividers
      ) {
        scheduleScan(60);
      }
      return;
    }
    if (document.querySelector('[data-testid="settings-sidebar"]')) {
      scheduleScan(60);
    }
  }

  const observer =
    typeof MutationObserver !== 'undefined'
      ? new MutationObserver(() => {
          if (state.disposed || state.rootMutationTimer) return;
          state.rootMutationTimer = setTimeout(() => {
            state.rootMutationTimer = null;
            handleRootDomMutation();
          }, 120);
        })
      : null;

  if (observer && document.body) {
    observer.observe(document.body, { childList: true, subtree: true });
  }
  document.addEventListener('click', onDocClick, true);
  window.addEventListener('keydown', onKeyDown, true);

  window.__cliSyncModalVersion = BRIDGE_VERSION;
  window.__cliSyncModalCleanup = () => {
    state.disposed = true;
    if (state.scanTimer) {
      clearTimeout(state.scanTimer);
      state.scanTimer = null;
    }
    if (state.secondaryScanTimer) {
      clearTimeout(state.secondaryScanTimer);
      state.secondaryScanTimer = null;
    }
    if (state.rootMutationTimer) {
      clearTimeout(state.rootMutationTimer);
      state.rootMutationTimer = null;
    }
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    if (state.toastTimer) {
      clearTimeout(state.toastTimer);
      state.toastTimer = null;
    }
    if (state.renderTimer) {
      clearTimeout(state.renderTimer);
      state.renderTimer = null;
    }
    if (state.tsSyncTimer) {
      clearInterval(state.tsSyncTimer);
      state.tsSyncTimer = null;
    }
    if (state.tsTickTimer) {
      clearInterval(state.tsTickTimer);
      state.tsTickTimer = null;
    }
    if (state.sidebarApplyTimer) {
      clearTimeout(state.sidebarApplyTimer);
      state.sidebarApplyTimer = null;
    }
    if (state.sidebarObserver) {
      state.sidebarObserver.disconnect();
      state.sidebarObserver = null;
    }
    state.sidebarEl = null;
    restoreAllSidebarTimestamps();
    for (const entry of state.pendingReqs.values()) {
      if (entry && entry.timer) clearTimeout(entry.timer);
      if (entry && typeof entry.resolve === 'function') {
        try {
          entry.resolve({ ok: false, status: 499, data: { ok: false, error: 'Disposed' } });
        } catch {
          // Ignore
        }
      }
    }
    state.pendingReqs.clear();
    if (observer) observer.disconnect();
    document.removeEventListener('click', onDocClick, true);
    window.removeEventListener('keydown', onKeyDown, true);
    unbindSidebar();
    state.activeDlg = null;
    for (const id of [STYLE_ID, DIVIDER_ID, NAV_WRAP_ID, PANE_ID]) {
      const node = document.getElementById(id);
      if (node) node.remove();
    }
    document.querySelectorAll(`[${ATTR_OPEN}]`).forEach((n) => n.removeAttribute(ATTR_OPEN));
    document.querySelectorAll(`[${ATTR_RIGHT}]`).forEach((n) => n.removeAttribute(ATTR_RIGHT));
    try {
      delete window.__cliSyncBridgeReply;
      delete window.__cliSyncModalVersion;
      delete window.__cliSyncModalCleanup;
    } catch {
      window.__cliSyncBridgeReply = null;
      window.__cliSyncModalVersion = null;
      window.__cliSyncModalCleanup = null;
    }
  };

  tryMountInSettingsModal();
  startSidebarTimestampSync();
})();
