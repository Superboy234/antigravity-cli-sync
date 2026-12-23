/* Antigravity CLI Conversation Sync — Settings UI Logic (zero external deps, DOM-safe) */
(() => {
  'use strict';

  const POLL_MS = 5000;

  const I18N = {
    zh: {
      appTitle: 'CLI 對話同步設定',
      refresh: '重新整理',
      syncNow: '立即同步',
      statSynced: '已同步總數',
      statVisible: '側邊欄顯示中',
      statArchived: '已封存隱藏',
      statCliSources: '本機 CLI 來源',
      tabGeneral: '一般與可讀性',
      tabFilters: '篩選條件',
      tabActions: '批次操作',
      tabHistory: '已同步清單',
      masterEnableTitle: '啟用自動背景同步',
      masterEnableDesc: '關閉後 Sidecar 仍會保持待命，但不再自動導入新的 CLI 對話；已同步對話不受影響。',
      secPresets: '一鍵推薦預設（Quick Presets）',
      secPresetsDesc: '快速切換兩種零干擾側邊欄排版策略（套用至草稿後請按「儲存並熱套用」）。',
      presetCleanTitle: '清爽零時間偏移（Standalone）',
      presetCleanDesc: '全部 CLI 歸入側邊欄最底部可折疊 Standalone 區，零改動時間戳、不佔各專案前 6 筆名額，並自動已讀與濾除 -p 腳本。',
      presetBottomTitle: '同專案置底＋還原真實時間',
      presetBottomDesc: '留在原屬專案底部（不搶原生對話置頂），由側邊欄即時把 10y 還原顯示為真實相對時間，並自動已讀與濾除 -p 腳本。',
      presetApplyBtn: '套用此預設',
      presetAppliedToast: '已套用預設至草稿，請點擊下方「儲存並熱套用」（或到批次操作套用至既有對話）。',
      secReadability: '側邊欄可讀性與整理',
      secReadabilityDesc: '避免 CLI 紀錄淹沒原生 App 對話，調整即由背景 Sidecar 熱套用。',
      autoMarkReadTitle: '導入時自動標為已讀',
      autoMarkReadDesc: '新導入或更新的 CLI 對話不顯示未讀藍點提示。',
      inboxResolveTitle: 'Inbox 模式自動歸入已解決（Resolved）',
      inboxResolveDesc: '同時寫入 resolved 時間戳，讓 CLI 對話自動摺疊在 Inbox 底部。',
      sortBottomTitle: '排序時置底於原生 App 對話下方',
      sortBottomDesc: '將導入副本的時間戳統一平移至較早年份，完整保留 CLI 對話間的相對新舊順序。',
      sortYearsTitle: '置底時間位移（年）',
      sortYearsDesc: '範圍 1–25 年（預設 10 年）。搭配 App「Last Activity 7/14/21d」篩選亦可快速隱藏沉底 CLI 對話。',
      restoreDisplayTsTitle: '側邊欄還原真實時間顯示',
      restoreDisplayTsDesc: '搭配「排序置底」使用：在 App 側邊欄把 10y 還原顯示為真實相對時間（如 5m / 2h / 3d），不影響底層置底排序。',
      archiveImportTitle: '導入後自動封存隱藏（Archived）',
      archiveImportDesc: '主側邊欄完全不顯示新導入的 CLI 對話，隨時可於 App 切至 Archived Only 或 Ctrl+K 檢視。',
      secRouting: '專案歸類與標籤',
      secRoutingDesc: '決定 CLI 對話在 App 側邊欄中要歸入哪個專案分區。',
      routingModeTitle: '專案歸類模式',
      routingMatch: '自動匹配現有 App 專案（match）',
      routingStandalone: '全部收進底部可折疊 Standalone 區（standalone · 零時間偏移）',
      routingDedicated: '全部歸入單一指定專案（dedicated）',
      routingKeep: '保留原始 CLI 專案 ID（keep）',
      fallbackStandaloneTitle: '未匹配專案時歸入 Standalone 區',
      fallbackStandaloneDesc: '將無法匹配工作區的 default-cli-project 改設為 outside-of-project，避免在側邊欄遺失。',
      dedicatedProjTitle: '指定目標專案',
      dedicatedProjDesc: '從現有專案選擇，或手動輸入專案 ID。',
      importTagsTitle: '導入時自動附加標籤（import_tags）',
      importTagsDesc: '寫入 annotations.tags（預設 cli-sync），方便透過 API 區分同步來源。',
      add: '新增',
      secBehavior: '同步引擎選項',
      secBehaviorDesc: '控制監看頻率、附件複製與即時熱重載行為。',
      intervalTitle: '輪詢監看間隔（秒）',
      intervalDesc: '背景 Sidecar 掃描新 CLI 對話的頻率（0.5–3600 秒，預設 3 秒）。',
      copyBrainTitle: '增量複製 brain/ 產物與日誌',
      copyBrainDesc: '同步 CLI 對話產生的 Markdown 報告、圖檔與工作紀錄至 App。',
      autoTitleTitle: '自動補全無標題對話名稱',
      autoTitleDesc: '為無標題（如 -p 單次執行）對話自動產生 [CLI · 資料夾] 摘要標題。',
      hotReloadTitle: '即時熱重載（免重啟 App）',
      hotReloadDesc: '透過本機 Language Server 立即將新對話載入側邊欄與全文搜尋索引。',
      includeActiveTitle: '包含進行中的 CLI 會話',
      includeActiveDesc: '預設關閉（跳過正被鎖定或含 -wal 的活動會話以確保快照完整）。',
      reimportDeletedTitle: '重新導入已在 App 手動刪除的對話',
      reimportDeletedDesc: '預設關閉（尊重手動刪除，不讓已刪對話復活）。',
      resetDefaults: '恢復預設值',
      secFilterSession: '會話類型與長度門檻',
      secFilterSessionDesc: '在同步前直接篩除不需要的 CLI 紀錄（例如自動化腳本觸發的 -p 非互動對話）。',
      excludeNonIntTitle: '排除非互動式（-p / headless）CLI 對話',
      excludeNonIntDesc: '僅保留互動式終端機對話，大幅減少自動化指令產生的雜訊。',
      interactionModeTitle: '互動模式精細過濾（interaction_modes）',
      modeAll: '不限制（全部互動模式）',
      modeInteractive: '僅互動式會話（mode = 1）',
      modeNonInteractive: '僅非互動式 -p 會話（mode = 2）',
      minStepsTitle: '最少步驟門檻（min_steps）',
      minStepsDesc: '步驟數小於此值的空白或極短對話將被略過（預設 1）。',
      maxAgeDaysTitle: '只保留最近 N 天內的對話（max_age_days）',
      maxAgeDaysDesc: '設為 0 表示不限制；設為 7 / 14 / 30 可避免過舊的 CLI 紀錄進入側邊欄。',
      maxImportedTotalTitle: '已導入總筆數上限（max_imported_total）',
      maxImportedTotalDesc: '設為 0 表示不限制；超額時僅保留最新的 N 筆，搭配下方清理按鈕可立即瘦身。',
      secFilterProject: '專案白名單與黑名單',
      secFilterProjectDesc: '依專案 ID 精準限定要同步或略過的專案（白名單非空時僅同步符合項目）。',
      includeProjectsTitle: '僅同步以下專案（include_projects）',
      excludeProjectsTitle: '排除以下專案（exclude_projects）',
      secFilterWorkspace: '工作區路徑與標題正規過濾',
      secFilterWorkspaceDesc: '每行一條規則；留空表示不限制。',
      incWsTitle: '工作區路徑白名單（include_workspace_patterns）',
      wsPatternHint: '支援萬用字元（fnmatch，例如 */tmp/* 或 *scratch*），不區分大小寫。',
      excWsTitle: '工作區路徑黑名單（exclude_workspace_patterns）',
      excTitleRegexTitle: '標題排除正規表達式（exclude_title_regex）',
      secBatchTitle: '既有已同步對話一鍵操作',
      secBatchDesc: '變更設定只會自動影響未來的同步；使用下方按鈕可立即將規則套用至所有已經導入 App 的 CLI 對話。',
      actApplyExistingTitle: '立即套用目前設定至既有對話',
      actApplyExistingDesc: '依目前設定一次對所有已導入 CLI 對話套用已讀、封存與置底狀態。',
      actApplyExistingBtn: '套用至既有對話',
      actHideTitle: '一鍵隱藏全部 CLI 對話',
      actHideDesc: '將所有已導入 CLI 對話標記為 Archived，立即從主側邊欄隱藏（不刪資料）。',
      actHideBtn: '全部隱藏（封存）',
      actShowTitle: '一鍵顯示全部 CLI 對話',
      actShowDesc: '取消封存所有已導入 CLI 對話，重新顯示於主側邊欄。',
      actShowBtn: '全部顯示（取消封存）',
      actReadTitle: '一鍵全部標為已讀',
      actReadDesc: '原地補寫閱讀時間戳並消除未讀提示，無須重建 UUID。',
      actReadBtn: '全部標為已讀',
      actSortBottomTitle: '一鍵全部排序置底',
      actSortBottomDesc: '以目前設定的位移年數，透過安全 Hot-Replace 將既有 CLI 對話沉底。',
      actSortBottomBtn: '套用排序置底',
      actRestoreTsTitle: '還原原始時間戳',
      actRestoreTsDesc: '取消置底，從來源 CLI DB 還原原本的時間戳順序。',
      actRestoreTsBtn: '還原原始時間',
      actForceSyncTitle: '強制立即同步一次',
      actForceSyncDesc: '立刻掃描並同步最新 CLI 對話（即使已暫停自動同步亦會單次執行）。',
      actForceSyncBtn: '強制執行同步',
      actPruneTitle: '預覽並清理不符合篩選的已導入副本',
      actPruneDesc: '先顯示將刪除/保留/受保護數量再確認。僅移除 App 克隆副本，100% 絕不碰原 CLI 紀錄，自動保護星標/釘選/已續聊。',
      actPruneBtn: '預覽並清理不符合項目',
      actRemoveAllTitle: '清空全部已導入副本（保護重要對話）',
      actRemoveAllDesc: '先預覽數量再確認：清空由外掛導入的 App 副本（保留星標/釘選/已續聊），絕不觸碰原 CLI 檔且不會自動重導。',
      actRemoveAllBtn: '預覽並清空全部副本',
      pruneNoneFound: '目前沒有符合清理條件的未受保護副本',
      pruneConfirmHeader: '【安全清理確認（絕不刪除原 CLI 來源檔）】',
      pruneConfirmStats: '將移除 App 克隆副本：{prune} 筆\n將保留：{keep} 筆（其中受保護跳過：{prot} 筆）\n目前 App 內已導入總數：{total} 筆',
      pruneConfirmReasons: '篩除原因明細：{reasons}',
      pruneConfirmAsk: '確定要繼續移除上述 App 克隆副本嗎？',
      secLastAction: '最近執行結果與 Sidecar 狀態',
      noActionYet: '尚未執行任何批次操作。',
      histAll: '全部狀態',
      histVisible: '顯示中',
      histArchived: '已封存',
      histDeleted: 'App 已刪除',
      histAllProj: '全部專案',
      selHide: '隱藏',
      selShow: '顯示',
      selRead: '標已讀',
      selSort: '置底',
      selClear: '清除選取',
      unsavedChanges: '有尚未儲存的設定變更',
      discard: '放棄變更',
      saveApply: '儲存並熱套用',
      pickProjectPlaceholder: '選擇現有 App 專案…',
      searchPlaceholder: '搜尋標題、UUID、專案…',
      statusRunning: '同步服務運行中',
      statusPaused: '已暫停自動同步',
      statusStopped: '同步服務未執行',
      syncErrorPrefix: '同步失敗：',
      limitReached: '已達導入上限：還有 {n} 筆新對話等待導入。',
      limitEvicted: '已移除 {n} 筆較舊的導入對話以符合上限。',
      modeSidecar: 'Antigravity 面板',
      modeStandalone: '本機瀏覽器',
      savedOk: '已儲存設定，Sidecar 將於下一輪自動熱套用。',
      resetOk: '已恢復為預設設定。',
      resetConfirm: '確定要將所有同步設定恢復為預設值嗎？',
      actionRunning: '正在執行操作…',
      actionDone: '操作完成',
      actionQueued: '已交付背景 Sidecar 處理中…',
      actionFailed: '操作失敗',
      openConv: '開啟',
      untitled: '（無標題）',
      stepsUnit: '步驟',
      badgeVisible: '顯示中',
      badgeArchived: '已封存',
      badgeDeleted: '已刪除',
      badgeRead: '已讀',
      badgeBottom: '已置底',
      emptyHistory: '沒有符合條件的已同步 CLI 對話。',
      selectedPrefix: '已選取',
      selectedSuffix: '筆對話',
      showingPrefix: '顯示',
      showingOf: '/',
      showingSuffix: '筆',
      errDedicatedRequired: '選擇「指定專案」模式時，請先指定目標專案 ID。',
      errRegexInvalid: '正規表達式語法錯誤：',
      errSaveFailed: '儲存設定失敗：',
      errLoadFailed: '讀取狀態失敗：',
    },
    en: {
      appTitle: 'CLI Sync Settings',
      refresh: 'Refresh',
      syncNow: 'Sync Now',
      statSynced: 'Total Synced',
      statVisible: 'Visible in Sidebar',
      statArchived: 'Archived / Hidden',
      statCliSources: 'Local CLI DBs',
      tabGeneral: 'General & Readability',
      tabFilters: 'Filters',
      tabActions: 'Batch Actions',
      tabHistory: 'Synced History',
      masterEnableTitle: 'Enable Automatic Background Sync',
      masterEnableDesc: 'When off, the sidecar stays idle without importing new CLI sessions; existing conversations stay untouched.',
      secPresets: 'Quick Presets',
      secPresetsDesc: 'Switch between two clutter-free sidebar strategies (review draft then click Save & Hot-Apply).',
      presetCleanTitle: 'Clean Zero-Shift (Standalone)',
      presetCleanDesc: 'Routes all CLI chats into the collapsible Standalone section at the bottom with real timestamps untouched, auto-read, and -p runs filtered out.',
      presetBottomTitle: 'Project Bottom + Real Time Display',
      presetBottomDesc: 'Keeps CLI chats at the bottom of their own project while restoring true relative time labels (instead of 10y), with auto-read and -p runs filtered out.',
      presetApplyBtn: 'Apply Preset',
      presetAppliedToast: 'Preset applied to draft. Click "Save & Hot-Apply" below (or apply to existing chats in Batch Actions).',
      secReadability: 'Sidebar Readability & Cleanup',
      secReadabilityDesc: 'Keep CLI sessions out of the way of native App chats. Saved changes hot-reload automatically.',
      autoMarkReadTitle: 'Auto Mark as Read on Import',
      autoMarkReadDesc: 'Imported or updated CLI conversations will not trigger unread indicators.',
      inboxResolveTitle: 'Auto-Resolve in Inbox Mode',
      inboxResolveDesc: 'Also sets inbox_resolved_at so CLI sessions collapse into the Inbox Resolved section.',
      sortBottomTitle: 'Sort CLI Sessions Below Native App Chats',
      sortBottomDesc: 'Shifts cloned timestamps back by a fixed year offset while preserving relative order among CLI chats.',
      sortYearsTitle: 'Bottom Sort Offset (Years)',
      sortYearsDesc: 'Range 1–25 years (default 10). Works well with the App Last Activity 7/14/21d filter too.',
      restoreDisplayTsTitle: 'Restore Real Relative Time Labels in Sidebar',
      restoreDisplayTsDesc: 'Works with Sort to Bottom: replaces 10y labels in the sidebar with true relative ages (e.g. 5m / 2h / 3d) without affecting bottom order.',
      archiveImportTitle: 'Archive (Hide) on Import',
      archiveImportDesc: 'Hides newly imported CLI chats from the main sidebar; always accessible under Archived Only or Ctrl+K.',
      secRouting: 'Project Routing & Tags',
      secRoutingDesc: 'Choose which App project section receives imported CLI conversations.',
      routingModeTitle: 'Project Routing Mode',
      routingMatch: 'Match existing App project (match)',
      routingStandalone: 'Collapsible Standalone section at bottom (standalone · zero shift)',
      routingDedicated: 'Route all into one dedicated project (dedicated)',
      routingKeep: 'Keep original CLI project ID (keep)',
      fallbackStandaloneTitle: 'Fallback Unmatched CLI Sessions to Standalone',
      fallbackStandaloneDesc: 'Maps unmatched default-cli-project sessions to outside-of-project so they remain visible.',
      dedicatedProjTitle: 'Dedicated Target Project',
      dedicatedProjDesc: 'Pick an existing project or enter a project ID.',
      importTagsTitle: 'Tags Applied on Import (import_tags)',
      importTagsDesc: 'Written to annotations.tags (default: cli-sync) for easy identification.',
      add: 'Add',
      secBehavior: 'Sync Engine Behavior',
      secBehaviorDesc: 'Control polling cadence, brain/ artifact copying, and live hot-reload.',
      intervalTitle: 'Watch Poll Interval (seconds)',
      intervalDesc: 'How often the background sidecar scans for completed CLI sessions (0.5–3600s, default 3s).',
      copyBrainTitle: 'Copy brain/ Artifacts & Logs',
      copyBrainDesc: 'Incrementally copies Markdown reports, images, and logs from CLI brain directories.',
      autoTitleTitle: 'Generate Titles for Untitled Sessions',
      autoTitleDesc: 'Synthesizes readable [CLI · folder] titles for untitled sessions such as -p runs.',
      hotReloadTitle: 'Live Hot-Reload (No App Restart)',
      hotReloadDesc: 'Loads new and updated conversations directly into the running App sidebar and search.',
      includeActiveTitle: 'Include Active CLI Sessions',
      includeActiveDesc: 'Off by default (skips locked / -wal sessions for crash-safe snapshots).',
      reimportDeletedTitle: 'Re-import Manually Deleted Conversations',
      reimportDeletedDesc: 'Off by default (respects conversations deleted inside the App).',
      resetDefaults: 'Reset to Defaults',
      secFilterSession: 'Session Type & Length',
      secFilterSessionDesc: 'Filter out noisy CLI sessions before importing (for example automated -p runs).',
      excludeNonIntTitle: 'Exclude Non-Interactive (-p / headless) Sessions',
      excludeNonIntDesc: 'Imports only interactive terminal chats, filtering out scripted one-shot runs.',
      interactionModeTitle: 'Explicit Interaction Mode Filter (interaction_modes)',
      modeAll: 'Any interaction mode',
      modeInteractive: 'Interactive only (mode = 1)',
      modeNonInteractive: 'Non-interactive -p only (mode = 2)',
      minStepsTitle: 'Minimum Steps Threshold (min_steps)',
      minStepsDesc: 'Skip empty or trivial sessions with fewer than N steps (default 1).',
      maxAgeDaysTitle: 'Max Conversation Age in Days (max_age_days)',
      maxAgeDaysDesc: '0 = unlimited. Set to 7, 14, or 30 to skip older CLI sessions.',
      maxImportedTotalTitle: 'Max Total Imported Conversations (max_imported_total)',
      maxImportedTotalDesc: '0 = unlimited. Keeps only the newest N imported conversations.',
      secFilterProject: 'Project Allowlist & Denylist',
      secFilterProjectDesc: 'Restrict or exclude syncing by project ID (when allowlist is non-empty, only listed projects sync).',
      includeProjectsTitle: 'Include Only Projects (include_projects)',
      excludeProjectsTitle: 'Exclude Projects (exclude_projects)',
      secFilterWorkspace: 'Workspace Patterns & Title Regex',
      secFilterWorkspaceDesc: 'One rule per line; leave empty for no restriction.',
      incWsTitle: 'Include Workspace Patterns (include_workspace_patterns)',
      wsPatternHint: 'Case-insensitive wildcard globs (fnmatch), e.g. */projects/* or */tmp/*.',
      excWsTitle: 'Exclude Workspace Patterns (exclude_workspace_patterns)',
      excTitleRegexTitle: 'Exclude Title Regex (exclude_title_regex)',
      secBatchTitle: 'One-Click Actions for Already Synced Conversations',
      secBatchDesc: 'Config changes apply automatically to future imports. Use these actions to update existing imported CLI chats immediately.',
      actApplyExistingTitle: 'Apply Current Settings to Existing CLI Chats',
      actApplyExistingDesc: 'Applies current read, archive, and sort-to-bottom settings across all already imported CLI sessions.',
      actApplyExistingBtn: 'Apply to Existing',
      actHideTitle: 'Hide All CLI Chats (Archive)',
      actHideDesc: 'Marks all imported CLI conversations as archived to hide them from the main sidebar without deleting data.',
      actHideBtn: 'Hide All (Archive)',
      actShowTitle: 'Show All CLI Chats (Unarchive)',
      actShowDesc: 'Unarchives all imported CLI conversations so they reappear in the main sidebar.',
      actShowBtn: 'Show All (Unarchive)',
      actReadTitle: 'Mark All CLI Chats as Read',
      actReadDesc: 'Updates read timestamps in place to clear unread indicators without changing UUIDs.',
      actReadBtn: 'Mark All Read',
      actSortBottomTitle: 'Sort All Existing CLI Chats to Bottom',
      actSortBottomDesc: 'Applies the configured year offset via atomic Hot-Replace so existing CLI chats sink below native chats.',
      actSortBottomBtn: 'Sort to Bottom',
      actRestoreTsTitle: 'Restore Original Timestamps',
      actRestoreTsDesc: 'Reverses sort-to-bottom using the source CLI database timestamps.',
      actRestoreTsBtn: 'Restore Timestamps',
      actForceSyncTitle: 'Force One-Shot Sync Now',
      actForceSyncDesc: 'Triggers an immediate sync pass even when background auto-sync is paused.',
      actForceSyncBtn: 'Run Sync Now',
      actPruneTitle: 'Preview & Prune Clones Not Matching Filters',
      actPruneDesc: 'Previews exact counts before removing anything. Removes App clones only (never touches CLI source DBs) and protects pinned, starred, and diverged chats.',
      actPruneBtn: 'Preview & Prune Filtered',
      actRemoveAllTitle: 'Clear All Imported Clones (Keep Protected)',
      actRemoveAllDesc: 'Previews counts before clearing imported App clones (protects pinned, starred, and diverged chats). Source CLI files stay untouched and will not re-import.',
      actRemoveAllBtn: 'Preview & Clear All Clones',
      pruneNoneFound: 'No unprotected imported clones match removal criteria',
      pruneConfirmHeader: '[Safe Cleanup Confirmation — Original CLI files are NEVER deleted]',
      pruneConfirmStats: 'App clones to remove: {prune}\nWill keep: {keep} (protected & skipped: {prot})\nTotal currently imported in App: {total}',
      pruneConfirmReasons: 'Filter breakdown: {reasons}',
      pruneConfirmAsk: 'Proceed with removing these App clones?',
      secLastAction: 'Last Action Result & Sidecar Status',
      noActionYet: 'No batch action has been run yet.',
      histAll: 'All states',
      histVisible: 'Visible',
      histArchived: 'Archived',
      histDeleted: 'Deleted in App',
      histAllProj: 'All projects',
      selHide: 'Hide',
      selShow: 'Show',
      selRead: 'Mark Read',
      selSort: 'Sort Bottom',
      selClear: 'Clear',
      unsavedChanges: 'You have unsaved configuration changes',
      discard: 'Discard',
      saveApply: 'Save & Hot-Apply',
      pickProjectPlaceholder: 'Pick an existing App project…',
      searchPlaceholder: 'Search title, UUID, project…',
      statusRunning: 'Sidecar Running',
      statusPaused: 'Auto-Sync Paused',
      statusStopped: 'Sidecar Stopped',
      syncErrorPrefix: 'Sync failed: ',
      limitReached: 'Import limit reached: {n} new conversation(s) waiting.',
      limitEvicted: '{n} older imported conversation(s) removed to stay within the limit.',
      modeSidecar: 'Antigravity Pane',
      modeStandalone: 'Local Browser',
      savedOk: 'Saved. Running sidecar will hot-reload on its next cycle.',
      resetOk: 'Configuration reset to defaults.',
      resetConfirm: 'Reset all sync settings back to default values?',
      actionRunning: 'Running action…',
      actionDone: 'Action completed',
      actionQueued: 'Action accepted by sidecar and running in background…',
      actionFailed: 'Action failed',
      openConv: 'Open',
      untitled: '(Untitled)',
      stepsUnit: 'steps',
      badgeVisible: 'Visible',
      badgeArchived: 'Archived',
      badgeDeleted: 'Deleted',
      badgeRead: 'Read',
      badgeBottom: 'Bottom',
      emptyHistory: 'No synced CLI conversations match the current filter.',
      selectedPrefix: 'Selected',
      selectedSuffix: 'conversations',
      showingPrefix: 'Showing',
      showingOf: '/',
      showingSuffix: '',
      errDedicatedRequired: 'Dedicated target project ID is required when routing mode is "dedicated".',
      errRegexInvalid: 'Invalid regular expression: ',
      errSaveFailed: 'Failed to save settings: ',
      errLoadFailed: 'Failed to load state: ',
    },
  };

  function safeStorageGet(key) {
    try {
      return window.localStorage.getItem(key);
    } catch {
      return null;
    }
  }

  function safeStorageSet(key, val) {
    try {
      window.localStorage.setItem(key, val);
    } catch {
      // Sandboxed iframe may disallow localStorage
    }
  }

  const storedLang = safeStorageGet('cli_sync_ui_lang');
  const defaultLang =
    storedLang === 'zh' || storedLang === 'en'
      ? storedLang
      : String(navigator.language || '').toLowerCase().startsWith('zh')
      ? 'zh'
      : 'en';

  const appState = {
    lang: defaultLang,
    tab: 'general',
    serverConfig: null,
    draft: null,
    projects: [],
    status: null,
    summary: null,
    mode: 'standalone',
    canOpenConversation: false,
    importedItems: [],
    importedFiltered: 0,
    importedTotal: 0,
    selectedIds: new Set(),
    busyAction: false,
    saving: false,
    pendingRequestId: null,
    stateReqSeq: 0,
    stateLoadsInFlight: 0,
    importedReqSeq: 0,
    importedAbort: null,
    searchDebounce: null,
    toastTimer: null,
    pollTimer: null,
    themeObserver: null,
  };

  const $ = (id) => document.getElementById(id);
  const t = (key) => (I18N[appState.lang] && I18N[appState.lang][key]) || I18N.en[key] || key;

  function deepClone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  // ---------- Theme sync with Antigravity Host ----------
  function syncThemeFromHost() {
    const hostBg = document.documentElement.style.getPropertyValue('--background').trim();
    if (!hostBg) {
      document.documentElement.removeAttribute('data-theme');
      return;
    }
    const probe = document.createElement('span');
    probe.style.position = 'absolute';
    probe.style.visibility = 'hidden';
    probe.style.color = 'var(--background)';
    document.documentElement.appendChild(probe);
    const computed = getComputedStyle(probe).color;
    probe.remove();
    const nums = (computed.match(/[\d.]+/g) || []).map(Number);
    if (nums.length < 3) return;
    const scale = computed.startsWith('color(') ? 1 : 255;
    const [r, g, b] = nums.slice(0, 3).map((v) => v / scale);
    const lum = 0.2126 * r + 0.7152 * g + 0.0722 * b;
    document.documentElement.dataset.theme = lum < 0.5 ? 'dark' : 'light';
  }

  function startThemeObserver() {
    if (appState.themeObserver || typeof MutationObserver === 'undefined') return;
    appState.themeObserver = new MutationObserver(syncThemeFromHost);
    appState.themeObserver.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['style'],
    });
  }

  syncThemeFromHost();
  startThemeObserver();

  // ---------- Secure API Fetch ----------
  function getCsrfMetaToken() {
    const meta = document.querySelector('meta[name="sidecar-csrf"]');
    return meta ? (meta.getAttribute('content') || '').trim() : '';
  }

  async function apiFetch(path, options = {}) {
    const opts = { ...options };
    const headers = new Headers(opts.headers || {});
    const metaToken = getCsrfMetaToken();
    if (metaToken && !headers.has('X-Sidecar-Token')) {
      headers.set('X-Sidecar-Token', metaToken);
    }
    if (opts.body !== undefined && !headers.has('Content-Type')) {
      headers.set('Content-Type', 'application/json');
    }
    opts.headers = headers;

    const fetcher =
      window.sidecar && typeof window.sidecar.fetch === 'function'
        ? window.sidecar.fetch.bind(window.sidecar)
        : window.fetch.bind(window);
    const res = await fetcher(path, opts);
    let data = null;
    try {
      data = await res.json();
    } catch {
      data = { ok: false, error: `HTTP ${res.status}` };
    }
    return { status: res.status, ok: res.ok, data };
  }

  // ---------- Toast ----------
  function showToast(msg, isError = false) {
    const el = $('toast');
    el.textContent = String(msg || '');
    el.classList.toggle('toast-error', Boolean(isError));
    el.classList.remove('hidden');
    if (appState.toastTimer) clearTimeout(appState.toastTimer);
    appState.toastTimer = setTimeout(() => {
      el.classList.add('hidden');
    }, isError ? 5200 : 3200);
  }

  // ---------- i18n Rendering ----------
  function applyI18n() {
    document.documentElement.lang = appState.lang === 'zh' ? 'zh-Hant' : 'en';
    document.querySelectorAll('[data-i18n]').forEach((el) => {
      const key = el.getAttribute('data-i18n');
      if (key) el.textContent = t(key);
    });
    $('btn-lang').textContent = appState.lang === 'zh' ? 'EN' : '繁中';
    $('hist-search').placeholder = t('searchPlaceholder');
    renderProjectDropdowns();
    renderStatusHeader();
    renderLastAction();
    renderHistoryList();
  }

  // ---------- Dirty Checking ----------
  function isDirty() {
    if (!appState.serverConfig || !appState.draft) return false;
    return JSON.stringify(appState.serverConfig) !== JSON.stringify(appState.draft);
  }

  function updateSaveBar() {
    $('save-bar').classList.toggle('hidden', !isDirty());
  }

  // ---------- Chip Helpers ----------
  function renderChipList(containerId, values, onRemove) {
    const wrap = $(containerId);
    wrap.textContent = '';
    for (const val of values) {
      const chip = document.createElement('span');
      chip.className = 'chip';

      const text = document.createElement('span');
      text.className = 'chip-text';
      text.textContent = val;
      chip.appendChild(text);

      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'chip-remove';
      btn.setAttribute('aria-label', `Remove ${val}`);
      btn.textContent = '×';
      btn.addEventListener('click', () => onRemove(val));
      chip.appendChild(btn);

      wrap.appendChild(chip);
    }
  }

  function addUniqueString(arr, value) {
    const v = String(value || '').trim();
    if (!v || arr.includes(v)) return false;
    arr.push(v);
    return true;
  }

  function linesToList(text) {
    const out = [];
    for (const raw of String(text || '').split(/\r?\n/)) {
      const line = raw.trim();
      if (line && !out.includes(line)) out.push(line);
    }
    return out;
  }

  function validateRegexLines(patterns) {
    for (const pat of patterns) {
      try {
        // eslint-disable-next-line no-new
        new RegExp(pat);
      } catch (err) {
        return `${pat} (${err.message})`;
      }
    }
    return '';
  }

  function updateRegexValidationUI() {
    const box = $('regex-validation-msg');
    if (!appState.draft) return '';
    const bad = validateRegexLines(appState.draft.filters.exclude_title_regex);
    if (bad) {
      box.textContent = t('errRegexInvalid') + bad;
      box.classList.remove('hidden');
    } else {
      box.textContent = '';
      box.classList.add('hidden');
    }
    return bad;
  }

  // ---------- Populate Controls from Draft ----------
  function renderProjectDropdowns() {
    const populateSelect = (selectEl, firstLabel, includeStandalone = false) => {
      if (!selectEl) return;
      const prev = selectEl.value;
      selectEl.textContent = '';

      const defOpt = document.createElement('option');
      defOpt.value = '';
      defOpt.textContent = firstLabel;
      selectEl.appendChild(defOpt);

      if (includeStandalone) {
        const stOpt = document.createElement('option');
        stOpt.value = 'outside-of-project';
        stOpt.textContent = 'Standalone (outside-of-project)';
        selectEl.appendChild(stOpt);
      }

      for (const proj of appState.projects) {
        const opt = document.createElement('option');
        opt.value = proj.id;
        opt.textContent = `${proj.name} (${proj.id})`;
        selectEl.appendChild(opt);
      }
      if (prev && Array.from(selectEl.options).some((o) => o.value === prev)) {
        selectEl.value = prev;
      }
    };

    populateSelect($('cfg-dedicated_project_select'), t('pickProjectPlaceholder'), false);
    populateSelect($('pick-include_projects'), t('pickProjectPlaceholder'), true);
    populateSelect($('pick-exclude_projects'), t('pickProjectPlaceholder'), true);

    const histProj = $('hist-project');
    const prevHist = histProj.value;
    histProj.textContent = '';
    const allOpt = document.createElement('option');
    allOpt.value = 'all';
    allOpt.textContent = t('histAllProj');
    histProj.appendChild(allOpt);
    const stOpt = document.createElement('option');
    stOpt.value = 'outside-of-project';
    stOpt.textContent = 'Standalone';
    histProj.appendChild(stOpt);
    for (const proj of appState.projects) {
      const opt = document.createElement('option');
      opt.value = proj.id;
      opt.textContent = proj.name;
      histProj.appendChild(opt);
    }
    if (prevHist && Array.from(histProj.options).some((o) => o.value === prevHist)) {
      histProj.value = prevHist;
    }

    if (appState.draft) {
      const dp = appState.draft.dedicated_project_id || '';
      const sel = $('cfg-dedicated_project_select');
      if (Array.from(sel.options).some((o) => o.value === dp)) {
        sel.value = dp;
      } else {
        sel.value = '';
      }
    }
  }

  function renderForm() {
    const cfg = appState.draft;
    if (!cfg) return;

    const boolIds = [
      'enabled',
      'auto_mark_read',
      'inbox_auto_resolve',
      'sort_to_bottom',
      'restore_display_timestamps',
      'archive_on_import',
      'fallback_unmatched_to_standalone',
      'copy_brain',
      'auto_title',
      'hot_reload',
      'include_active',
      'reimport_deleted',
    ];
    for (const key of boolIds) {
      const el = $(`cfg-${key}`);
      if (el) el.checked = Boolean(cfg[key]);
    }

    // Typed text reaches the draft with the `change` event; until then the field is left alone.
    const setText = (id, value) => {
      const el = $(id);
      if (document.activeElement !== el) el.value = String(value);
    };
    setText('cfg-sort_to_bottom_years', cfg.sort_to_bottom_years);
    $('cfg-sort_to_bottom_years_range').value = String(cfg.sort_to_bottom_years);
    setText('cfg-interval', cfg.interval);
    $('cfg-project_routing').value = cfg.project_routing;
    setText('cfg-dedicated_project_id', cfg.dedicated_project_id || '');

    const sel = $('cfg-dedicated_project_select');
    if (Array.from(sel.options).some((o) => o.value === cfg.dedicated_project_id)) {
      sel.value = cfg.dedicated_project_id;
    } else {
      sel.value = '';
    }

    $('row-fallback-standalone').classList.toggle('hidden', cfg.project_routing !== 'match');
    $('row-dedicated-project').classList.toggle('hidden', cfg.project_routing !== 'dedicated');

    renderChipList('chips-import_tags', cfg.import_tags, (val) => {
      cfg.import_tags = cfg.import_tags.filter((x) => x !== val);
      renderForm();
    });

    const f = cfg.filters;
    $('flt-exclude_non_interactive').checked = Boolean(f.exclude_non_interactive);
    setText('flt-min_steps', f.min_steps);
    setText('flt-max_age_days', f.max_age_days ?? 0);
    setText('flt-max_imported_total', f.max_imported_total ?? 0);

    const modes = Array.isArray(f.interaction_modes) ? f.interaction_modes : [];
    if (modes.length === 1 && modes[0] === 1) {
      $('flt-interaction-preset').value = 'interactive';
    } else if (modes.length === 1 && modes[0] === 2) {
      $('flt-interaction-preset').value = 'non_interactive';
    } else {
      $('flt-interaction-preset').value = 'all';
    }

    renderChipList('chips-include_projects', f.include_projects, (val) => {
      f.include_projects = f.include_projects.filter((x) => x !== val);
      renderForm();
    });
    renderChipList('chips-exclude_projects', f.exclude_projects, (val) => {
      f.exclude_projects = f.exclude_projects.filter((x) => x !== val);
      renderForm();
    });

    const syncTextarea = (id, arr) => {
      const el = $(id);
      if (document.activeElement !== el) {
        el.value = (arr || []).join('\n');
      }
    };
    syncTextarea('flt-include_workspace_patterns', f.include_workspace_patterns);
    syncTextarea('flt-exclude_workspace_patterns', f.exclude_workspace_patterns);
    syncTextarea('flt-exclude_title_regex', f.exclude_title_regex);

    updateRegexValidationUI();
    updateSaveBar();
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

  // Alert regions are announced on every change, so a poll must not rewrite equal text.
  function setNotice(id, text) {
    const box = $(id);
    if (box.textContent !== text) box.textContent = text;
    box.classList.toggle('hidden', !text);
  }

  function renderStatusHeader() {
    const st = appState.status;
    const problems = describeSyncProblems(st && st.raw);
    setNotice('sync-error-alert', problems.error);
    setNotice('limit-notice', problems.limit);
    const badge = $('sidecar-badge');
    const badgeText = $('sidecar-badge-text');
    const lsBadge = $('ls-badge');
    const modeBadge = $('mode-badge');

    modeBadge.textContent = appState.mode === 'sidecar' ? t('modeSidecar') : t('modeStandalone');

    if (!st) return;
    const raw = st.raw || {};
    badge.className = 'badge';
    if (st.running && appState.serverConfig && appState.serverConfig.enabled === false) {
      badge.classList.add('badge-warn');
      badgeText.textContent = t('statusPaused');
    } else if (st.running) {
      badge.classList.add('badge-ok');
      badgeText.textContent = t('statusRunning');
    } else {
      badge.classList.add('badge-muted');
      badgeText.textContent = t('statusStopped');
    }

    lsBadge.classList.toggle('hidden', !Boolean(raw.has_ls_env));

    const summary = appState.summary || {};
    $('stat-total').textContent = String(summary.total_synced ?? '-');
    $('stat-visible').textContent = String(summary.active_in_app ?? '-');
    $('stat-archived').textContent = String(summary.archived ?? '-');
    $('stat-cli').textContent = String(summary.cli_source_dbs ?? '-');
    $('tab-history-count').textContent = String(summary.total_synced ?? 0);
  }

  function renderLastAction() {
    const box = $('last-action-box');
    const raw = (appState.status && appState.status.raw) || {};
    const la = raw.last_action;
    if (!la || typeof la !== 'object') {
      box.textContent = t('noActionYet');
      return;
    }
    const parts = [];
    if (la.action) parts.push(`action: ${la.action}`);
    if (la.status) parts.push(`status: ${la.status}`);
    if (la.completed_at) parts.push(`at: ${formatLocalTime(la.completed_at)}`);
    if (la.message) parts.push(`\n${la.message}`);
    if (la.stats && typeof la.stats === 'object') {
      const pairs = Object.entries(la.stats)
        .map(([k, v]) => `${k}=${v}`)
        .join(', ');
      if (pairs) parts.push(`\nstats: ${pairs}`);
    }
    box.textContent = parts.join('  |  ');
  }

  function formatLocalTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toLocaleString();
  }

  // ---------- History Rendering (100% DOM-safe via textContent/createElement) ----------
  function renderSelectionBar() {
    const count = appState.selectedIds.size;
    const bar = $('selection-bar');
    bar.classList.toggle('hidden', count === 0);
    $('selection-count').textContent = `${t('selectedPrefix')} ${count} ${t('selectedSuffix')}`;
  }

  function renderHistoryList() {
    const list = $('history-list');
    list.textContent = '';

    $('hist-summary-text').textContent = `${t('showingPrefix')} ${appState.importedItems.length} ${t('showingOf')} ${appState.importedFiltered} ${t('showingSuffix')}`.trim();

    const visibleIds = appState.importedItems.map((i) => i.cli_uuid);
    const allChecked =
      visibleIds.length > 0 && visibleIds.every((id) => appState.selectedIds.has(id));
    $('hist-select-all').checked = allChecked;

    if (appState.importedItems.length === 0) {
      const empty = document.createElement('div');
      empty.className = 'hist-empty';
      empty.textContent = t('emptyHistory');
      list.appendChild(empty);
      renderSelectionBar();
      return;
    }

    for (const item of appState.importedItems) {
      const row = document.createElement('div');
      row.className = 'hist-row';
      row.setAttribute('role', 'listitem');

      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.className = 'hist-check';
      cb.checked = appState.selectedIds.has(item.cli_uuid);
      cb.setAttribute('aria-label', item.title || item.cli_uuid);
      cb.addEventListener('change', () => {
        if (cb.checked) appState.selectedIds.add(item.cli_uuid);
        else appState.selectedIds.delete(item.cli_uuid);
        renderSelectionBar();
      });
      row.appendChild(cb);

      const body = document.createElement('div');
      body.className = 'hist-body';

      const titleRow = document.createElement('div');
      titleRow.className = 'hist-title-row';

      const title = document.createElement('div');
      title.className = 'hist-title';
      title.textContent = item.title || t('untitled');
      title.title = `${item.title || t('untitled')}\nCLI: ${item.cli_uuid}\nApp: ${item.app_uuid}`;
      titleRow.appendChild(title);

      if (appState.canOpenConversation && item.app_db_exists && item.app_uuid) {
        const openBtn = document.createElement('button');
        openBtn.type = 'button';
        openBtn.className = 'btn btn-ghost btn-xs';
        openBtn.textContent = t('openConv');
        openBtn.addEventListener('click', () => {
          if (window.sidecar && window.sidecar.ui && window.sidecar.ui.toggleConversation) {
            window.sidecar.ui.toggleConversation(item.app_uuid);
          }
        });
        titleRow.appendChild(openBtn);
      }

      body.appendChild(titleRow);

      const meta = document.createElement('div');
      meta.className = 'hist-meta';

      const stBadge = document.createElement('span');
      stBadge.className =
        item.state === 'visible'
          ? 'badge badge-ok'
          : item.state === 'archived'
          ? 'badge badge-warn'
          : 'badge badge-muted';
      stBadge.textContent =
        item.state === 'visible'
          ? t('badgeVisible')
          : item.state === 'archived'
          ? t('badgeArchived')
          : t('badgeDeleted');
      meta.appendChild(stBadge);

      if (item.read_hint) {
        const rBadge = document.createElement('span');
        rBadge.className = 'badge badge-subtle';
        rBadge.textContent = t('badgeRead');
        meta.appendChild(rBadge);
      }

      if (item.sorted_bottom) {
        const bBadge = document.createElement('span');
        bBadge.className = 'badge badge-subtle';
        bBadge.textContent = t('badgeBottom');
        meta.appendChild(bBadge);
      }

      const projSpan = document.createElement('span');
      projSpan.textContent = item.project_label;
      meta.appendChild(projSpan);

      const stepsSpan = document.createElement('span');
      stepsSpan.textContent = `${item.steps} ${t('stepsUnit')}`;
      meta.appendChild(stepsSpan);

      if (item.updated_at) {
        const timeSpan = document.createElement('span');
        timeSpan.textContent = formatLocalTime(item.updated_at);
        meta.appendChild(timeSpan);
      }

      body.appendChild(meta);
      row.appendChild(body);
      list.appendChild(row);
    }

    renderSelectionBar();
  }

  // ---------- Data Loading ----------
  // A response is applied only when it is still the latest request and no save/reset
  // completed after it was sent (both advance `stateReqSeq`); anything older would roll
  // the form back. Background polls (`fromPoll`) never stack on a pending request and
  // never raise error toasts.
  async function loadState({ preserveDraft = true, fromPoll = false } = {}) {
    if (fromPoll && appState.stateLoadsInFlight > 0) return;
    const reqSeq = ++appState.stateReqSeq;
    appState.stateLoadsInFlight += 1;
    try {
      const { ok, data } = await apiFetch('/api/state', { method: 'GET' });
      if (reqSeq !== appState.stateReqSeq) return;
      if (!ok || !data) {
        if (!fromPoll) {
          showToast(t('errLoadFailed') + (data && data.error ? data.error : 'HTTP error'), true);
        }
        return;
      }
      const hadDirty = preserveDraft && isDirty();
      appState.mode = data.mode || 'standalone';
      appState.canOpenConversation = Boolean(data.can_open_conversation);
      appState.projects = Array.isArray(data.projects) ? data.projects : [];
      appState.status = data.status || null;
      appState.summary = data.summary || null;
      appState.serverConfig = deepClone(data.config);
      if (!hadDirty || !appState.draft) {
        appState.draft = deepClone(data.config);
      }

      $('config-path-label').textContent = data.config_path || '';

      const alertEl = $('config-alert');
      const errText =
        data.config_parse_error ||
        (data.status && data.status.raw && data.status.raw.config_error) ||
        '';
      if (errText) {
        alertEl.textContent = errText;
        alertEl.classList.remove('hidden');
      } else {
        alertEl.textContent = '';
        alertEl.classList.add('hidden');
      }

      // Check if a pending background action just completed. `recent_actions` is only
      // written by newer daemons; it keeps a result findable after a later action has
      // already replaced `last_action`.
      if (appState.pendingRequestId && data.status && data.status.raw) {
        const rawSt = data.status.raw;
        let matched = null;
        if (rawSt.last_action && rawSt.last_action.request_id === appState.pendingRequestId) {
          matched = rawSt.last_action;
        } else if (Array.isArray(rawSt.recent_actions)) {
          matched =
            rawSt.recent_actions.find((a) => a && a.request_id === appState.pendingRequestId) || null;
        }
        if (matched) {
          appState.pendingRequestId = null;
          showToast(
            matched.status === 'error'
              ? `${t('actionFailed')}: ${matched.message || ''}`
              : `${t('actionDone')}: ${matched.message || matched.action}`,
            matched.status === 'error'
          );
          loadImported();
        }
      }

      renderProjectDropdowns();
      renderStatusHeader();
      renderLastAction();
      if (!hadDirty) renderForm();
      else updateSaveBar();
    } catch (err) {
      if (reqSeq === appState.stateReqSeq && !fromPoll) {
        showToast(t('errLoadFailed') + err.message, true);
      }
    } finally {
      appState.stateLoadsInFlight -= 1;
    }
  }

  async function loadImported() {
    const reqSeq = ++appState.importedReqSeq;
    if (appState.importedAbort) {
      try {
        appState.importedAbort.abort();
      } catch {
        // Ignore abort errors
      }
      appState.importedAbort = null;
    }
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    appState.importedAbort = controller;

    const params = new URLSearchParams();
    const q = $('hist-search').value.trim();
    const state = $('hist-state').value;
    const proj = $('hist-project').value;
    if (q) params.set('q', q);
    if (state && state !== 'all') params.set('state', state);
    if (proj && proj !== 'all') params.set('project', proj);
    params.set('limit', '250');

    try {
      const fetchOpts = controller ? { method: 'GET', signal: controller.signal } : { method: 'GET' };
      const { ok, data } = await apiFetch(`/api/imported?${params.toString()}`, fetchOpts);
      if (reqSeq !== appState.importedReqSeq || !ok || !data) return;
      appState.importedItems = Array.isArray(data.items) ? data.items : [];
      appState.importedFiltered = Number(data.filtered || 0);
      appState.importedTotal = Number(data.total || 0);
      // Prune stale selected IDs when viewing unfiltered full page so Set cannot grow unbounded
      if (!q && state === 'all' && proj === 'all' && appState.importedItems.length >= appState.importedTotal) {
        const aliveIds = new Set(appState.importedItems.map((i) => i.cli_uuid));
        for (const sid of Array.from(appState.selectedIds)) {
          if (!aliveIds.has(sid)) appState.selectedIds.delete(sid);
        }
      }
      if (data.counts) {
        appState.summary = { ...(appState.summary || {}), ...data.counts };
        renderStatusHeader();
      }
      renderHistoryList();
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      // Ignore transient poll error
    } finally {
      if (appState.importedAbort === controller) {
        appState.importedAbort = null;
      }
    }
  }

  // ---------- Save & Reset ----------
  // Save, reset and batch actions exclude each other: `saving` covers a save/reset in
  // flight, `busyAction` a batch action. Only an action that already holds
  // `busyAction` may save (its implicit "save the form first" step).
  async function saveConfig({ allowDuringAction = false } = {}) {
    if (!appState.draft || appState.saving || (!allowDuringAction && appState.busyAction)) {
      return false;
    }
    if (
      appState.draft.project_routing === 'dedicated' &&
      !String(appState.draft.dedicated_project_id || '').trim()
    ) {
      showToast(t('errDedicatedRequired'), true);
      return false;
    }
    const regexErr = updateRegexValidationUI();
    if (regexErr) {
      showToast(t('errRegexInvalid') + regexErr, true);
      return false;
    }

    appState.saving = true;
    const btn = $('btn-save');
    btn.disabled = true;
    try {
      const { ok, data } = await apiFetch('/api/config', {
        method: 'PUT',
        body: JSON.stringify(appState.draft),
      });
      if (!ok || !data || !data.ok) {
        showToast(t('errSaveFailed') + (data && data.error ? data.error : 'error'), true);
        return false;
      }
      appState.stateReqSeq += 1; // discard state snapshots requested before this save
      appState.serverConfig = deepClone(data.config);
      appState.draft = deepClone(data.config);
      renderForm();
      renderStatusHeader();
      showToast(t('savedOk'));
      return true;
    } catch (err) {
      showToast(t('errSaveFailed') + err.message, true);
      return false;
    } finally {
      appState.saving = false;
      btn.disabled = false;
    }
  }

  async function resetConfig() {
    if (appState.saving || appState.busyAction) return;
    if (!window.confirm(t('resetConfirm'))) return;
    appState.saving = true;
    const resetBtn = $('btn-reset');
    if (resetBtn) resetBtn.disabled = true;
    try {
      const { ok, data } = await apiFetch('/api/config/reset', { method: 'POST', body: '{}' });
      if (!ok || !data || !data.ok) {
        showToast(t('errSaveFailed') + (data && data.error ? data.error : 'error'), true);
        return;
      }
      appState.stateReqSeq += 1; // discard state snapshots requested before this reset
      appState.serverConfig = deepClone(data.config);
      appState.draft = deepClone(data.config);
      renderForm();
      renderStatusHeader();
      showToast(t('resetOk'));
    } catch (err) {
      showToast(t('errSaveFailed') + err.message, true);
    } finally {
      appState.saving = false;
      if (resetBtn) resetBtn.disabled = false;
    }
  }

  // ---------- Batch Actions ----------
  function setActionButtonsDisabled(disabled) {
    document
      .querySelectorAll('[data-action], [data-sel-action], #btn-sync-now, #btn-prune-filtered, #btn-remove-imported')
      .forEach((btn) => {
        btn.disabled = disabled;
      });
  }

  function applyQuickPreset(presetName) {
    if (!appState.draft) return;
    if (!appState.draft.filters) appState.draft.filters = {};
    if (presetName === 'clean_standalone') {
      appState.draft.project_routing = 'standalone';
      appState.draft.sort_to_bottom = false;
      appState.draft.auto_mark_read = true;
      appState.draft.filters.exclude_non_interactive = true;
      if (
        Array.isArray(appState.draft.filters.interaction_modes) &&
        appState.draft.filters.interaction_modes.length === 1 &&
        appState.draft.filters.interaction_modes[0] === 2
      ) {
        appState.draft.filters.interaction_modes = [];
      }
    } else if (presetName === 'project_bottom') {
      appState.draft.project_routing = 'match';
      appState.draft.sort_to_bottom = true;
      appState.draft.restore_display_timestamps = true;
      appState.draft.auto_mark_read = true;
      appState.draft.filters.exclude_non_interactive = true;
      if (
        Array.isArray(appState.draft.filters.interaction_modes) &&
        appState.draft.filters.interaction_modes.length === 1 &&
        appState.draft.filters.interaction_modes[0] === 2
      ) {
        appState.draft.filters.interaction_modes = [];
      }
    }
    renderForm();
    showToast(t('presetAppliedToast'));
  }

  // Runs one action request and the follow-up refresh. The caller holds `busyAction`
  // and handles errors.
  async function _executeActionLocked(action, extraParams = {}) {
    showToast(t('actionRunning'));

    const params = { ...extraParams };
    if (action === 'apply_sort_to_bottom' && params.sort_to_bottom === undefined) {
      params.sort_to_bottom = true;
    }
    if (action === 'apply_existing' && params.sync_archive === undefined) {
      params.sync_archive = true;
    }
    if (appState.draft) {
      if (action === 'apply_sort_to_bottom' || action === 'apply_existing') {
        params.sort_to_bottom_years = appState.draft.sort_to_bottom_years;
      }
      if (action === 'mark_imported_read' || action === 'apply_existing') {
        params.inbox_auto_resolve = Boolean(appState.draft.inbox_auto_resolve);
      }
      if (action === 'apply_existing') {
        params.sort_to_bottom = Boolean(appState.draft.sort_to_bottom);
      }
    }

    const { ok, data } = await apiFetch('/api/action', {
      method: 'POST',
      body: JSON.stringify({ action, params }),
    });

    if (!ok || !data || !data.ok) {
      const msg = (data && (data.error || (data.result && data.result.message))) || 'failed';
      showToast(`${t('actionFailed')}: ${msg}`, true);
      return;
    }

    if (data.pending) {
      appState.pendingRequestId = data.request_id || null;
      showToast(t('actionQueued'));
    } else {
      const detail =
        (data.result && data.result.message) || data.message || action;
      const viaNote = data.via === 'cli_fallback' ? ' (CLI fallback)' : '';
      showToast(`${t('actionDone')}${viaNote}: ${detail}`);
    }

    if (extraParams.ids) {
      appState.selectedIds.clear();
      renderSelectionBar();
    }
    await loadState({ preserveDraft: true });
    await loadImported();
  }

  async function runTwoStepPrune(removeAll) {
    if (appState.busyAction || appState.saving) return;
    appState.busyAction = true;
    setActionButtonsDisabled(true);
    try {
      if (!removeAll && isDirty()) {
        const savedOk = await saveConfig({ allowDuringAction: true });
        if (!savedOk) return;
      }
      const { ok, data } = await apiFetch('/api/action', {
        method: 'POST',
        body: JSON.stringify({
          action: 'preview_prune',
          params: removeAll ? { remove_all: true } : {},
        }),
      });
      if (!ok || !data || !data.ok || !data.result || !data.result.stats) {
        const msg = (data && (data.error || (data.result && data.result.message))) || 'failed';
        showToast(`${t('actionFailed')}: ${msg}`, true);
        return;
      }
      const previewStats = data.result.stats;

      const wouldPrune = Number(previewStats.would_prune || 0);
      const wouldKeep = Number(previewStats.would_keep || 0);
      const prot = Number(previewStats.protected || 0);
      const total = Number(previewStats.total_alive || 0);
      if (wouldPrune <= 0) {
        showToast(`${t('pruneNoneFound')} (${wouldKeep} / ${total}, protected=${prot}).`);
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

      await _executeActionLocked(removeAll ? 'remove_imported' : 'prune_filtered', {});
    } catch (err) {
      showToast(`${t('actionFailed')}: ${err.message}`, true);
    } finally {
      appState.busyAction = false;
      setActionButtonsDisabled(false);
    }
  }

  async function runAction(action, extraParams = {}) {
    if (appState.busyAction || appState.saving) return;
    appState.busyAction = true;
    setActionButtonsDisabled(true);
    try {
      if (action === 'apply_existing' && isDirty()) {
        const savedOk = await saveConfig({ allowDuringAction: true });
        if (!savedOk) return;
      }
      await _executeActionLocked(action, extraParams);
    } catch (err) {
      showToast(`${t('actionFailed')}: ${err.message}`, true);
    } finally {
      appState.busyAction = false;
      setActionButtonsDisabled(false);
    }
  }

  // ---------- Background work lifecycle ----------
  function startStatusPoll() {
    if (appState.pollTimer) return;
    // Periodic lightweight status poll while visible (never stacked on a pending request)
    appState.pollTimer = setInterval(() => {
      if (document.visibilityState === 'visible') {
        loadState({ preserveDraft: true, fromPoll: true });
      }
    }, POLL_MS);
  }

  // The page is going away: either unloading or being parked in the back/forward cache.
  function stopBackgroundWork() {
    if (appState.pollTimer) {
      clearInterval(appState.pollTimer);
      appState.pollTimer = null;
    }
    if (appState.toastTimer) {
      clearTimeout(appState.toastTimer);
      appState.toastTimer = null;
      // Its timer is gone, so do not leave the toast on screen for a later restore.
      $('toast').classList.add('hidden');
    }
    if (appState.searchDebounce) {
      clearTimeout(appState.searchDebounce);
      appState.searchDebounce = null;
    }
    if (appState.importedAbort) {
      try {
        appState.importedAbort.abort();
      } catch {
        // Ignore
      }
      appState.importedAbort = null;
    }
    if (appState.themeObserver) {
      appState.themeObserver.disconnect();
      appState.themeObserver = null;
    }
  }

  // A page restored from the back/forward cache does not run its boot code again:
  // re-arm what `pagehide` stopped and refresh the data that went stale meanwhile.
  function resumeBackgroundWork() {
    syncThemeFromHost();
    startThemeObserver();
    startStatusPoll();
    loadState({ preserveDraft: true });
    loadImported();
  }

  // ---------- Event Bindings ----------
  function bindEvents() {
    // Tabs
    document.querySelectorAll('.tab').forEach((btn) => {
      btn.addEventListener('click', () => {
        const nextTab = btn.getAttribute('data-tab');
        if (!nextTab) return;
        appState.tab = nextTab;
        document.querySelectorAll('.tab').forEach((b) => {
          const active = b.getAttribute('data-tab') === nextTab;
          b.classList.toggle('active', active);
          b.setAttribute('aria-selected', active ? 'true' : 'false');
        });
        document.querySelectorAll('.panel').forEach((p) => {
          p.classList.toggle('active', p.id === `panel-${nextTab}`);
        });
        if (nextTab === 'history') {
          loadImported();
        }
      });
    });

    // Header actions
    $('btn-lang').addEventListener('click', () => {
      appState.lang = appState.lang === 'zh' ? 'en' : 'zh';
      safeStorageSet('cli_sync_ui_lang', appState.lang);
      applyI18n();
    });

    $('btn-refresh').addEventListener('click', () => {
      loadState({ preserveDraft: true });
      loadImported();
    });

    $('btn-sync-now').addEventListener('click', () => runAction('sync_now', { force: true }));

    // Boolean switches
    const boolKeys = [
      'enabled',
      'auto_mark_read',
      'inbox_auto_resolve',
      'sort_to_bottom',
      'restore_display_timestamps',
      'archive_on_import',
      'fallback_unmatched_to_standalone',
      'copy_brain',
      'auto_title',
      'hot_reload',
      'include_active',
      'reimport_deleted',
    ];
    for (const key of boolKeys) {
      $(`cfg-${key}`).addEventListener('change', (e) => {
        if (!appState.draft) return;
        appState.draft[key] = Boolean(e.target.checked);
        updateSaveBar();
      });
    }

    // Quick Presets
    $('btn-preset-standalone').addEventListener('click', () => applyQuickPreset('clean_standalone'));
    $('btn-preset-bottom').addEventListener('click', () => applyQuickPreset('project_bottom'));

    // Numeric fields
    const syncYears = (val) => {
      if (!appState.draft) return;
      const n = Math.min(25, Math.max(1, Math.round(Number(val) || 10)));
      appState.draft.sort_to_bottom_years = n;
      $('cfg-sort_to_bottom_years').value = String(n);
      $('cfg-sort_to_bottom_years_range').value = String(n);
      updateSaveBar();
    };
    $('cfg-sort_to_bottom_years_range').addEventListener('input', (e) => syncYears(e.target.value));
    $('cfg-sort_to_bottom_years').addEventListener('change', (e) => syncYears(e.target.value));

    $('cfg-interval').addEventListener('change', (e) => {
      if (!appState.draft) return;
      const n = Math.min(3600, Math.max(0.5, Number(e.target.value) || 3));
      appState.draft.interval = Math.round(n * 100) / 100;
      $('cfg-interval').value = String(appState.draft.interval);
      updateSaveBar();
    });

    // Project routing
    $('cfg-project_routing').addEventListener('change', (e) => {
      if (!appState.draft) return;
      appState.draft.project_routing = e.target.value;
      renderForm();
    });

    $('cfg-dedicated_project_select').addEventListener('change', (e) => {
      if (!appState.draft || !e.target.value) return;
      appState.draft.dedicated_project_id = e.target.value;
      $('cfg-dedicated_project_id').value = e.target.value;
      updateSaveBar();
    });

    $('cfg-dedicated_project_id').addEventListener('input', (e) => {
      if (!appState.draft) return;
      appState.draft.dedicated_project_id = e.target.value.trim();
      updateSaveBar();
    });

    // Import tags
    const addTag = () => {
      if (!appState.draft) return;
      const raw = $('tag-input').value;
      const parts = raw.split(',').map((s) => s.trim()).filter(Boolean);
      let changed = false;
      for (const p of parts) {
        if (addUniqueString(appState.draft.import_tags, p)) changed = true;
      }
      $('tag-input').value = '';
      if (changed) renderForm();
    };
    $('btn-add-tag').addEventListener('click', addTag);
    $('tag-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ',') {
        e.preventDefault();
        addTag();
      }
    });

    // Filters
    $('flt-exclude_non_interactive').addEventListener('change', (e) => {
      if (!appState.draft) return;
      appState.draft.filters.exclude_non_interactive = Boolean(e.target.checked);
      if (e.target.checked && appState.draft.filters.interaction_modes.length === 1 && appState.draft.filters.interaction_modes[0] === 2) {
        appState.draft.filters.interaction_modes = [];
      }
      renderForm();
    });

    $('flt-interaction-preset').addEventListener('change', (e) => {
      if (!appState.draft) return;
      const v = e.target.value;
      if (v === 'interactive') {
        appState.draft.filters.interaction_modes = [1];
      } else if (v === 'non_interactive') {
        appState.draft.filters.interaction_modes = [2];
        appState.draft.filters.exclude_non_interactive = false;
      } else {
        appState.draft.filters.interaction_modes = [];
      }
      renderForm();
    });

    $('flt-min_steps').addEventListener('change', (e) => {
      if (!appState.draft) return;
      const n = Math.min(10000, Math.max(0, Math.round(Number(e.target.value) || 0)));
      appState.draft.filters.min_steps = n;
      $('flt-min_steps').value = String(n);
      updateSaveBar();
    });

    $('flt-max_age_days').addEventListener('change', (e) => {
      if (!appState.draft) return;
      const n = Math.min(3650, Math.max(0, Math.round(Number(e.target.value) || 0)));
      appState.draft.filters.max_age_days = n;
      $('flt-max_age_days').value = String(n);
      updateSaveBar();
    });

    $('flt-max_imported_total').addEventListener('change', (e) => {
      if (!appState.draft) return;
      const n = Math.min(10000, Math.max(0, Math.round(Number(e.target.value) || 0)));
      appState.draft.filters.max_imported_total = n;
      $('flt-max_imported_total').value = String(n);
      updateSaveBar();
    });

    // Project allowlist/denylist chips
    const bindProjectList = (field) => {
      const pick = $(`pick-${field}`);
      const inp = $(`input-${field}`);
      const add = () => {
        if (!appState.draft) return;
        const val = inp.value.trim() || pick.value.trim();
        if (!val) return;
        if (addUniqueString(appState.draft.filters[field], val)) {
          inp.value = '';
          pick.value = '';
          renderForm();
        }
      };
      pick.addEventListener('change', () => {
        if (pick.value) add();
      });
      $(`btn-add-${field}`).addEventListener('click', add);
      inp.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          add();
        }
      });
    };
    bindProjectList('include_projects');
    bindProjectList('exclude_projects');

    // Textarea filters
    $('flt-include_workspace_patterns').addEventListener('input', (e) => {
      if (!appState.draft) return;
      appState.draft.filters.include_workspace_patterns = linesToList(e.target.value);
      updateSaveBar();
    });
    $('flt-exclude_workspace_patterns').addEventListener('input', (e) => {
      if (!appState.draft) return;
      appState.draft.filters.exclude_workspace_patterns = linesToList(e.target.value);
      updateSaveBar();
    });
    $('flt-exclude_title_regex').addEventListener('input', (e) => {
      if (!appState.draft) return;
      appState.draft.filters.exclude_title_regex = linesToList(e.target.value);
      updateRegexValidationUI();
      updateSaveBar();
    });

    // Save / Discard / Reset
    $('btn-save').addEventListener('click', () => saveConfig());
    $('btn-discard').addEventListener('click', () => {
      if (!appState.serverConfig) return;
      appState.draft = deepClone(appState.serverConfig);
      renderForm();
    });
    $('btn-reset').addEventListener('click', resetConfig);

    // Ctrl/Cmd + S shortcut
    window.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === 's') {
        if (isDirty()) {
          e.preventDefault();
          saveConfig();
        }
      }
    });

    // Batch actions
    document.querySelectorAll('[data-action]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const action = btn.getAttribute('data-action');
        if (!action) return;
        const extra = btn.getAttribute('data-force') === '1' ? { force: true } : {};
        runAction(action, extra);
      });
    });
    $('btn-prune-filtered').addEventListener('click', () => runTwoStepPrune(false));
    $('btn-remove-imported').addEventListener('click', () => runTwoStepPrune(true));

    // History filter & selection
    $('hist-search').addEventListener('input', () => {
      if (appState.searchDebounce) clearTimeout(appState.searchDebounce);
      appState.searchDebounce = setTimeout(() => {
        appState.searchDebounce = null;
        loadImported();
      }, 180);
    });
    $('hist-state').addEventListener('change', loadImported);
    $('hist-project').addEventListener('change', loadImported);

    $('hist-select-all').addEventListener('change', (e) => {
      if (e.target.checked) {
        for (const item of appState.importedItems) appState.selectedIds.add(item.cli_uuid);
      } else {
        for (const item of appState.importedItems) appState.selectedIds.delete(item.cli_uuid);
      }
      renderHistoryList();
    });

    $('btn-clear-sel').addEventListener('click', () => {
      appState.selectedIds.clear();
      renderHistoryList();
    });

    document.querySelectorAll('[data-sel-action]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const action = btn.getAttribute('data-sel-action');
        const ids = Array.from(appState.selectedIds);
        if (!action || ids.length === 0) return;
        runAction(action, { ids });
      });
    });

    startStatusPoll();
    window.addEventListener('pagehide', stopBackgroundWork);
    window.addEventListener('pageshow', (event) => {
      if (event && event.persisted) resumeBackgroundWork();
    });
  }

  // ---------- Boot ----------
  bindEvents();
  applyI18n();
  loadState({ preserveDraft: false }).then(() => {
    loadImported();
  });
})();
