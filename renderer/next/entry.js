'use strict';

// The next view uses the same browser bridge and shared chat store as the
// existing web entry. The store remains the authority for chat state.
require('../web_cc').installWebCc();
const { filterSidebarSessions } = require('../sidebar_filter');
const { uniqueAssistantComposite } = require('../workspace_layout');
const { createSpawnCatalogLoader } = require('../spawn_catalog_loader');
const { createTerminalLibrary } = require('./terminal_library');
const layout = require('./layout');
const pictures = require('./picture');
const { createDesignViewer } = require('./design_viewer');
const { dashboardChoices } = require('./dashboard_choices');
const { createHostedDashboards } = require('./hosted_dashboards');
const hostedPanel = require('../dashboards/modeler-3d');
const { initialDesignRoute, replaceDesignAddress } = require('./design_location');
const { hydrateDesignPreviews, markDashboardLinks, markDesignLinks } = require('./design_links');
const { createImageAttachments } = require('./image_attachments');
const { parseDesignRoute } = require('../../lib/design_routes.cjs');
const { setChatFullScreen } = require('./chat_frame');
const { mountChatCard, NEW_CHAT } = require('./chat_card');
const { mountStageLayout } = require('./stage_layout');
const { mountLimitsView } = require('./limits_view');
const { createUpdateCheck } = require('./update_notice');
const hostPresentation = require('../host_presentation');
const { createLaneReads } = require('./lane_reads');
const { createQuestions } = require('./questions');
const { createQuestionNotifications } = require('./question_notifications');
const { mountLanesCard, renderLaneIcon } = require('./lanes');
const { createLaneFeed } = require('./lanes_updates');
const { applyVersionedConnectionState } = require('../chat_stream_connection_state');
const { mountChatList, PENCIL, TRASH } = require('./chat_list');
const { isProtectedAssistant } = require('../chat_presentation');
const { configuredAssistantRole } = require('../assistant_role');
const { isWorking, hasConfirmedWork, workingClock, createSeenMarks, mountWorkingRow } = require('./chat_status');
const { createReadingWidth } = require('./reading_width');
const { createMicrophonePreference } = require('./microphone');
const { mountSettingsFields } = require('./settings_fields');
const { trackScroll } = require('./scroll_activity');
const { createShellBridge } = require('./shell_bridge');
const { promiseMarkers } = require('./promise_markers');
const { createThreadPopover } = require('./thread_popover');
const { rememberBoundary } = require('./history_boundary');
const { decodeThreadTimelineKey, readAssistantHistoryPage } = require('./threads_read_model');
const { createChatWindow, chatFor, renderLedgerHistory, setDashboardBoards, paneFor, selecting, atLatest, moveTo, transcriptPlace, restoreTranscriptPlace } = require('./chat');
const { createChatHistory } = require('./chat_history');
const { createAssistantThreadLabels, replyRoute, sameScope } = require('./assistant_thread_labels');
const { registeredSendGuard } = require('./thread_chat');
const { createAccountDrafts } = require('./draft_records');
const { decodeThreadShow } = require('../../pentacle-chat-core/src/services/threadTimeline.ts');
const store = window.PentacleChatStore;
const view = window.PentacleChatView;
const core = window.PentacleChatCore;
const cc = window.cc;
// Thread access remains inert until the host supplies a verified scope and the
// thread face explicitly opens. Disconnect invalidates every captured target.
const mountThreadPopover = createThreadPopover(cc);
const config = window.__PENTACLE_CONFIG__ || {};
const catalogLoader = createSpawnCatalogLoader(() => cc.chatSpawnCatalog());
const root = document.getElementById('app');
const drafts = createAccountDrafts();
let laneInventory = core.emptyWorkLanesInventory();
let laneInventoryCurrent = false;
let pendingLaneLink = new URLSearchParams(location.search).get('lane');
let ordinaryThreadLink = null;
let pendingThreadLink = new URLSearchParams(location.search).get('thread');
const laneReads = createLaneReads({ show: (laneId, options) => cc.workLanesShow(laneId, options) });
// The lane updates feed lives as long as a connection that confirmed it; seen marks are shared with the phone.
const laneFeed = createLaneFeed({ read: request => cc.workLanesUpdates(request), mark: request => cc.workLanesUpdatesSeen(request) });
const laneConnection = { stateVersion: null, connected: false, error: null };
const laneListeners = new Set();
function invalidateLaneInventory() {
  if (!laneInventoryCurrent) return;
  laneInventoryCurrent = false;
  for (const listener of laneListeners) listener(laneInventory);
}
let lanesControl = null;
let questionsControl = null;
const questionNotifications = createQuestionNotifications(() => questionsControl?.update({ notifications: questionNotifications.values() }), { promptList: args => cc.promptList(args) });
function applyLaneFrame(frame) {
  if (!frame) return;
  laneFeed.frame(frame);
  if (frame.connected === false) {
    if (!applyVersionedConnectionState(laneConnection, frame, () => {})) return;
    renderVersionNotice();
    // Slices are read again once the reconnect snapshot arrives; each page keeps its layout until then.
    laneReads.disconnected();
    invalidateLaneInventory();
    lanesControl?.render();
    return;
  }
  if (frame.type === 'work_lanes.inventory') {
    if (!laneConnection.connected || recoveryEpoch !== null) return;
  } else {
    // Connection snapshots carry state_version; daemon inventory pushes do not.
    if (frame.connected !== true || !applyVersionedConnectionState(laneConnection, frame, () => {})) return;
    renderVersionNotice();
    if (!frame.work_lanes) { invalidateLaneInventory(); return; }
  }
  const next = core.applyWorkLanesFrame(laneInventory, frame);
  if (next === laneInventory) { invalidateLaneInventory(); return; }
  laneInventory = next;
  laneInventoryCurrent = laneConnection.connected;
  laneReads.updateInventory(next);
  for (const listener of laneListeners) listener(next);
  if (laneInventoryCurrent && pendingLaneLink && next.lanes.some(lane => lane.lane_id === pendingLaneLink)) {
    openLaneTarget(pendingLaneLink);
    pendingLaneLink = null;
  }
}
let storage;
try { storage = window.localStorage; } catch {}
const readSetting = key => { try { return storage?.getItem(key); } catch { return null; } };
const saveSetting = (key, value) => { try { storage?.setItem(key, value); } catch {} };
const reading = createReadingWidth(document.documentElement, storage);
let settingsFields = null;
const microphone = createMicrophonePreference(window, storage, () => settingsFields?.paintMicrophone());
trackScroll(document);
const seen = createSeenMarks(storage);
const shellTransport = window.pentacleShell;
const shellBridge = createShellBridge(shellTransport, {
  navigate: showShellView, repaint: paintChatStatus, nextFrame: callback => requestAnimationFrame(callback),
});
const clock = workingClock();
const pendingNames = new Map();
const pendingDeletes = new Set();
const closingCards = new Set();
let inventoryIds = null;
const hiddenClosed = new Set();
const role = configuredAssistantRole(config.features);
const isProtected = session => isProtectedAssistant([session], role);
let chatList = null;
let switchSeat = null, threadSwitch = null;
let inventorySeen = false;
const railKey = 'pentacle.next.rail';
const state = { layout: layout.createLayoutState(innerWidth, readSetting(railKey)), popover: null, hosts: {}, connected: false };
const icons = {
  lanes: '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 16l5-9 6 6 5-9M15 13l4 7"/><circle cx="4" cy="16" r="1.5" fill="currentColor"/><circle cx="9" cy="7" r="1.5" fill="currentColor"/><circle cx="15" cy="13" r="1.5" fill="currentColor"/><circle cx="20" cy="4" r="1" fill="currentColor"/><circle cx="19" cy="20" r="1" fill="currentColor"/></svg>',
  questions: '<svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM9.5 9.6a2.5 2.5 0 1 1 3.7 2.2c-.8.5-1.2 1-1.2 1.8M12 16.8h.01"/></svg>',
  dashboards: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="4" y="4" width="7" height="7" rx="1.6"/><rect x="13" y="4" width="7" height="7" rx="1.6"/><rect x="4" y="13" width="7" height="7" rx="1.6"/><rect x="13" y="13" width="7" height="7" rx="1.6"/></svg>',
  threads: '<svg aria-hidden="true" width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="10.5" cy="10.5" r="8.1"/><path d="M3.5 6.5Q12 7 14.6 17.4M6.5 3.6Q15.4 5.5 17.7 14M9.6 8.9Q5 10.2 3.7 14.6M12.1 12Q8.7 12.8 7.1 17.5M10.5 18.6c2.6 0 3.7 3 6.6 3 2.7 0 3.6-3.1 5-3.1"/></svg>',
  limits: '<svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor"><rect x="3" y="11" width="4" height="8" rx="2"/><rect x="10" y="6" width="4" height="13" rx="2"/><rect x="17" y="14" width="4" height="5" rx="2"/></svg>',
  settings: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M4 7h16M4 17h16M9 4v6m6 4v6"/></svg>',
  update: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M20 12a8 8 0 1 1-2.34-5.66M20 4v5h-5"/></svg>',
  close: '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M6 6l12 12M18 6 6 18"/></svg>',
  full: '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M4 9V4h5m6 0h5v5M20 15v5h-5M9 20H4v-5"/></svg>',
  page: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M6 5h6v14H6a2.5 2.5 0 0 1-2.5-2.5v-9A2.5 2.5 0 0 1 6 5z" fill="currentColor" fill-opacity=".34" stroke="none"/><path d="M6 5h12a2.5 2.5 0 0 1 2.5 2.5v9A2.5 2.5 0 0 1 18 19H6a2.5 2.5 0 0 1-2.5-2.5v-9A2.5 2.5 0 0 1 6 5zM12 5v14"/></svg>',
  unfull: '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M9 4v5H4m11-5v5h5M9 20v-5H4m11 5v-5h5"/></svg>',
  rename: PENCIL,
  trash: TRASH,
  terminal: '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="3.5" y="4.5" width="17" height="15" rx="1"/><path d="m7 9 3 3-3 3m5 0h4"/></svg>',
  status: '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><path d="m3 6 1.5 1.5L7 5m3 1h10M3 12l1.5 1.5L7 11m3 1h10M4.5 18h.1M10 18h10"/></svg>'
};
function button(label, content, cls = '') {
  const el = document.createElement('button'); el.type = 'button'; el.className = cls; el.setAttribute('aria-label', label); el.title = label; el.innerHTML = content; return el;
}
function node(tag, cls, parent) { const el = document.createElement(tag); el.className = cls; parent?.appendChild(el); return el; }
root.classList.add('next-shell');
root.innerHTML = '<div class="version-notice" role="status" hidden></div><div class="next-app"><div class="stage"></div><nav class="rail" aria-label="Navigation"></nav></div>';
const versionNotice = root.querySelector('.version-notice');
function renderVersionNotice() {
  const copy = { app_too_old: 'Your daemon requires a newer version of Pentacle Web. Update Pentacle Web.',
    daemon_too_old: 'Pentacle Web requires a newer version of your daemon. Update the daemon.' }[laneConnection.error] || '';
  versionNotice.textContent = copy;
  versionNotice.hidden = !copy;
}
const stage = root.querySelector('.stage'); const rail = root.querySelector('.rail');
const assistant = node('section', 'pane', stage);
assistant.dataset.pane = 'assistant';
const assistantHead = node('header', 'assistant-head', assistant);
assistantHead.dataset.grab = 'assistant';
const assistantTitle = node('span', '', assistantHead);
const keepButton = button('Put Assistant on the page', icons.page, 'icon-button assistant-keep');
keepButton.hidden = true;
assistantHead.append(keepButton);
const assistantThread = node('div', 'thread', assistant);
const assistantInner = node('div', 'thread-inner', assistantThread);
const assistantVoice = node('div', 'voice-host', assistantThread);
const assistantComposer = node('div', 'composer-host', assistant);
let earlierAssistantReader = null;
const showAssistantWorking = mountWorkingRow(assistantComposer);
const chatHistory = new Map();
const usePane = key => { state.layout = layout.markUsed(state.layout, key); };
const assistantItems = id => id ? store.selectSessionDetail(id, { visibleCount: 'all', includeDraft: false })?.transcriptItems || [] : [];
function visibleAssistantItems(id, rows) {
  if (assistant.hidden || document.hidden || assistantInner.dataset.streamId !== id) return [];
  const box = assistantThread.getBoundingClientRect();
  const top = Math.max(0, box.top), bottom = Math.min(window.innerHeight, box.bottom);
  const left = Math.max(0, box.left), right = Math.min(window.innerWidth, box.right);
  if (top >= bottom || left >= right) return [];
  const keys = new Set();
  for (const row of assistantInner.querySelectorAll('[data-transcript-key]')) {
    const rect = row.getBoundingClientRect();
    if (rect.height > 0 && rect.width > 0 && rect.bottom > top && rect.top < bottom && rect.right > left && rect.left < right)
      keys.add(row.dataset.transcriptKey);
  }
  return rows.filter(item => keys.has(JSON.stringify([id, item.id])));
}
const assistantLabels = createAssistantThreadLabels({ cc,
  readBrowse: options => mountThreadPopover.readBrowse?.(options),
  getInventory: () => ({ inventory: laneInventory, inventoryCurrent: laneInventoryCurrent }),
  primary: () => assistantSession()?.stream_id, items: assistantItems, visibleItems: visibleAssistantItems, onChange: paintAssistantLabels,
  nativeAvailable: binding => visibleChats().some(row => row.stream_id === binding.stream_id && row.session_generation === binding.generation),
  seats: () => visibleChats().map(row => `${row.stream_id} ${row.session_generation} ${row.display_name || row.title}`).sort().join('\n'),
  onDenied: id => historyReads.denyThread(id),
  onScopeLost: () => { historyReads.loseOrigins(); mountThreadPopover.retireScope(); void checkReplyAccount(); },
});
let refreshAssistantBrowse = false;
const historyReads = createChatHistory({ cc, store, primary: assistantSession,
  inUse: () => state.layout.last === 'assistant' ? assistantSession()?.stream_id : state.layout[state.layout.last],
  readerCurrent: assistantLabels.readerCurrent,
  onRefresh: () => { assistantLabels.suspend(); refreshAssistantBrowse = true; },
  onOriginsChanged: (id, evidence, order, withdrawal) => {
    if (withdrawal) {
      assistantLabels.acceptHistory(id, [], order);
      if (assistantQuote) {
        const [, , parent, thread, , answer] = JSON.parse(assistantQuote.key);
        if (thread === withdrawal.threadId || withdrawal.sequences?.has(parent) || withdrawal.sequences?.has(answer)) clearAssistantQuote();
      }
    } else if (evidence === null) { assistantLabels.clear(); clearAssistantQuote(); refreshAssistantBrowse = true; }
    else {
      assistantLabels.acceptHistory(id, evidence, order);
      const refresh = refreshAssistantBrowse;
      refreshAssistantBrowse = false;
      void assistantLabels.request(refresh);
    }
  }, onChange: () => render(), setTimer: (fn, ms) => window.setTimeout(fn, ms) });
function paintAssistantLabels() {
  // Revocation also removes old quote markup when the reader is selecting
  // text or the viewport is held. The ordinary scroll anchor is preserved.
  chatWindow.paintRows(assistantInner, assistantSession()?.stream_id, true, true);
}
let layingOut = false;
const chatWindow = createChatWindow({
  env: window,
  source: {
    store, historyReads, layingOut: () => layingOut,
    context(element, id) {
      const seat = threadSeat();
      const bound = seat && element === cards[seat].transcript && threadContext?.id && threadStream() === id;
      const model = bound && threadContext.summaryModel, actions = bound && threadContext.summaryActions;
      const linked = model?.homeStream && listCurrent && model.homeStream === assistantSession()?.stream_id;
      return { home: element === assistantInner,
        thread: bound ? { id: threadContext.id, receipts: threadContext.receipts, summary: model?.summary, hue: model?.hue,
          ...(linked && { exchanges: model.exchanges, exchangeVersion: threadContext.exchangeVersion,
            hasOlder: model.hasOlder, retryHistory: model.retryHistory, loadingOlder: model.timelineLoading,
            coverNative: actions.coverNative, onOlder: actions.onOlder }) } : null };
    },
  },
  actions: { cc },
  extras: {
    secretViewQuestions: () => questionNotifications.secretViewValues(),
    laneTargets: laneNameTargets,
    assistantLabels: assistantLabels.labels,
    paintMedia(element) {
      markLinks(element);
      pictures.markPictures(element, pictureCard.hidden ? null : currentPicture?.id);
      for (const row of element.querySelectorAll('[data-home-exchange]'))
        threadContext.summaryActions.paintExchangeMedia(row);
      hydrateDesignPreviews(element, key => cc.chatFetchBlob(key));
      imageAttachments.hydrate(element);
      void view.hydrateFileAttachments(element);
    },
  },
});
// A build that no longer has this page's terminal files is a newer one: offer it at once.
const terminalLibrary = createTerminalLibrary(window, { onFailure: () => checkForUpdate() });
const cards = Object.fromEntries(['chat', 'chat2'].map((key, slot) => [key, mountChatCard(stage, {
  key, slot, icons, node, button, sessions, store, cc, config, drafts, history: chatHistory,
  paintTranscript, attachTranscript, transcriptPlace: element => transcriptPlace(element, true), catalogLoader, hostPresentation,
  loadTerminal: terminalLibrary.load,
  onClose: closeCard, onFullScreen: toggleChatFullScreen, onStarted: admitChat, onUse: usePane,
  // The header offers only what renameChat and deleteChat will act on.
  onRename: renameChat, onDelete: deleteChat, canEdit: s => !isProtected(s) && visibleChats().some(row => row.stream_id === s.stream_id),
  isPending: id => pendingNames.has(id) || pendingDeletes.has(id),
  knownHosts: () => [...visibleChats().filter(s => !isProtected(s)).map(s => s.host || (String(s.stream_id || '').includes(':') ? s.stream_id.split(':')[0] : '')), ...Object.keys(state.hosts || {})],
  onSwitch: seat => seat === threadSeat() ? openThreadSwitch(threadContext.id, cards[seat].title) : openChatSwitch(seat),
  nameFor: chatName, recorderOptions: microphone.recorderOptions, onMode: () => paintWorking(),
})]));
// The bridge keeps one listener per event, so both cards' terminals are fed from here.
cc.onPtyData((slot, data) => Object.values(cards)[slot]?.writeTerminal(data));
const designCard = node('section', 'card design-card', stage); designCard.hidden = true;
designCard.setAttribute('aria-label', 'Design');
designCard.dataset.pane = 'dash';
const designViewer = createDesignViewer(designCard, {
  onNavigate: onDesignNavigate,
  onFullScreen: toggleDashboardFullScreen,
  onClose: closeDashboard,
  // The open design reviews of the Questions card: Home's In review row and the answer bar under a set.
  reviews: {
    list: () => questionsControl?.designReviews() ?? [],
    subscribe: listener => questionsControl?.subscribe(() => listener()) ?? (() => {}),
    picture: (blob, title, className) => questionsControl.picture(blob, title, className),
    mountBar: (host, id, handlers) => questionsControl?.mountDesignAnswer(host, id, handlers) ?? null,
    openQuestion: id => { setLanesVisible(true, 'questions'); questionsControl?.showQuestion(id); },
  },
});
designCard.querySelector('.design-bar').dataset.grab = 'dash';
// Catalog dashboards are this host's private catalog entries: hosted views open in the
// classic hosted panel, web-adapter boards mount through the catalog loader.
const hostedCard = node('section', 'card hosted-dashboard', stage);
hostedCard.setAttribute('aria-label', 'Hosted dashboard');
hostedCard.dataset.pane = 'dash';
hostedCard.hidden = true;
const hostedHead = node('header', 'hosted-head', hostedCard);
hostedHead.dataset.grab = 'dash';
const hostedTitle = node('h1', '', hostedHead);
const hostedFull = button('Full screen', icons.full, 'icon-button');
hostedFull.onclick = toggleDashboardFullScreen;
const hostedClose = button('Close dashboard', icons.close, 'icon-button');
hostedClose.onclick = closeDashboard;
hostedHead.append(hostedFull, hostedClose);
const hostedNotice = node('div', 'hosted-notice', hostedCard);
hostedNotice.setAttribute('role', 'status');
const hostedBody = node('div', 'hosted-body', hostedCard);
let hostedMounted = null, boardUsed = 0, boardTimer = null;
// Text a person typed into the open board; a field the board emptied or replaced no longer counts.
const boardTyped = new Set();
for (const type of ['pointerdown', 'keydown', 'wheel']) hostedBody.addEventListener(type, () => { boardUsed = Date.now(); }, { capture: true, passive: true });
hostedBody.addEventListener('input', event => { if (event.inputType) boardTyped.add(event.composedPath()[0]); }, true);
const boardInUse = () => Date.now() - boardUsed < 30_000 ||
  [...boardTyped].some(field => field.isConnected && (field.value ?? field.textContent));
let dashboardVisibility;
function applyDashboardVisibility(frame) {
  if (frame?.type === '__reconnect' || frame?.connected === false) dashboardVisibility = undefined;
  else if (frame?.type === 'snapshot' || frame?.type === 'dashboard.visibility.changed') {
    const next = frame.type === 'snapshot' ? frame.dashboard_visibility : frame;
    if ((next?.boards_revision || 0) < (dashboardVisibility?.boards_revision || 0)) return;
    dashboardVisibility = next;
  } else return;
  if (state.popover === 'dashboards') renderPopover();
}
const hostedDashboards = createHostedDashboards({
  specId: config.dashboards?.catalogSpecId || null,
  canAsk: () => pageVisible() && cc.webConnectionState?.()?.open !== false,
  onNotice: text => { if (hostedNotice.textContent !== text) hostedNotice.textContent = text; },
  onChange: () => {
    if (state.popover === 'dashboards') renderPopover();
    followCatalog();
    // Typed links to catalog boards become cards, or ordinary messages again, everywhere they are drawn.
    if (setDashboardBoards(hostedDashboards.state?.entries)) render();
  },
});
// A board no longer in the catalog closes, a changed one is mounted again; an outage keeps the cached
// entries. Either waits while the board is in use, except that a missing one closes at once under the open menu.
function followCatalog() {
  window.clearTimeout(boardTimer);
  const slot = state.layout.dash, id = catalogSlotId(slot);
  if (!id) return;
  const entry = hostedDashboards.find(id), gone = catalogSlot(entry, catalogSlotTarget(slot)) !== slot;
  if (!gone) hostedTitle.textContent = entry.name;
  if (!gone && (!hostedMounted || hostedMounted.runs === (entry.url || entry.code))) return;
  if (hostedMounted && !(gone && state.popover === 'dashboards') && boardInUse()) { boardTimer = window.setTimeout(followCatalog, 5_000); return; }
  if (gone) closeDashboard();
  else { hostedMounted.slot = null; syncLayout(); }
}
// A catalog slot is `hosted:<id>` or `adapter:<id>[/<segment>...]`: an adapter link's target rides in its slot,
// so another target replaces what the card shows and only the link showing is pressed.
const catalogSlot = (entry, target = []) => !entry || (target.length && entry.kind !== 'web-adapter') ? null
  : (entry.kind === 'web-adapter' ? 'adapter:' : 'hosted:') + [entry.id, ...target].join('/');
const catalogSlotId = slot => /^(?:hosted|adapter):/.test(slot || '') ? slot.slice(slot.indexOf(':') + 1).split('/')[0] : null;
const catalogSlotTarget = slot => catalogSlotId(slot) ? slot.split('/').slice(1) : [];
void hostedDashboards.read();
function mountCatalogEntry(entry, target) {
  if (entry.kind === 'web-adapter') {
    const mounted = hostedDashboards.mountAdapter(entry.id, hostedBody,
      { mode: 'interactive', width: hostedBody.clientWidth, target, onClose: closeDashboard, onFullScreen: toggleDashboardFullScreen });
    return () => { hostedDashboards.unmountAdapter(mounted); hostedBody.replaceChildren(); delete hostedBody.dataset.boardState; };
  }
  const refs = hostedPanel.mount(hostedBody, { hostedUrl: entry.url, name: entry.name });
  return () => hostedPanel.unmount(refs);
}
let designOpen = false;
let currentDesignPath = null;
// What Design shows: what it was asked to open until it navigates, then where it navigated.
let designShown = null;
// A report opened from a report review card, in the dashboard seat where Design opens for a design review.
const reportCard = node('section', 'card report-card', stage);
reportCard.hidden = true;
reportCard.dataset.pane = 'dash';
reportCard.setAttribute('aria-label', 'Report');
const reportHead = node('header', 'report-head', reportCard);
reportHead.dataset.grab = 'dash';
const reportTitle = node('h1', '', reportHead);
const reportClose = button('Close report', icons.close, 'icon-button');
reportClose.onclick = closeDashboard;
reportHead.append(reportClose);
const reportBody = node('div', 'report-body slot-asset-layer cosmic', reportCard);
const isReportSlot = slot => typeof slot === 'string' && slot.startsWith('report:');
let reportShown = null;
const pictureCard = node('section', 'card picture-card', stage);
pictureCard.hidden = true;
pictureCard.dataset.pane = 'dash';
pictureCard.setAttribute('aria-label', 'Picture');
const pictureFull = button('Full screen', icons.full, 'icon-button fullscreen picture-full');
const pictureClose = button('Close picture', icons.close, 'icon-button picture-close');
const pictureViewer = pictures.createPictureCard(pictureCard, { full: pictureFull, close: pictureClose });
const imageAttachments = createImageAttachments(key => cc.chatFetchBlob(key));
let currentPicture = null;
const transcripts = [assistantInner, ...Object.values(cards).map(card => card.transcript)];
pictureFull.onclick = toggleDashboardFullScreen;
pictureClose.onclick = () => {
  const origin = currentPicture?.id;
  closeDashboard();
  for (const transcript of transcripts) {
    for (const thumb of transcript.querySelectorAll(pictures.selector)) {
      if (pictures.pictureFrom(transcript, thumb).id === origin && !thumb.closest('[hidden]')) {
        thumb.focus({ preventScroll: true });
        return;
      }
    }
  }
};
const lanesCard = node('section', 'card lanes-card', stage); lanesCard.hidden = true; lanesCard.dataset.pane = 'lanes';
// One seat with two faces: Lanes or Questions. Each face keeps its own place while the other shows.
const lanesFace = node('div', 'seat-face lanes-face', lanesCard);
const questionsFace = node('div', 'seat-face questions-face', lanesCard); questionsFace.hidden = true;
let seatFace = 'lanes';
const brand = button('Assistant', '<span class="logo"></span>', 'rail-button brand on'); const group = node('div', 'rail-group', rail); const lanesButton = button('Atlas', icons.lanes, 'rail-button'); const dashboardsButton = button('Dashboards', icons.dashboards, 'rail-button'); const threadsButton = button('Threads', icons.threads, 'rail-button'); const questionsButton = button('Questions', icons.questions, 'rail-button'); group.append(threadsButton, lanesButton, dashboardsButton, questionsButton); rail.prepend(brand); node('div', 'rail-spacer', rail); const limitsButton = button('Limits and machines', icons.limits, 'rail-button'); const settingsButton = button('Settings', icons.settings, 'rail-button'); rail.append(limitsButton, settingsButton);
const popover = node('div', 'popover', root.querySelector('.next-app')); popover.hidden = true; popover.id = 'next-workspace-popover';
let assistantComposerControl = null; let assistantComposerStream = null; let limitsControl = null;
let threadsProtection = false;
// One selection owns the scoped history. Its verified live stream and picker
// use the ordinary Chat card in that same seat, including its store and drafts.
const THREAD_PANE = Symbol('thread');
const threadCard = node('section', 'card chat-card thread-card', stage);
threadCard.hidden = true;
let threadsControl = null, activeThread = null, threadContext = null, reconnectThread = null;
async function jumpNativeSource(id, source, control, valid) {
  const seat = threadSeat(), stream = threadStream(), context = threadContext;
  if (!seat || context?.id !== id || !stream || cards[seat].id !== stream) return false;
  const current = () => valid() && threadContext === context && threadStream() === stream && cards[seat].id === stream;
  return chatWindow.revealNativeSource(cards[seat].transcript, stream, source, control, current);
}
const threadSeat = () => Object.keys(cards).find(key => state.layout[key] === THREAD_PANE);
function threadStream() {
  if (threadContext?.picker) return NEW_CHAT;
  const chat = threadContext?.chat;
  if (!chat) return null;
  const session = visibleChats().find(row => row.stream_id === chat.stream_id);
  return session && !session.closed_at && session.session_generation === chat.generation ? chat.stream_id : null;
}
const seatElement = key => state.layout[key] === THREAD_PANE && !cards[key].id ? threadCard : cards[key].element;
for (const event of ['focusin', 'pointerdown']) threadCard.addEventListener(event, () => usePane(threadSeat()));
threadCard.addEventListener('click', event => {
  const dashboardLink = event.target.closest('[data-next-dashboard-link]');
  if (dashboardLink && threadSeat()) { followDashboardLink(threadSeat(), dashboardLink.dataset.nextDashboardLink); return; }
  const button = event.target.closest(pictures.selector);
  if (button?.dataset.viewerSrc && threadSeat()) openPicture(threadCard, button, threadSeat());
});
function closeThread() {
  const key = threadSeat();
  if (key) closeCard(key);
}
function revokeThreadPicture(control, id) {
  if (control !== activeThread || id !== threadContext?.id || !currentPicture?.thread) return;
  if (state.layout.dash === currentPicture.id) state.layout = pictures.leavePicture(state.layout, innerWidth);
  syncLayout();
}
// A stream-keyed draft alone cannot identify the thread or agent generation
// that owned the edit. Mark only keystrokes in the verified native thread.
const threadEdits = new WeakMap();
stage.addEventListener('input', event => {
  const seat = threadSeat(), stream = threadStream();
  if (!seat || !threadContext?.chat || cards[seat].id !== stream || !event.target.matches('[data-next-message]')
    || !cards[seat].element.contains(event.target)) return;
  const draft = drafts.get(stream);
  if (draft) threadEdits.set(draft, { id: threadContext.id, generation: threadContext.chat.generation, version: draft.version });
});
function leadChange(id, { prior, lead }) {
  const current = sessions().find(row => row.stream_id === lead.stream_id);
  if (current && (current.session_generation !== lead.generation || isClosed(current) || current.closed_at)) return null;
  const name = current && visibleChats().some(row => row.stream_id === lead.stream_id)
    && (current.display_name || current.title);
  const draft = drafts.get(prior.stream_id), edit = threadEdits.get(draft);
  const text = edit?.id === id && edit.generation === prior.generation && edit.version === draft.version ? draft.text : '';
  return { name: name && name !== lead.stream_id ? name : 'A new agent', text };
}
function bindThread(control, id, chat, receipts) {
  if (control !== activeThread || id !== threadContext?.id) return;
  const prior = threadContext.receipts;
  if (threadContext.chat?.stream_id !== chat?.stream_id || threadContext.chat?.generation !== chat?.generation) {
    threadContext.summaryModel = null;
    threadContext.exchangeVersion = undefined;
  }
  threadContext.chat = chat;
  threadContext.receipts = chat ? receipts : null;
  const seat = threadSeat();
  if (seat && cards[seat].id !== threadStream()) syncLayout();
  else if (seat && chat && (prior || receipts)) paintRows(cards[seat].transcript, chat.stream_id);
}
function updateThreadSummary(control, id, model, actions) {
  if (control !== activeThread || id !== threadContext?.id) return;
  const prior = threadContext.summaryModel;
  const pagingChanged = model.homeStream && (prior?.hasOlder !== model.hasOlder
    || prior?.retryHistory !== model.retryHistory || prior?.timelineLoading !== model.timelineLoading);
  if (JSON.stringify(prior?.exchanges) !== JSON.stringify(model.exchanges))
    threadContext.exchangeVersion = model.exchanges?.length ? {} : undefined;
  threadContext.summaryModel = model;
  threadContext.summaryActions = actions;
  const seat = threadSeat(), stream = threadStream();
  if (seat && stream && cards[seat].id === stream) {
    const card = cards[seat]; card.updateThreadSummary(model, actions);
    if (pagingChanged) paintRows(card.transcript, stream);
    chatFor(card.transcript).setQuestions(questionsControl, { threadId: id, questions: model.questions, review: model.review, verify: actions.verifyQuestion });
    chatWindow.updateNativeSummary(card.transcript, stream, model.summary, model.hue);
    if (currentPicture?.exchange === threadContext && ![...card.transcript.querySelectorAll(pictures.selector)]
      .some(button => pictures.pictureFrom(card.transcript, button).id === currentPicture.id)) closeDashboard();
  }
}
function colorThreadMark(control, id, hue) {
  if (control !== activeThread || id !== threadContext?.id) return 'neutral';
  const seat = threadSeat(), stream = threadStream();
  if (threadContext.chat && !stream) hue = 'neutral';
  threadContext.hue = hue;
  if (seat && stream && cards[seat].id === stream) cards[seat].setThreadMarkHue(hue);
  return hue;
}
function navigateThread(control, id, picker, browseChoice = false, pending = false) {
  if (control !== threadsControl && control !== activeThread) return;
  threadContext = { id, picker, chat: null, namespace: control.getNamespace() };
  if ((id || picker || pending) && control === threadsControl) {
    activeThread?.destroy();
    activeThread = control;
    threadsControl = null;
    control.moveTo(threadCard);
    closePopover();
    state.layout = layout.show(pictures.leavePicture(state.layout, innerWidth), 'chat', THREAD_PANE, innerWidth);
    const seat = threadSeat();
    if (browseChoice && seat && state.layout.solo !== seat) state.layout = layout.toggleFullScreen(state.layout, seat, innerWidth);
    syncLayout();
  } else if ((id || pending) && control === activeThread) {
    syncLayout();
  } else if (!id && control === activeThread) {
    // Keep the same draft and source when starting a linked thread.
    closePopover();
    threadsControl = control;
    activeThread = null;
    control.moveTo(popover);
    closeThread();
    openThreads();
  }
}
let pairingRequested = false;
function openThreads(allowPairing = false) {
  reconnectThread = null;
  pairingRequested = allowPairing;
  try { showPopover('threads'); } finally { pairingRequested = false; }
  threadsButton.setAttribute('aria-expanded', 'true');
}
function disconnectLocalThreads(namespace, revoked) {
  const replyStream = addressedThread?.messageId && addressedThread.home;
  drafts.suspendThreads(namespace, revoked, (stream, draft) => {
    const edit = threadEdits.get(draft);
    return stream === replyStream || (edit && edit.version === draft.version)
      || (stream === threadContext?.chat?.stream_id && draft.pictures?.items.length);
  });
  clearAddress();
  releaseReplies(reply => reply.scope.namespace === namespace);
  if (revoked) {
    for (const [key, records] of addressedDrafts) {
      if (JSON.parse(key)[0] !== namespace) continue;
      addressedDrafts.delete(key);
      for (const record of records.values()) record.pictures?.drop(record.pictures.items);
    }
  }
}
const addressedDrafts = new Map();
const addressNotice = node('div', 'assistant-thread-address-error', assistantComposer);
addressNotice.setAttribute('role', 'status'); addressNotice.hidden = true;
let addressedThread = null, addressRevision = 0;
// A reply can fail or stay unclear after its label closed. Its row is in the
// thread; the assistant composer says where to look for as long as one needs it.
// A thread record keeps its address alive off the page to follow the receipt.
const sentReplies = new Map();
const FAILED_TURNS = new Set(['not_delivered', 'failed_after_delivery', 'refused_stale_lead']);
let addressText = '';
function paintAddressNotice() {
  const text = addressText || ([...sentReplies.values()].some(reply => reply.failed) ? 'Check delivery in the thread.' : '');
  addressNotice.textContent = text; addressNotice.hidden = !text;
}
function showAddressNotice(text = '') { addressText = text; paintAddressNotice(); }
const following = address => [...sentReplies.values()].some(reply => reply.address === address);
function releaseReply(id) {
  const address = sentReplies.get(id)?.address;
  sentReplies.delete(id);
  if (address?.finish && !following(address)) { address.finish(); address.finish = null; }
  paintAddressNotice();
}
function releaseReplies(done) { for (const [id, reply] of [...sentReplies]) if (done(reply, id)) releaseReply(id); }
const dismissReplies = () => releaseReplies(reply => reply.failed);
function checkSentReplies() {
  closeLockedAddress();
  if (!sentReplies.size) return;
  const sends = store.getState().optimisticSends || {};
  for (const [id, reply] of sentReplies) if (!reply.address) reply.failed = ['failed', 'indeterminate'].includes(sends[id]?.status);
  releaseReplies((reply, id) => !reply.address && !sends[id]);
  paintAddressNotice();
}
function followRecords(states) { releaseReplies((reply, id) => reply.failed && states.get(id)?.receiptCaption === 'sent'); }
function checkReplyAccount() { if (sentReplies.size || addressedThread) void askAccount(); }
// One answer serves the unsent drafts and the replies.
async function askAccount() {
  let scope = null;
  try { scope = await cc.threadScopeGet?.(); } catch (_) { return; }
  if (scope && !assistantLabels.readerCurrent(scope.namespace)) historyReads.loseOrigins();
  if (scope === null && cc.webConnectionState?.()?.open !== false && assistantLabels.labels().size) historyReads.loseOrigins();
  if (!scope) return;
  drafts.name(scope.namespace);
  releaseReplies(reply => reply.scope.namespace !== scope.namespace);
  if (addressedThread && addressedThread.scope.namespace !== scope.namespace) refuseAddress(addressedThread);
}
// The label can close between the two halves of a double tap on Send. The
// second half belongs to the reply, not to the composer that is now under it.
const SECOND_TAP_MS = 500;
let replySentAt = -Infinity;
const dropSecondTap = event => {
  if ((event.type === 'keydown' && event.key !== 'Enter') || window.performance.now() - replySentAt >= SECOND_TAP_MS) return;
  event.preventDefault(); event.stopPropagation();
};
assistantComposer.addEventListener('click', dropSecondTap, true);
assistantComposer.addEventListener('keydown', dropSecondTap, true);
// The label closes once its message is taken over.
function closeSentAddress(address, closeBox) {
  if (addressedThread !== address || (address.refused && !address.messageId)) return;
  const focused = address.root.contains(document.activeElement);
  address.closed = true;
  // The pane has one message box: this one goes at once, only the receipt is followed on.
  if (following(address)) { address.finish = address.dispose; address.dispose = null; void closeBox?.(); }
  removeAddress(); showAddressNotice();
  replySentAt = window.performance.now();
  mountAssistantComposer(assistantSession()?.stream_id);
  if (focused) assistantComposerControl?.focus();
}
// A locked label waits for its message to get through, for example with Retry
// once the flag is back. A message missing here went out from the service.
const THROUGH = new Set(['dispatched', 'acked', 'echoed', 'reconciled']);
function closeLockedAddress() {
  const address = addressedThread;
  if (!address?.refused || !address.sent) return;
  const send = store.getState().optimisticSends?.[address.sent];
  if (send && !THROUGH.has(send.status)) return;
  address.sent = null;
  if (assistantComposerControl?.isClear()) closeSentAddress(address);
}
function deliverAddressed(address, { id, left, result, clear, closeBox }) {
  if (left || result?.state === 'not_submitted') {
    dismissReplies();
    sentReplies.set(id, { scope: address.scope, address });
    if (clear) closeSentAddress(address, closeBox);
  }
  const reply = sentReplies.get(id);
  if (left || !reply) return;
  if (!address.closed || (result?.dispatchId && !FAILED_TURNS.has(result.state))) releaseReply(id);
  else { reply.failed = true; paintAddressNotice(); }
}
function clearAddress() { addressRevision++; showAddressNotice(); removeAddress(); }
function removeAddress() {
  if (!addressedThread) return;
  const prior = addressedThread;
  addressedThread = null;
  prior.dispose?.();
  prior.root.remove();
  if (prior.messageId) return; // Its composer is the assistant's own and stays.
  prior.voice.remove();
  assistantComposerControl = null;
  assistantComposerStream = null;
  if (currentPicture?.addressed === prior) closeDashboard();
}
function cancelAddress() {
  clearAddress(); mountAssistantComposer(assistantSession()?.stream_id);
  assistantComposerControl?.focus();
}
const ADDRESS_LOST = 'Thread unavailable. Your draft is saved.';
function refuseAddress(address) {
  if (addressedThread !== address || address.refused) return;
  address.refused = true;
  address.dispose?.();
  address.root.querySelector('.assistant-thread-address-heading span').textContent = 'Thread reply unavailable';
  if (address.messageId) { showAddressNotice(ADDRESS_LOST); return; }
  address.editor.replaceChildren();
  address.voice.replaceChildren();
  address.editor.textContent = ADDRESS_LOST;
  if (currentPicture?.addressed === address) closeDashboard();
}
function addressHeading(label) {
  const root = node('div', 'assistant-thread-address', assistantComposer);
  const heading = node('div', 'assistant-thread-address-heading', root);
  const name = node('span', '', heading); name.textContent = 'Reply in ' + label.title;
  const cancel = button('Cancel thread reply', icons.close, 'icon-button'); heading.append(cancel);
  cancel.onclick = cancelAddress;
  return root;
}
// While the service takes a reply to a line as an ordinary assistant message,
// the assistant composer sends it and only a label is added. The way is chosen
// here and stays with the message, also for Retry.
const homeReplies = () => assistantSession()?.capabilities?.home_direct_reply_v1 === true;
// A protected assistant reply keeps its parent even when the server cannot take it.
const usesHomeComposer = () => homeReplies() || assistantSession()?.capabilities?.protected_home_v1 === true;
const NOT_CONNECTED = 'Not connected. Try again when the connection is back.';
// Home replies and linked history need the list from the present connection.
let listCurrent = false;
const listWaiters = [];
function setListCurrent(current) {
  const reconnecting = !listCurrent && current;
  listCurrent = current;
  if (threadContext?.chat) {
    if (!current || reconnecting) threadContext.summaryActions?.clearExchanges?.();
    if (reconnecting) void threadContext.summaryActions?.refreshExchanges?.();
  }
  if (!current) return;
  for (const resolve of listWaiters.splice(0)) resolve();
  if (addressText === NOT_CONNECTED) showAddressNotice(addressedThread?.refused ? ADDRESS_LOST : '');
}
const freshList = () => listCurrent ? Promise.resolve() : new Promise(resolve => { listWaiters.push(resolve); });
function addressHomeReply(label, messageId) {
  const home = assistantSession().stream_id;
  clearAddress(); mountAssistantComposer(home);
  const root = addressHeading(label);
  assistantComposer.insertBefore(root, assistantComposerControl.element);
  // Every way out of the page asks here. A tap needs a fresh list now; a message
  // already under way waits for it, and is then checked against the same account.
  const address = { id: label.id, home, root, scope: label.scope, messageId,
    connected() {
      if (!listCurrent) showAddressNotice(NOT_CONNECTED);
      return listCurrent;
    },
    async check() {
      const scope = await cc.threadScopeGet();
      if (!listCurrent) return false;
      if (scope?.namespace !== label.scope.namespace || assistantSession()?.stream_id !== home || !homeReplies())
        throw new Error('Thread reply unavailable.');
      return true;
    },
    async verify() { do await freshList(); while (!await address.check()); } };
  addressedThread = address;
  if (!homeReplies()) refuseAddress(address);
  assistantComposerControl.focus();
}
// A thread's own composer takes the place of the present one, and with it a recording.
function recordingInTheWay() {
  if (!assistantComposerControl?.recording()) return false;
  showAddressNotice('Send or discard the recording first.');
  return true;
}
async function addressAssistantReply(id, messageId) {
  const label = assistantLabels.labels().get(id);
  if (!label?.writable || !label.route || !label.scope) return;
  if (!usesHomeComposer() && recordingInTheWay()) return;
  const ticket = ++addressRevision; showAddressNotice(); dismissReplies(); replySentAt = -Infinity;
  const failed = () => {
    if (ticket !== addressRevision) return;
    showAddressNotice('Thread unavailable. Select it again.');
    assistantLabels.suspend(id); void assistantLabels.request(true);
  };
  if (usesHomeComposer()) { if (messageId) addressHomeReply(label, messageId); else failed(); return; }
  const home = assistantSession()?.stream_id;
  let start, route;
  try {
    start = await cc.threadScopeGet();
    if (!sameScope(start, label.scope)) { failed(); void assistantLabels.checkScope(); return; }
    const show = decodeThreadShow(await cc.threadShow(start.namespace, id, 'composite_v2', 'refresh'), id);
    if (!sameScope(start, await cc.threadScopeGet())) { failed(); void assistantLabels.checkScope(); return; }
    if (ticket !== addressRevision || assistantLabels.labels().get(id) !== label) return;
    if (!show || show.canonical_thread_id !== id || show.merged_into !== null || show.state === 'unregistered' || !show.filing) {
      assistantLabels.withdraw(id); failed(); return;
    }
    route = replyRoute(show, id);
  } catch (error) {
    if (ticket === addressRevision && assistantLabels.labels().get(id) === label && error?.code === 'thread_unavailable')
      assistantLabels.withdraw(id);
    failed(); return;
  }
  if (ticket !== addressRevision || assistantSession()?.stream_id !== home) return;
  if (usesHomeComposer() || assistantLabels.labels().get(id) !== label || !route || JSON.stringify(route) !== JSON.stringify(label.route)) { failed(); return; }
  if (recordingInTheWay()) return; // Started during the lookup.
  clearAddress();
  void assistantComposerControl?.dispose?.();
  assistantComposerStream = home;
  const root = addressHeading(label);
  const editor = node('div', 'assistant-thread-address-editor', root);
  const voice = node('div', '', assistantVoice);
  const address = { id, home, root, editor, voice, scope: start, route };
  addressedThread = address;
  voice.addEventListener('click', event => {
    if (addressedThread !== address || address.refused) return;
    const copy = event.target.closest('.assistant-thread-delivery .slot-chat-copy-btn');
    if (copy) { copyChatText(copy); return; }
    const thumbnail = event.target.closest('.assistant-thread-delivery ' + pictures.selector);
    if (thumbnail?.dataset.viewerSrc) void cc.threadScopeGet().then(current => {
      if (addressedThread === address && !address.refused && voice.contains(thumbnail) && sameScope(start, current))
        openPicture(assistantInner, thumbnail, 'assistant', address);
    }).catch(() => {});
  });
  assistantComposerControl = { focus: () => editor.querySelector('[data-next-message]')?.focus(),
    recording: () => address.control?.recording?.(), cancelRecording: () => address.control?.cancelRecording?.(), dispose: clearAddress };
  if (route.kind === 'native') {
    const key = JSON.stringify([start.namespace, id, route.binding.stream_id, route.binding.generation]);
    if (!addressedDrafts.has(key)) addressedDrafts.set(key, new Map());
    const verify = registeredSendGuard({ cc, namespace: start.namespace, threadId: id,
      streamId: route.binding.stream_id, generation: route.binding.generation });
    const control = chatFor(assistantInner).compose({ host: editor, transcript: voice, streamId: route.binding.stream_id,
      drafts: addressedDrafts.get(key), cc, chatStore: store, env: window, recorderOptions: microphone.recorderOptions,
      registered: { verify }, placeholder: 'Message ' + label.title,
      onSent(sent, clear) {
        dismissReplies();
        sentReplies.set(sent, { scope: start });
        checkSentReplies();
        if (clear) closeSentAddress(address);
      } });
    address.control = control; address.dispose = () => void control.dispose();
    control.focus();
  } else {
    const control = mountThreadPopover(editor, { env: window, initialThreadId: id,
      addressedRoute: route, addressedVoice: voice, addressedScope: start, addressedConversation: chatFor(assistantInner), recorderOptions: microphone.recorderOptions,
      getInventory: () => ({ inventory: laneInventory, inventoryCurrent: laneInventoryCurrent }),
      onDelivery: delivery => deliverAddressed(address, delivery), onDeliveryStates: followRecords,
      onScopeLost: () => refuseAddress(address), onRevoke: () => refuseAddress(address) });
    address.control = control;
    address.dispose = () => control.destroy();
  }
}
function mountAssistantComposer(id) {
  if (addressedThread && id !== addressedThread.home) clearAddress();
  else if (addressedThread && (addressedThread.messageId ? !homeReplies() : usesHomeComposer())) refuseAddress(addressedThread);
  if (!id || id === assistantComposerStream) return;
  assistantComposerControl?.dispose();
  assistantComposerStream = id;
  assistantComposerControl = chatFor(assistantInner).compose({ host: assistantComposer, transcript: assistantVoice, streamId: id,
    drafts, cc, chatStore: store, env: window, recorderOptions: microphone.recorderOptions,
    replyTarget: () => addressedThread?.messageId ? addressedThread : null,
    onSent(sent, clear, reply) { showAddressNotice(); dismissReplies();
      if (reply?.refused) { reply.sent = sent; closeLockedAddress(); }
      else if (reply && clear) closeSentAddress(reply);
    } });
}
function closePopover() {
  if (state.popover === 'threads') {
    threadSwitch?.title.setAttribute('aria-expanded', 'false');
    threadSwitch = null;
    threadsControl?.destroy();
    threadsControl = null;
    popover.classList.remove('threads-popover');
  }
  settingsFields?.destroy(); settingsFields = null;
  chatList?.destroy(); chatList = null;
  if (switchSeat) cards[switchSeat].title.setAttribute('aria-expanded', 'false');
  switchSeat = null;
  limitsControl?.destroy(); limitsControl = null; state.popover = null; popover.hidden = true; dashboardsButton.classList.remove('open'); dashboardsButton.setAttribute('aria-expanded', 'false'); threadsButton.classList.remove('open'); threadsButton.setAttribute('aria-expanded', 'false'); limitsButton.classList.remove('open'); settingsButton.classList.remove('open'); }
function showPopover(name) { if (state.popover === name) return; closePopover(); state.popover = name; popover.hidden = false; popover.classList.remove('chat-switch'); ({ dashboards: dashboardsButton, threads: threadsButton, limits: limitsButton, settings: settingsButton })[name].classList.add('open'); popover.classList.toggle('bottom', name === 'limits' || name === 'settings'); popover.classList.toggle('limits-popover', name === 'limits'); popover.classList.toggle('threads-popover', name === 'threads'); renderPopover(); anchorPopover(); }
function togglePopover(name) {
  if (state.popover === name) closePopover();
  else showPopover(name);
}
function sessions() { return store.getState().sessions || []; }
const isClosed = s => !!s.closed || s.status === 'closed' || s.session_state === 'closed' || s.state === 'closed';
function visibleChats() {
  return filterSidebarSessions(sessions()).filter(s => s.session_kind !== 'assistant_composite' &&
    !hiddenClosed.has(s.stream_id) && !isClosed(s));
}
function chatName(s) { return pendingNames.get(s.stream_id)?.name || s.display_name || s.title || s.session_name; }
function draftFor(s) { return s ? store.getState().drafts?.[s.stream_id] : undefined; }
function working(s) { return s && isWorking(s, draftFor(s), store.getTurnPhase?.(s.stream_id)); }
function target(s) {
  const hostId = (config.hostIds || ['local']).find(id =>
    hostPresentation.streamHost(config, id).toLowerCase() === String(s.host || '').toLowerCase())
    || s.hostId || s.host;
  return [hostId, s.session_name];
}
async function renameChat(id, name) {
  const s = visibleChats().find(row => row.stream_id === id);
  if (!s || isProtected(s) || pendingNames.has(id) || pendingDeletes.has(id)) return;
  const args = target(s);
  if (!args.every(Boolean)) return;
  const pending = { name, confirmed: false, complete: false };
  pendingNames.set(id, pending);
  render();
  try {
    if (!(await cc.chatRename(...args, name))?.ok) pendingNames.delete(id);
    else { pending.complete = true; if (pending.confirmed) pendingNames.delete(id); }
  } catch { pendingNames.delete(id); }
  render();
}
async function deleteChat(id) {
  const s = visibleChats().find(row => row.stream_id === id);
  if (!s || isProtected(s) || pendingNames.has(id) || pendingDeletes.has(id)) return;
  const [hostId, sessionName] = target(s);
  if (!hostId || !sessionName) return;
  pendingDeletes.add(id);
  render();
  try {
    if ((await cc.chatClose(hostId, sessionName, { operatorConfirm: true, force: true }))?.ok) {
      if (sessions().some(row => row.stream_id === id)) hiddenClosed.add(id);
      seen.forget(id);
      const seat = Object.keys(cards).find(key => cards[key].id === id);
      if (seat && seat !== threadSeat()) closeCard(seat);
    }
  } catch {
    // A refusal or failed transport leaves the row and its card alone.
  } finally {
    pendingDeletes.delete(id);
    render();
  }
}
function beforeStoreFrame(frame) {
  // A new or lost connection can see a different scope of sessions (for example the
  // opener filter), so absence only counts between inventories on one connection.
  // Every snapshot, with or without sessions, starts a fresh view; only inventories compare.
  if (frame && (frame.connected === false || frame.type === '__reconnect' || frame.type === 'snapshot')) inventoryIds = null;
  if (frame && (frame.connected === false || frame.type === '__reconnect')) setListCurrent(false);
  if (!frame || frame.connected === false || !Array.isArray(frame.sessions) ||
      !['snapshot', 'session.inventory'].includes(frame.type)) return;
  setListCurrent(true);
  const rows = frame.sessions;
  const ids = new Set(rows.map(s => s.stream_id));
  for (const id of hiddenClosed) if (!ids.has(id)) hiddenClosed.delete(id);
  // A chat closed anywhere leaves the screen: its row says closed, or it drops out of the
  // daemon's open inventory between two inventories on the same connection. A snapshot
  // starts a fresh view, and a chat not listed yet (just started) stays.
  const closed = new Set(rows.filter(isClosed).map(s => s.stream_id));
  const inventory = frame.type === 'session.inventory';
  for (const key of Object.keys(cards)) {
    const id = state.layout[key];
    if (id && id !== NEW_CHAT && (closed.has(id) || (inventory && inventoryIds?.has(id) && !ids.has(id)))) closingCards.add(key);
  }
  if (inventory) inventoryIds = ids;
  if (closingCards.size) queueMicrotask(closeGoneCards);
  for (const s of rows) {
    const p = pendingNames.get(s.stream_id);
    if (p && (s.display_name || s.title || s.session_name) === p.name) {
      p.confirmed = true;
      if (p.complete) pendingNames.delete(s.stream_id);
    }
  }
  inventorySeen ||= rows.length > 0;
  shellBridge?.receiveInventory();
}
const pageVisible = () => shellTransport ? shellBridge?.canMarkSeen(document.hidden) === true : !document.hidden;
function paintChatStatus() {
  hostedDashboards.resume();
  const a = assistantSession();
  const active = new Set(Object.values(cards).filter(card => !card.element.hidden && card.id !== NEW_CHAT).map(card => card.id));
  if (a && !assistant.hidden) active.add(a.stream_id);
  seen.update(sessions().filter(s => !hiddenClosed.has(s.stream_id)), active, pageVisible(), inventorySeen);
  const unread = visibleChats().filter(s => seen.unread(s)).length;
  const assistantUnread = seen.unread(a);
  brand.classList.toggle('assistant-unread', assistant.hidden && assistantUnread);
  shellBridge?.publish({ chats: unread, assistant: Number(assistantUnread) });
  clock.retain(new Set(sessions().filter(s => {
    const turn = store.getTurnState?.(s.stream_id);
    return hasConfirmedWork(s, draftFor(s), turn?.phase);
  }).map(s => s.stream_id)));
  paintWorking();
  if (chatList) paintChatList();
}
let workingTimer = 0;
function paintWorking() {
  const a = assistantSession();
  const now = Date.now();
  brand.classList.toggle('assistant-working', !!working(a));
  const tick = (s, draw) => {
    draw(working(s), clock.elapsed(s, draftFor(s), s ? store.getTurnState?.(s.stream_id) : undefined,
      s ? store.getWorkingElapsedMs?.(s.stream_id, now) : null, now));
  };
  // Only times on screen are counted; a row out of view is cleared, and brought up to date when it returns.
  if (!assistant.hidden) tick(a, showAssistantWorking);
  for (const card of Object.values(cards)) {
    if (card.workingShown()) tick(card.session(), card.showWorking);
    else card.showWorking(false, '');
  }
  // Wake just past the next whole second of a running time, so it steps evenly.
  window.clearTimeout(workingTimer);
  const wait = clock.untilNextSecond(now);
  if (wait !== null) workingTimer = window.setTimeout(paintWorking, wait + 15);
}
function paintChatList() {
  const selected = cards[switchSeat].id;
  chatList.update(visibleChats().sort((a,b) => String(b.last_activity || b.last_event_at || '').localeCompare(String(a.last_activity || a.last_event_at || '')))
    .map(s => ({ id: s.stream_id, name: chatName(s), working: !!working(s), unread: seen.unread(s),
      selected: selected === s.stream_id, protectedRow: isProtected(s),
      pending: pendingNames.has(s.stream_id) || pendingDeletes.has(s.stream_id) })));
}
function openChatSwitch(seat) {
  if (switchSeat === seat) { closePopover(); return; }
  closePopover();
  switchSeat = seat;
  state.popover = 'switch';
  showConversationSwitch(cards[seat].title);
}
function openThreadSwitch(id, title) {
  const toggle = threadSwitch?.title === title;
  closePopover();
  if (toggle) return;
  threadSwitch = { id, title };
  state.popover = 'threads';
  showConversationSwitch(title);
}
function showConversationSwitch(title) {
  title.setAttribute('aria-expanded', 'true');
  popover.hidden = false;
  popover.classList.remove('bottom', 'limits-popover');
  popover.classList.add('chat-switch');
  renderPopover();
  anchorPopover();
}
function chooseChat(id) {
  const seat = switchSeat;
  closePopover();
  if (!seat) return;
  const next = id && id === threadStream() ? THREAD_PANE : id || NEW_CHAT;
  state.layout = layout.switchChat(state.layout, seat, next);
  syncLayout();
  cards[seat].focus();
  render();
}
function assistantSession() { return uniqueAssistantComposite(sessions()); }
function laneNameTargets() {
  return laneInventory.lanes.flatMap(lane => {
    const detail = laneReads.getRead(lane.lane_id, 'goals').reply;
    const goals = detail?.projection?.goals || lane.goals || [];
    return [{ title: lane.title, laneId: lane.lane_id }, ...goals.map(goal => ({ title: goal.title, laneId: lane.lane_id, goalId: goal.goal_id }))];
  });
}
function openLaneTarget(laneId, goalId) {
  if (!lanesControl || !laneId) return;
  if (goalId) lanesControl.openGoal(laneId, goalId); else lanesControl.openLane(laneId);
  setSeatFace('lanes');
  state.layout = layout.show(state.layout, 'lanes', true, innerWidth); syncLayout();
}
function paintTranscript(...args) { return chatWindow.paintTranscript(...args); }
function paintRows(...args) { return chatWindow.paintRows(...args); }
function showEarlier(...args) { return chatWindow.showEarlier(...args); }
function attachTranscriptScroll(...args) { return chatWindow.attachTranscriptScroll(...args); }
function openPicture(transcript, thumbnail, source, addressed) {
  const picture = pictures.pictureFrom(transcript, thumbnail);
  state.layout = layout.follow(state.layout, source, picture.id, innerWidth);
  if (state.layout.dash === picture.id) {
    const exchange = thumbnail.closest('[data-home-exchange]') ? threadContext : null;
    currentPicture = { ...picture, thread: transcript === threadCard || !!exchange, exchange, addressed };
    void pictureViewer.open(picture, () => exchange
      ? exchange.summaryActions.exchangePicture(thumbnail) : imageAttachments.source(thumbnail));
  }
  syncLayout();
}
let assistantQuote = null;
const assistantQuoteBack = button('Back to reply', 'Back to reply', 'assistant-thread-source-back');
assistantQuoteBack.hidden = true;
assistantHead.append(assistantQuoteBack);
function clearAssistantQuote() {
  assistantQuote?.row?.classList.remove('thread-source-highlight');
  assistantQuote = null; assistantQuoteBack.hidden = true;
}
assistantQuoteBack.addEventListener('click', () => {
  const saved = assistantQuote; clearAssistantQuote();
  if (!saved) return;
  assistantThread.scrollTop = restoreTranscriptPlace(assistantInner, saved.place);
  paneFor(assistantInner).pinned = saved.pinned;
  const control = [...assistantInner.querySelectorAll('[data-assistant-thread-source]')].find(node => node.dataset.assistantThreadSource === saved.key);
  control?.focus({ preventScroll: true });
});
async function jumpAssistantQuote(key) {
  let identity;
  try { identity = JSON.parse(key); } catch (_) { return; }
  if (!Array.isArray(identity) || identity.length !== 6) return;
  const [stream, messageId, daemonSeq, threadId, answerId, answerSeq] = identity;
  const current = () => assistantSession()?.stream_id === stream && assistantLabels.labels().has(threadId)
    && assistantItems(stream).some(item => item.messageId === answerId && item.daemonSeq === answerSeq
      && item.threadOrigin?.direction === 'from' && item.threadOrigin.threadId === threadId
      && item.threadOrigin.parent?.streamId === stream && item.threadOrigin.parent.messageId === messageId
      && item.threadOrigin.parent.daemonSeq === daemonSeq);
  if (!current()) return;
  clearAssistantQuote();
  const saved = { key, place: transcriptPlace(assistantInner) || { top: assistantThread.scrollTop }, pinned: paneFor(assistantInner).pinned };
  assistantQuote = saved;
  const row = await chatWindow.revealNativeOccurrence(assistantInner, stream, messageId, daemonSeq, () => assistantQuote === saved && current());
  if (assistantQuote !== saved) return;
  if (!current()) { clearAssistantQuote(); return; }
  if (!row) {
    assistantQuoteBack.textContent = 'Source unavailable · Back'; assistantQuoteBack.hidden = false; return;
  }
  saved.row = row; row.classList.add('thread-source-highlight');
  row.scrollIntoView?.({ block: 'center' });
  assistantQuoteBack.textContent = 'Back to reply'; assistantQuoteBack.hidden = false;
}
function copyChatText(copy) {
  void navigator.clipboard.writeText(copy.dataset.copyText || '');
  copy.textContent = 'Copied';
  setTimeout(() => { copy.textContent = 'Copy'; }, 1200);
}
function attachTranscript(transcript, source) {
  attachTranscriptScroll(transcript, () => paintTranscript(transcript, transcript.dataset.streamId));
  transcript.addEventListener('click', event => {
  if (transcript === assistantInner) {
    const origin = event.target.closest('[data-assistant-thread-open]');
    if (origin && assistantLabels.labels().has(origin.dataset.assistantThreadOpen)) {
      ordinaryThreadLink = origin.dataset.assistantThreadOpen;
      try { if (state.popover === 'threads') closePopover(); openThreads(); } finally { ordinaryThreadLink = null; }
      return;
    }
    const quote = event.target.closest('[data-assistant-thread-source]');
    if (quote) { void jumpAssistantQuote(quote.dataset.assistantThreadSource); return; }
    const reply = event.target.closest('[data-assistant-thread-reply]');
    if (reply) { void addressAssistantReply(reply.dataset.assistantThreadReply, reply.dataset.assistantThreadMessage); return; }
  }
  const historyButton = event.target.closest('.next-history-retry,.next-history-earlier');
  // A selection holds the transcript still; asking for history lets go of it.
  if (historyButton && selecting(transcript)) document.getSelection().removeAllRanges();
  if (historyButton?.matches('.next-history-retry')) { historyReads.retry(transcript.dataset.streamId); render(); return; }
  if (historyButton) { void showEarlier(transcript); return; }
  const dashboardLink = event.target.closest('[data-next-dashboard-link]');
  if (dashboardLink) {
    followDashboardLink(source, dashboardLink.dataset.nextDashboardLink);
    return;
  }
  const thumbnail = event.target.closest(pictures.selector);
  if (thumbnail) {
    openPicture(transcript, thumbnail, source);
    return;
  }
  const laneLink = event.target.closest('.next-lane-name-link');
  if (laneLink && transcript === assistantInner) { openLaneTarget(laneLink.dataset.laneId, laneLink.dataset.goalId); return; }
  const laneUpdate = event.target.closest('.slot-chat-lane-update[data-lane-id]');
  if (laneUpdate && transcript === assistantInner) { openLaneTarget(laneUpdate.dataset.laneId); return; }
  const copy = event.target.closest('.slot-chat-copy-btn');
  if (copy) copyChatText(copy);
  const retry = event.target.closest('.slot-chat-send-retry');
  if (retry) store.retryOptimisticSend(retry.dataset.optimisticId);
  const discard = event.target.closest('.slot-chat-send-discard');
  if (discard) {
    if (addressedThread?.sent === discard.dataset.optimisticId) addressedThread.sent = null;
    store.discardFailedOptimisticSend(discard.dataset.optimisticId);
  }
  const sendNow = event.target.closest('.slot-chat-send-now');
  if (sendNow && store.canSendQueuedNow(sendNow.dataset.streamId, sendNow.dataset.optimisticId)) store.sendQueuedNow(sendNow.dataset.streamId, sendNow.dataset.optimisticId);
  });
}
attachTranscript(assistantInner, 'assistant');
let labelFrame = false;
function scheduleVisibleLabels() {
  if (labelFrame) return;
  labelFrame = true;
  window.requestAnimationFrame(() => {
    labelFrame = false;
    assistantLabels.viewportChanged();
  });
}
assistantThread.addEventListener('scroll', scheduleVisibleLabels, { passive: true });
document.addEventListener('visibilitychange', scheduleVisibleLabels);
if (window.ResizeObserver) {
  const labelSize = new window.ResizeObserver(scheduleVisibleLabels);
  labelSize.observe(assistantThread);
  labelSize.observe(assistantInner);
}
assistantInner.addEventListener('keydown', event => { const update = event.target.closest('.slot-chat-lane-update[data-lane-id]'); if (update && (event.key === 'Enter' || event.key === ' ')) { event.preventDefault(); openLaneTarget(update.dataset.laneId); } });
function renderPopover() {
  if (state.popover === 'threads') {
    popover.classList.toggle('next-chat-list-popover', !!threadSwitch);
    if (!threadsControl) threadsControl = mountThreadPopover(popover, {
      allowPairing: pairingRequested,
      initialThreadId: ordinaryThreadLink,  env: window, recorderOptions: microphone.recorderOptions, onClose: closeThread, onReady: anchorPopover,
      onNavigate: navigateThread, onBinding: bindThread, onSummary: updateThreadSummary, jumpNativeSource, markLinks,
      questionController: () => questionsControl, onDeliveryStates: followRecords,
      onQuestion: async (id, control, valid) => {
        const context = threadContext, seat = threadSeat(), stream = threadStream();
        if (!control || !seat || !stream || !valid() || cards[seat].id !== stream) return false;
        await questionNotifications.refreshIdentities();
        if (threadContext !== context || !valid() || cards[seat].id !== stream) return false;
        const chat = chatFor(cards[seat].transcript);
        if (!chat.openQuestion(id)) return false;
        return control.jump(() => chat.findQuestion(id), () => valid() && threadContext === context && cards[seat].id === stream);
      }, onFiling: colorThreadMark, leadChange, onRevoke: revokeThreadPicture, onSwitch: openThreadSwitch, switchFrom: threadSwitch?.id, attachTranscriptScroll, onFullScreen: () => toggleChatFullScreen(threadSeat()), icons,
      getInventory: () => ({ inventory: laneInventory, inventoryCurrent: laneInventoryCurrent }),
      subscribeInventory: listener => { laneListeners.add(listener); return () => laneListeners.delete(listener); },
    });
    return;
  }
  const isChatList = state.popover === 'switch';
  popover.classList.toggle('next-chat-list-popover', isChatList);
  if (isChatList) {
    if (!chatList) {
      popover.replaceChildren();
      chatList = mountChatList(popover, { choose: chooseChat, rename: renameChat, remove: deleteChat });
    }
    paintChatList();
    return;
  }
  if (state.popover === 'settings' && settingsFields) return;
  if (state.popover === 'limits' && limitsControl) { limitsControl.update({ limits: store.getLimits(), hosts: state.hosts }); return; }
  popover.replaceChildren();
  if (state.popover === 'dashboards') {
    const visible = layout.fits(state.layout, innerWidth).cards.includes('dash');
    const choices = dashboardChoices(innerWidth, visible ? state.layout.dash : null, { hosted: hostedDashboards.state, hiddenBoards: dashboardVisibility?.hidden_boards });
    for (const { name, active, hostedId, adapterId, retry } of choices) {
      const row = button(name, '', retry ? 'dashboard-choice dashboard-retry' : 'dashboard-choice');
      row.textContent = name;
      if (retry) {
        row.onclick = () => { void hostedDashboards.read(); };
      } else {
        row.setAttribute('aria-pressed', String(active));
        row.onclick = () => {
          closePopover();
          if (active) closeDashboard();
          else if (hostedId) openCatalog('hosted:' + hostedId);
          else if (adapterId) openCatalog('adapter:' + adapterId);
          else openDesign();
        };
      }
      popover.append(row);
    }
  } else if (state.popover === 'settings') {
    const heading = node('div', 'theme-heading', popover);
    heading.textContent = 'Theme';
    const grid = node('div', 'themes', popover);
    const sidebar = node('div', 'sidebar-setting', popover);
    node('div', 'theme-heading', sidebar).textContent = 'Sidebar';
    const choices = node('div', 'sidebar-choices', sidebar);
    choices.setAttribute('role', 'group');
    choices.setAttribute('aria-label', 'Sidebar');
    const themeChoices = new Map();
    const railChoices = new Map();
    const paintSettings = () => {
      const currentTheme = document.documentElement.dataset.theme || 'dark';
      for (const [name, control] of themeChoices) {
        control.classList.toggle('on', currentTheme === name);
        control.setAttribute('aria-pressed', String(currentTheme === name));
      }
      for (const [name, control] of railChoices)
        control.setAttribute('aria-pressed', String(state.layout.rail === name));
    };
    for (const theme of ['dark', 'light', 'cosmic']) {
      const row = button(theme, `<span class="theme-preview sw-${theme}" aria-hidden="true"><span class="theme-mini"><i></i><b></b></span></span><span>${theme[0].toUpperCase() + theme.slice(1)}</span>`, 'theme-choice');
      row.onclick = () => {
        document.documentElement.classList.add('swap');
        document.documentElement.dataset.theme = theme;
        saveSetting('pentacle.next.theme', theme);
        paintSettings();
        requestAnimationFrame(() => document.documentElement.classList.remove('swap'));
      };
      themeChoices.set(theme, row);
      grid.append(row);
    }
    for (const value of ['left', 'top']) {
      const label = value === 'left' ? 'Left' : 'Top';
      const choice = button(label, label, 'sidebar-choice');
      choice.onclick = () => {
        state.layout = layout.setRail(state.layout, value);
        saveSetting(railKey, value);
        syncLayout();
        paintSettings();
        choice.focus();
      };
      railChoices.set(value, choice);
      choices.append(choice);
    }
    paintSettings();
    settingsFields = mountSettingsFields(popover, {reading, microphone});
  } else if (state.popover === 'limits') {
    const hostIds = Array.isArray(config.hostIds) && config.hostIds.length ? config.hostIds : ['local'];
    const hostOrder = hostIds.map(id => hostPresentation.streamHost(config, id));
    limitsControl = mountLimitsView(popover, { localHost: hostPresentation.streamHost(config, 'local'), hostOrder,
      hostLabel: host => { const id = hostIds.find(item => hostPresentation.streamHost(config, item).toLowerCase() === String(host).toLowerCase()) || host; return hostPresentation.hostLabel(config, id); } });
    limitsControl.update({ limits: store.getLimits(), hosts: state.hosts });
  }
}
// The chats on screen. One a pane covers is released, and read again when it returns.
// A layout pass sets focus once, after every card has its stream and visibility:
// the store announces a pin change at once, and a render then must not see half a layout.
function focusOnScreen() {
  if (layingOut) return;
  const ids = Object.values(cards).filter(card => !card.element.hidden).map(card => card.id);
  historyReads.focus([assistant.hidden ? null : assistantSession()?.stream_id, ...ids].filter(id => id && id !== NEW_CHAT));
}
function render() {
  const a = assistantSession();
  const protectedHome = a?.capabilities?.protected_home_v1 === true;
  if (threadsProtection !== protectedHome) {
    threadsProtection = protectedHome;
    if (activeThread) closeThread();
    if (state.popover === 'threads') {
      threadsControl?.destroy();
      threadsControl = null;
      popover.replaceChildren();
    }
  }
  if (earlierAssistantReader && (a?.stream_id !== earlierAssistantReader.streamId
      || a?.capabilities?.shared_home_history_v1 !== true)) earlierAssistantReader.close();
  earlierAssistantReader?.refresh();
  void earlierAssistantReader?.checkScope();
  if (protectedHome && pendingThreadLink) void openProtectedThreadLink(a);
  const seat = threadSeat();
  if (!layingOut && seat && cards[seat].id !== threadStream()) syncLayout();
  focusOnScreen();
  paintTranscript(assistantInner, a?.stream_id); mountAssistantComposer(a?.stream_id);
  const assistantName = a?.assistant_display_name || a?.display_name || a?.title || 'Assistant'; brand.setAttribute('aria-label', assistantName); brand.title = assistantName;
  assistantTitle.textContent = assistantName;
  const assistantAction = state.layout.overlay ? `Put ${assistantName} on the page` : state.layout.solo === 'assistant' ? 'Leave full screen' : 'Full screen';
  keepButton.setAttribute('aria-label', assistantAction);
  keepButton.title = assistantAction;
  keepButton.innerHTML = state.layout.overlay ? icons.page : state.layout.solo === 'assistant' ? icons.unfull : icons.full;
  for (const card of Object.values(cards)) card.render();
  paintChatStatus();
  const meters = document.createElement('span'); meters.className = 'rail-meters'; meters.setAttribute('aria-hidden', 'true'); for (const limit of store.getLimits()) { const bar = document.createElement('i'); bar.style.height = `${Math.max(3, Math.round((limit.pct || 0) * 0.13) + 3)}px`; meters.append(bar); } limitsButton.replaceChildren(meters);
  if (state.popover) renderPopover();
}
function syncLayout(admitted = null) {
  const seat = threadSeat();
  const stream = seat && threadStream();
  if (seat && !stream && threadContext?.chat && cards[seat].id === threadContext.chat.stream_id) {
    threadContext.hue = 'neutral';
    threadContext.summaryActions?.clearExchanges?.();
    activeThread?.invalidateFiling(threadContext.id);
  }
  if (!stream || stream === NEW_CHAT || cards[seat].id !== stream) chatWindow.clearBoundMarkers();
  if (stream && stream !== NEW_CHAT) {
    const other = seat === 'chat' ? 'chat2' : 'chat';
    if (state.layout[other] === stream) state.layout = layout.shut(state.layout, other, innerWidth);
  }
  if (currentPicture?.thread && state.layout.dash === currentPicture.id
      && (!seat || (currentPicture.exchange && (!stream || currentPicture.exchange !== threadContext))))
    state.layout = pictures.leavePicture(state.layout, innerWidth);
  document.documentElement.dataset.rail = state.layout.rail;
  const visible = layout.fits(state.layout, innerWidth);
  if ((visible.assistant || innerWidth < layout.PHONE_WIDTH) && state.layout.overlay) state.layout = layout.dismissAssistant(state.layout);
  const overlay = state.layout.overlay;
  // A recording after its Stop is a message: it stays or goes out while the chat is away.
  if (!assistant.hidden && !visible.assistant && !overlay && assistantComposerControl?.recording() !== 'stopped') void assistantComposerControl?.cancelRecording();
  assistant.hidden = !visible.assistant && !overlay;
  assistant.classList.toggle('assistant-overlay', overlay);
  keepButton.hidden = !overlay && (innerWidth < layout.PHONE_WIDTH || !visible.assistant || (!state.layout.solo && !visible.cards.some(key => key !== 'lanes')));
  const assistantName = assistantTitle.textContent || 'Assistant';
  const assistantAction = overlay ? `Put ${assistantName} on the page` : state.layout.solo === 'assistant' ? 'Leave full screen' : 'Full screen';
  keepButton.setAttribute('aria-label', assistantAction); keepButton.title = assistantAction;
  keepButton.innerHTML = overlay ? icons.page : state.layout.solo === 'assistant' ? icons.unfull : icons.full;
  for (const [key, card] of Object.entries(cards)) if (card.id !== (key === seat ? stream : state.layout[key])) card.saveHistory();
  layingOut = true;
  for (const [key, card] of Object.entries(cards)) {
    if (key === seat && !stream) delete card.element.dataset.pane;
    else card.element.dataset.pane = key;
    const id = key === seat ? stream : state.layout[key];
    const bound = key === seat && stream ? threadContext : null;
    card.setStream(id, id && admitted?.stream_id === id ? admitted : null, bound);
    if (bound) chatFor(card.transcript).setQuestions(questionsControl, { threadId: bound.id, questions: bound.summaryModel?.questions, review: bound.summaryModel?.review, verify: bound.summaryActions?.verifyQuestion });
    else chatFor(card.transcript).clearQuestions();
    card.setThreadMarkHue(key === seat && stream ? threadContext.hue : 'neutral');
    card.setVisible(!!id && visible.cards.includes(key), state.layout.solo === key, overlay);
  }
  if (!seat || stream) delete threadCard.dataset.pane;
  if (!seat && activeThread) { activeThread.destroy(); activeThread = null; threadContext = null; }
  const threadVisible = !!seat && visible.cards.includes(seat);
  threadCard.hidden = !threadVisible || !!stream;
  threadsButton.classList.toggle('on', threadVisible);
  if (seat && !stream) {
    threadCard.dataset.pane = seat;
    setChatFullScreen(threadCard.querySelector('.fullscreen'), icons, state.layout.solo === seat);
  }
  designCard.hidden = !visible.cards.includes('dash') || !state.layout.dash.startsWith('design:');
  const catalogId = visible.cards.includes('dash') ? catalogSlotId(state.layout.dash) : null;
  const catalogEntry = catalogId ? hostedDashboards.find(catalogId) : null;
  const catalogTarget = catalogSlotTarget(state.layout.dash);
  // A mounted board stays until `followCatalog` lets it go.
  const openSlot = catalogId && [hostedMounted?.slot, catalogSlot(catalogEntry, catalogTarget)].includes(state.layout.dash) ? state.layout.dash : null;
  if ((hostedMounted?.slot ?? null) !== openSlot) {
    hostedMounted?.unmount();
    hostedMounted = null;
    if (openSlot) {
      hostedTitle.textContent = catalogEntry.name;
      hostedCard.hidden = false;
      hostedMounted = { slot: openSlot, runs: catalogEntry.url || catalogEntry.code, unmount: mountCatalogEntry(catalogEntry, catalogTarget) };
    }
  }
  hostedCard.hidden = !hostedMounted;
  reportCard.hidden = !visible.cards.includes('dash') || !isReportSlot(state.layout.dash);
  // The way back to the Questions card under 600 px holds while Design or a report is shown.
  if (designCard.hidden && reportCard.hidden) designReturn = false;
  if (reportShown && state.layout.dash !== reportShown) {
    reportShown = null;
    reportBody.replaceChildren();
    questionsControl?.reportClosed();
  }
  const dashboardVisible = !designCard.hidden || !hostedCard.hidden || !reportCard.hidden;
  stage.classList.toggle('has-design', dashboardVisible);
  pictureCard.hidden = !visible.cards.includes('dash') || !layout.isPicture(state.layout.dash);
  stage.classList.toggle('has-picture', !pictureCard.hidden);
  const full = designCard.querySelector('.design-full');
  const fullLabel = state.layout.solo === 'dash' ? 'Leave full screen' : 'Full screen';
  hostedFull.hidden = innerWidth < layout.PHONE_WIDTH;
  hostedFull.setAttribute('aria-label', fullLabel);
  hostedFull.title = fullLabel;
  full.setAttribute('aria-label', fullLabel);
  full.title = fullLabel;
  pictureFull.hidden = innerWidth < layout.PHONE_WIDTH;
  pictureFull.setAttribute('aria-label', fullLabel);
  pictureFull.title = fullLabel;
  pictureFull.setAttribute('aria-pressed', String(state.layout.solo === 'dash'));
  lanesCard.hidden = !visible.cards.includes('lanes');
  lanesCard.classList.toggle('alone', !lanesCard.hidden && visible.cards.length === 1 && assistant.hidden);
  // Lanes draws again when its card comes back on screen, and leaves once when it goes.
  lanesControl?.visibilityChanged();
  stageLayout.paint();
  layingOut = false;
  focusOnScreen();
  for (const card of Object.values(cards)) card.settle();
  brand.classList.toggle('on', visible.assistant || overlay);
  brand.setAttribute('aria-pressed', String(visible.assistant || overlay));
  dashboardsButton.classList.toggle('on', dashboardVisible);
  dashboardsButton.setAttribute('aria-pressed', String(dashboardVisible));
  paintSeatFace();
  if (currentPicture && state.layout.dash !== currentPicture.id) {
    currentPicture = null;
    pictureViewer.close();
  }
  for (const transcript of transcripts) pictures.markPictures(transcript, pictureCard.hidden ? null : currentPicture?.id);
  if (designOpen && !state.layout.dash?.startsWith('design:')) {
    designOpen = false;
    currentDesignPath = designShown = null;
    designViewer.close();
    history.replaceState(history.state, '', '/');
  }
  if (state.popover === 'dashboards') renderPopover();
  if ((switchSeat && cards[switchSeat].element.hidden) || (threadSwitch && threadSwitch.title.closest('.chat-card')?.hidden !== false)) closePopover();
  paintChatStatus();
  anchorPopover();
  syncDesignLinkMarks();
}

// Every typed link is pressed while its Design path or catalog slot is on screen.
function markLinks(transcript) {
  markDesignLinks(transcript, designCard.hidden ? null : currentDesignPath);
  markDashboardLinks(transcript, hostedMounted?.slot ?? null);
}

function syncDesignLinkMarks() {
  const open = earlierAssistantReader?.transcript;
  for (const transcript of [assistantInner, threadCard, ...Object.values(cards).map(card => card.transcript), ...(open ? [open] : [])]) {
    markLinks(transcript);
  }
}

// The viewer's target carries the review that owns what it shows; the address is the rest.
function onDesignNavigate(shown) {
  const target = shown && { ...shown };
  if (target) delete target.owner;
  designShown = target;
  const path = core.buildDesignPath(target ?? undefined, 'workspace');
  currentDesignPath = path;
  // Keep the shared slot keyed to what the viewer actually shows after stepping,
  // going Home or following a link whose screen no longer exists.
  state.layout = { ...state.layout, dash: 'design:' + path };
  replaceDesignAddress(window, target, 'workspace');
  syncDesignLinkMarks();
}

// `context.review` is the question a review card opened its set from.
function openDesign(target = null, context = null) {
  const path = core.buildDesignPath(target ?? undefined, 'workspace');
  closePopover();
  state.layout = layout.show(state.layout, 'dash', 'design:' + path, innerWidth);
  openDesignViewer(target, context);
}

// Every typed link's click: a Design path, or a catalog slot this page's catalog still opens.
function followDashboardLink(source, slot) {
  if (slot?.startsWith('design:')) { followDesignLink(source, slot.slice('design:'.length)); return; }
  if (!slot || catalogSlot(hostedDashboards.find(catalogSlotId(slot)), catalogSlotTarget(slot)) !== slot) return;
  closePopover();
  state.layout = layout.follow(state.layout, source, slot, innerWidth);
  syncLayout();
}

function followDesignLink(source, path) {
  const route = parseDesignRoute(path);
  if (route?.mode !== 'workspace') return;
  closePopover();
  state.layout = layout.follow(state.layout, source, 'design:' + path, innerWidth);
  if (state.layout.dash) openDesignViewer(route.target);
  else syncLayout();
}

function openDesignViewer(target, context = null) {
  currentDesignPath = null;
  designShown = target;
  syncLayout();
  designOpen = true;
  void designViewer.open(target, context);
}

function toggleDashboardFullScreen() {
  state.layout = layout.toggleFullScreen(state.layout, 'dash', innerWidth);
  syncLayout();
}

function openCatalog(slot) {
  closePopover();
  state.layout = layout.show(state.layout, 'dash', slot, innerWidth);
  syncLayout();
}

// Under 600 px, Design opened from a question card takes the stage; closing it brings the Questions card back.
let designReturn = false;
function closeDashboard() {
  const back = designReturn && innerWidth < layout.PHONE_WIDTH;
  designReturn = false;
  state.layout = layout.shut(state.layout, 'dash', innerWidth);
  syncLayout();
  if (back) setLanesVisible(true, 'questions');
}

const stageLayout = mountStageLayout({
  stage, brand, onAssistantDrop: () => { if (!assistant.hidden) assistantComposerControl?.focus(); }, panes: () => ({ assistant, chat: seatElement('chat'), chat2: seatElement('chat2'),
    dash: !pictureCard.hidden ? pictureCard : !hostedCard.hidden ? hostedCard : !reportCard.hidden ? reportCard : designCard, lanes: lanesCard }),
  getState: () => state.layout,
  onLayout: next => { state.layout = next; syncLayout(); },
  onLift: () => { closePopover(); dismissOverlay(); },
});
function dismissOverlay() {
  if (!state.layout.overlay) return;
  state.layout = layout.dismissAssistant(state.layout);
  syncLayout();
}
function anchorPopover() {
  if (!state.popover) return;
  const title = threadSwitch?.title || (switchSeat && cards[switchSeat].title);
  if (title) {
    const rect = title.getBoundingClientRect();
    const low = title.closest('.card-title').getBoundingClientRect().bottom;
    popover.style.setProperty('--switch-x', Math.max(8, Math.min(rect.left - 8, innerWidth - 324)) + 'px');
    popover.style.setProperty('--switch-y', Math.min(low + 6, innerHeight - 70) + 'px');
    return;
  }
  const anchor = ({ dashboards: dashboardsButton, threads: threadsButton,
    limits: limitsButton, settings: settingsButton })[state.popover].getBoundingClientRect();
  const top = rail.getBoundingClientRect().bottom;
  const maxLeft = innerWidth - popover.offsetWidth - 8;
  const maxTop = innerHeight - popover.offsetHeight - 8;
  popover.style.setProperty('--anchor-x', `${Math.max(8, Math.min(anchor.left, maxLeft))}px`);
  const anchorTop = state.popover === 'threads' ? Math.min(anchor.top, 82) : anchor.top;
  popover.style.setProperty('--anchor-y', `${Math.max(8, Math.min(anchorTop, maxTop))}px`);
  popover.style.setProperty('--rail-bottom', `${top}px`);
}
function openChat(id) {
  if (id && id !== NEW_CHAT && id === threadStream()) id = THREAD_PANE;
  state.layout = layout.show(pictures.leavePicture(state.layout, innerWidth), 'chat', id, innerWidth);
  syncLayout();
  cards[state.layout.last]?.focus();
  render();
}
function admitChat(key, id, session) {
  state.layout = layout.replaceChat(state.layout, key, id);
  syncLayout(session);
  cards[state.layout.last]?.focus();
  render();
}
function closeGoneCards() {
  const keys = [...closingCards];
  closingCards.clear();
  for (const key of keys) if (state.layout[key] && state.layout[key] !== NEW_CHAT) closeCard(key);
}
function closeCard(key) {
  state.layout = layout.shut(state.layout, key, innerWidth);
  syncLayout();
  render();
}
function toggleChatFullScreen(key) {
  state.layout = layout.toggleFullScreen(state.layout, key, innerWidth);
  syncLayout();
}
function showAssistant() {
  closePopover();
  const wasOnStage = layout.fits(state.layout, innerWidth).assistant;
  const wasOverlay = state.layout.overlay;
  state.layout = layout.toAssistant(state.layout, innerWidth);
  syncLayout();
  if (!wasOnStage && !wasOverlay && !assistant.hidden && innerWidth >= layout.PHONE_WIDTH) assistantComposerControl?.focus();
}
function openEarlierAssistantHistory(streamId, sourceId, scope, place, anchorKey) {
  earlierAssistantReader?.close();
  const dialog = node('dialog', 'threads-view assistant-earlier-history', document.body);
  dialog.setAttribute('aria-label', 'Earlier history');
  const frame = node('section', 'threads-detail', dialog);
  const closeButton = node('button', 'threads-older', frame);
  closeButton.textContent = 'Back to conversation';
  const body = node('div', 'thread threads-history', frame);
  const older = node('button', 'threads-older', body);
  older.hidden = true;
  const transcript = node('div', 'thread-inner', body);
  const entries = new Map();
  const markers = promiseMarkers(cc, window);
  let boundary = null, loading = false, checkingScope = false, rendered;
  function accept(page) {
    boundary = rememberBoundary(boundary, page);
    older.hidden = boundary.state === 'finished';
    older.textContent = boundary.state === 'unknown' ? 'Retry earlier history' : 'Load earlier messages';
  }
  function matchesScope(current) {
    return current?.namespace === scope.namespace && current.connectionGeneration === scope.connectionGeneration;
  }
  async function fetchBlob(key) {
    if (!dialog.open || !matchesScope(await cc.threadScopeGet())) return null;
    const result = await cc.chatFetchBlob(key);
    return dialog.open && matchesScope(await cc.threadScopeGet()) ? result : null;
  }
  const images = createImageAttachments(fetchBlob);
  async function checkScope() {
    if (!dialog.open || earlierAssistantReader !== reader || checkingScope) return;
    checkingScope = true;
    try {
      if (!matchesScope(await cc.threadScopeGet?.())) reader.close();
    } catch { reader.close(); }
    finally { checkingScope = false; }
  }
  function refresh() {
    if (!dialog.open || earlierAssistantReader !== reader) return;
    const visible = new Set(store.selectSessionDetail(streamId, { visibleCount: 'all', includeDraft: false })
      ?.transcriptItems.map(item => item.messageId));
    const rows = [...entries.values()].filter(entry => {
      const message = entry.subjectKind === 'publication' ? `publication:${entry.subjectId}` : entry.subjectId;
      return entry.subjectStream !== streamId || !visible.has(message);
    });
    const stamp = JSON.stringify([rows.map(row => row.identity), hostedDashboards.state?.entries]);
    if (stamp === rendered) return;
    rendered = stamp;
    renderLedgerHistory(transcript, rows.reverse());
    hydrateDesignPreviews(transcript, fetchBlob);
    // A pictured link whose board is not in the catalog is an ordinary picture.
    images.hydrate(transcript);
    markLinks(transcript);
    markers.showHistory(transcript, 'home', streamId, rows);
    if (!rows.length && (anchorKey === null || boundary?.state === 'finished')) chatFor(transcript).clear('Earlier history unavailable');
  }
  const reader = { streamId, transcript, refresh, checkScope, close: () => { entries.clear(); if (dialog.open) dialog.close(); } };
  earlierAssistantReader = reader;
  dialog.addEventListener('close', () => {
    markers.clear();
    chatFor(transcript).destroy();
    dialog.remove();
    if (earlierAssistantReader !== reader) return;
    earlierAssistantReader = null;
    if (place && assistantSession()?.stream_id === streamId) assistantThread.scrollTop = restoreTranscriptPlace(assistantInner, place);
  }, { once: true });
  closeButton.onclick = reader.close;
  transcript.addEventListener('click', async event => {
    const link = event.target.closest('[data-next-dashboard-link]');
    const thumbnail = !link && event.target.closest(pictures.selector);
    if (!link && !thumbnail?.dataset.viewerSrc) return;
    try {
      if (!dialog.open || !matchesScope(await cc.threadScopeGet())) return;
      reader.close();
      if (link) followDashboardLink('assistant', link.dataset.nextDashboardLink);
      else openPicture(assistantInner, thumbnail, 'assistant');
    } catch { reader.close(); }
  });
  async function load() {
    if (!dialog.open || loading || boundary?.state === 'finished' || anchorKey === null) return;
    loading = true;
    older.disabled = true;
    const cursor = boundary?.cursor;
    const first = !cursor;
    try {
      let reply;
      try {
        reply = await cc.threadHomeHistory(scope.namespace, sourceId, cursor ?? null, first ? anchorKey : undefined);
      } catch (error) {
        // Only an explicit timeout is safe to retry after a scoped RPC fails.
        if (error?.code !== 'thread_read_timeout') throw error;
      }
      const current = await cc.threadScopeGet();
      if (!dialog.open || earlierAssistantReader !== reader) return;
      if (!matchesScope(current)) { reader.close(); return; }
      if (reply === undefined) { accept(); return; }
      if (reply?.error_code || reply?.type !== 'thread_ledger.assistant.home.history.ok'
          || reply.source_thread_id !== sourceId || reply.stream_id !== streamId) {
        reader.close(); return;
      }
      let page;
      try {
        page = readAssistantHistoryPage(reply, sourceId, streamId, first ? anchorKey : undefined, cursor);
      } catch {
        // A rejected continuation cannot move the anchor or replace authorized rows.
        accept(); return;
      }
      const top = body.scrollTop, height = body.scrollHeight;
      for (const entry of page.entries) entries.set(JSON.stringify(entry.identity), entry);
      accept(page);
      rendered = undefined;
      refresh();
      if (first && anchorKey) body.scrollTop = body.scrollHeight;
      else if (!first) body.scrollTop = top + body.scrollHeight - height;
    } catch {
      if (earlierAssistantReader === reader) reader.close();
    } finally {
      loading = false;
      older.disabled = false;
    }
  }
  older.onclick = () => void load();
  dialog.showModal();
  if (anchorKey === null) refresh();
  else void load();
}
async function openProtectedThreadLink(session) {
  const threadId = pendingThreadLink;
  pendingThreadLink = null;
  const query = new URLSearchParams(location.search);
  let messageId = query.get('message');
  try {
    const ledgerParam = query.get('ledgerAnchor');
    const requestedAnchor = ledgerParam && decodeThreadTimelineKey(JSON.parse(ledgerParam));
    if (ledgerParam && (!requestedAnchor || messageId)) return;
    const scope = await cc.threadScopeGet?.();
    if (!scope) return;
    let resolved;
    try {
      resolved = await cc.threadHomeResolve?.(scope.namespace, threadId, messageId, ...(requestedAnchor ? [requestedAnchor] : []));
    } catch (_) {
      if (messageId || ledgerParam) return;
    }
    const current = await cc.threadScopeGet?.();
    if (!messageId && !ledgerParam && /^thr-[a-f0-9]{32}$/.test(threadId)
        && (!resolved || resolved.type === 'thread_ledger.assistant.home.resolve.error')
        && current?.namespace === scope.namespace && current.connectionGeneration === scope.connectionGeneration
        && assistantSession()?.stream_id === session.stream_id && !activeThread && !state.popover) {
      ordinaryThreadLink = threadId;
      try { openThreads(); } finally { ordinaryThreadLink = null; }
      return;
    }
    const anchor = decodeThreadTimelineKey(resolved?.ledger_anchor);
    if (current?.namespace !== scope.namespace || current.connectionGeneration !== scope.connectionGeneration
        || assistantSession()?.stream_id !== session.stream_id
        || resolved?.type !== 'thread_ledger.assistant.home.resolve.ok' || resolved.source_thread_id !== threadId
        || resolved.stream_id !== session.stream_id || messageId && resolved.message_id !== messageId
        || requestedAnchor && JSON.stringify(requestedAnchor) !== JSON.stringify(anchor)) return;
    if (!messageId && typeof resolved.message_id === 'string') messageId = resolved.message_id;
    if (assistant.hidden) showAssistant();
    const place = transcriptPlace(assistantInner) || { top: assistantThread.scrollTop };
    const sameReader = () => assistantSession()?.stream_id === session.stream_id
      && assistantInner.dataset.streamId === session.stream_id && !assistant.hidden;
    if (messageId) {
      const row = await chatWindow.revealNativeMessage(assistantInner, session.stream_id, messageId, sameReader);
      if (row) { row.scrollIntoView?.({ block: 'center' }); return; }
    }
    if (sameReader() && resolved.earlier_history === true && assistantSession()?.capabilities?.shared_home_history_v1 === true) {
      openEarlierAssistantHistory(session.stream_id, threadId, scope, place, messageId ? anchor : anchor ?? undefined);
    }
  } catch { /* Treat an unavailable protected link like an unavailable thread. */ }
}
brand.onclick = showAssistant;
keepButton.onclick = () => {
  state.layout = state.layout.overlay ? layout.keepAssistant(state.layout, innerWidth) : layout.toggleFullScreen(state.layout, 'assistant', innerWidth);
  syncLayout();
  if (!assistant.hidden) assistantComposerControl?.focus();
};
function lanesVisible() { return layout.fits(state.layout, innerWidth).cards.includes('lanes'); }
function paintSeatFace() {
  lanesFace.hidden = seatFace !== 'lanes';
  questionsFace.hidden = seatFace !== 'questions';
  const open = !lanesCard.hidden;
  lanesButton.classList.toggle('on', open && seatFace === 'lanes');
  questionsButton.classList.toggle('on', open && seatFace === 'questions');
  lanesButton.setAttribute('aria-pressed', String(open && seatFace === 'lanes'));
  questionsButton.setAttribute('aria-pressed', String(open && seatFace === 'questions'));
  lanesControl?.visibilityChanged();
}
// The face shown in the seat. Questions keeps its place when Lanes takes the seat; leaving it lets go of a design opened for it.
function setSeatFace(face) {
  if (seatFace === face) return;
  if (seatFace === 'questions') questionsControl?.leaveCard();
  seatFace = face;
  if (face === 'questions') questionsControl?.openCard(); else lanesControl?.render();
  paintSeatFace();
}
function setLanesVisible(visible, face = 'lanes') {
  closePopover();
  if (visible) setSeatFace(face);
  else if (seatFace === 'questions') questionsControl?.leaveCard();
  state.layout = visible ? layout.show(state.layout, 'lanes', true, innerWidth) : layout.shut(state.layout, 'lanes', innerWidth);
  syncLayout();
}
// A rail button opens its face, swaps to it, or closes the seat when its face is already showing.
function seatButton(face) {
  if (lanesVisible() && seatFace === face) setLanesVisible(false);
  else setLanesVisible(true, face);
}
lanesButton.onclick = () => seatButton('lanes');
dashboardsButton.onclick = () => {
  togglePopover('dashboards');
  if (state.popover === 'dashboards') void hostedDashboards.read();
  dashboardsButton.setAttribute('aria-expanded', String(state.popover === 'dashboards'));
};
function showShellView(destination) {
  switch (destination) {
    case 'assistant':
      showAssistant();
      break;
    case 'lanes':
    case 'questions':
      if (lanesVisible() && seatFace === destination) closePopover();
      else setLanesVisible(true, destination);
      break;
    case 'dashboards':
      if (innerWidth < layout.PHONE_WIDTH) {
        if (designCard.hidden) openDesign();
        else closePopover();
      } else {
        showPopover('dashboards');
        void hostedDashboards.read();
        dashboardsButton.setAttribute('aria-expanded', 'true');
      }
      break;
  }
}
threadsButton.setAttribute('aria-controls', popover.id); threadsButton.setAttribute('aria-expanded', 'false');
threadsButton.onclick = () => { if (state.popover === 'threads') closePopover(); else openThreads(true); };
questionsButton.onclick = () => seatButton('questions');
limitsButton.onclick = () => togglePopover('limits');
settingsButton.onclick = () => togglePopover('settings');
// A newer build on the host adds one control above Limits that reloads into it.
// Nothing reloads by itself: a reload resets open cards and the pane layout.
const updateButton = button('Load the latest version', icons.update, 'rail-button update-button');
updateButton.onclick = () => cc.reloadApp();
const updates = createUpdateCheck({ ownId: config.buildId, getBuild: () => cc.getBuild(),
  onChange: available => { if (available) rail.insertBefore(updateButton, limitsButton); else updateButton.remove(); } });
const checkForUpdate = () => { void updates.check(); };
setInterval(checkForUpdate, 10 * 60 * 1000);
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && state.popover === 'threads' && !threadSwitch) {
    event.preventDefault(); closePopover(); threadsButton.focus(); return;
  }
  if (event.key === 'Escape' && state.popover && (chatList || threadSwitch)) {
    if (chatList?.escape()) return;
    const anchor = threadSwitch?.title || cards[switchSeat]?.title;
    closePopover(); anchor?.focus(); return;
  }
  if (event.key === 'Escape' && state.layout.overlay) { event.preventDefault(); dismissOverlay(); return; }
  if (state.popover && event.key === 'Escape') { closePopover(); return; }
  if (!designCard.hidden && (designCard.contains(event.target) || event.target === document.body) && designViewer.handleKey(event)) {
    event.preventDefault();
    return;
  }
  if (event.key === 'Escape' && state.layout.solo && innerWidth >= layout.PHONE_WIDTH) {
    state.layout = layout.toggleFullScreen(state.layout, state.layout.solo, innerWidth);
    syncLayout();
  }
});
// A tap elsewhere can open the thread list. That same click is not one outside it.
let listBeforeClick = null;
document.addEventListener('click', () => { listBeforeClick = threadsControl; }, true);
document.addEventListener('click', event => {
  const path = event.composedPath?.() || [];
  if (state.popover === 'switch') {
    if (!path.includes(cards[switchSeat].title) && !path.includes(popover)) closePopover();
    return;
  }
  if (state.popover === 'threads' && !threadSwitch) {
    if (threadsControl === listBeforeClick && !path.includes(popover) && !path.includes(threadsButton)
      && !popover.contains(event.target) && !threadsButton.contains(event.target)) {
      closePopover(); threadsButton.focus();
    }
    return;
  }
  if (state.popover && !path.includes(popover) && !path.includes(rail)
    && !popover.contains(event.target) && !rail.contains(event.target)) closePopover();
});
document.addEventListener('pointerdown', event => {
  if (state.layout.overlay && !event.composedPath().includes(assistant) && !event.composedPath().includes(brand)) dismissOverlay();
});
document.addEventListener('click', event => {
  if (event.detail === 0 && state.layout.overlay && !event.composedPath().includes(assistant) && !event.composedPath().includes(brand)) dismissOverlay();
});
window.addEventListener('resize', () => { stageLayout.cancel(); syncLayout(); });
assistant.addEventListener('focusin', () => usePane('assistant'));
assistant.addEventListener('pointerdown', () => usePane('assistant'));
for (const dashboard of [designCard, hostedCard, reportCard]) {
  dashboard.addEventListener('pointerdown', () => { state.layout = layout.markUsed(state.layout, 'dash'); });
  dashboard.addEventListener('focusin', () => { state.layout = layout.markUsed(state.layout, 'dash'); });
}
const theme = readSetting('pentacle.next.theme'); if (['dark','light','cosmic'].includes(theme)) document.documentElement.dataset.theme = theme;
function laterMessageState(id) {
  const { optimisticSends, events } = store.getState();
  const row = optimisticSends?.[id];
  if (['acked', 'echoed', 'reconciled'].includes(row?.status)) return { status: 'sent' };
  // The committed assistant USER can replace the send row while retaining its local display identity.
  if (!row && events.some(event => event.kind === 'USER' && event.optimistic_id === id
    && (event.client_origin !== true || (event.raw?.assistant_composite === true
      && event.receiptDirectMatch === true && Number.isFinite(event.correlatedDaemonSeq))))) {
    return { status: 'sent' };
  }
  return { status: row?.status, error: row?.failure_reason };
}

// The Design beside a review card: the card opens it, steps it and closes it through these.
const questionDesign = {
  open: (target, context) => {
    const back = innerWidth < layout.PHONE_WIDTH && lanesVisible() && seatFace === 'questions';
    openDesign(target, context);
    designReturn = designReturn || back;
  },
  showing() {
    const slot = state.layout.dash;
    if (designCard.hidden || typeof slot !== 'string' || !slot.startsWith('design:') || !designShown) return null;
    // With the review that owns it, from the viewer: a card's open owns Design before its board has loaded.
    const owner = designViewer.owner();
    return owner ? { ...designShown, owner } : designShown;
  },
  close: () => closeDashboard(),
};
// The report beside a report review card: the card opens it and closes it through these.
const questionReport = {
  open(key, title) {
    const back = innerWidth < layout.PHONE_WIDTH && lanesVisible() && seatFace === 'questions';
    closePopover();
    reportTitle.textContent = title;
    reportShown = 'report:' + key;
    state.layout = layout.show(state.layout, 'dash', reportShown, innerWidth);
    syncLayout();
    designReturn = designReturn || back;
    return reportBody;
  },
  retitle: (key, title) => { if (reportShown === 'report:' + key) reportTitle.textContent = title; },
  showing: () => (!reportCard.hidden && isReportSlot(state.layout.dash) ? state.layout.dash.slice('report:'.length) : null),
  close: () => closeDashboard(),
};
questionsControl = createQuestions({ document, cc, buildId: config.buildId, laneReads, renderLaneIcon, storage, design: questionDesign, report: questionReport, recorderOptions: microphone.recorderOptions,
  notificationStore: questionNotifications,
  threadHome: () => assistantSession()?.capabilities?.thread_home_v2 === true, openThreads,
  protectedHome: () => assistantSession()?.capabilities?.protected_home_v1 === true,
  openHomeDiscussion: message => {
    const session = assistantSession();
    if (!session) return;
    if (assistant.hidden) showAssistant();
    mountAssistantComposer(session.stream_id);
    // Words under a label are a reply to its thread. A question's text is not one.
    if (addressedThread?.messageId) {
      if (!assistantComposerControl.isClear()) { showAddressNotice('Finish or cancel the thread reply first.'); return false; }
      clearAddress();
    }
    const prior = drafts.get(session.stream_id)?.text;
    assistantComposerControl?.setText([prior, message].filter(Boolean).join('\n\n'));
    assistantComposerControl?.focus();
  },
  sendLaterMessage: message => { const assistant = assistantSession(); return assistant ? store.sendTurn(assistant.stream_id, message) : ''; },
  retryLaterMessage: id => store.retryOptimisticSend(id), laterMessageState,
 getInventory: () => laneInventory, getNotifications: () => questionNotifications.values(), getSessions: sessions, retryQuestionIdentity: () => questionNotifications.refreshIdentities(), questionReadFailed: () => questionNotifications.readFailed(),
  onOpenSpec: (specId, placement) => { closePopover(); if (placement?.laneId) { openLaneTarget(placement.laneId, placement.goalId); lanesControl?.openSpec(placement.laneId, placement.goalId, specId); } },
  onOpenChat: streamId => { closePopover(); openChat(streamId); } });
let laneRenderPending = false;
questionsControl.subscribe(snapshot => { shellBridge?.publish({ questions: snapshot.openCount }); questionsButton.dataset.count = String(snapshot.openCount); questionsButton.setAttribute('aria-label', snapshot.openCount ? `Questions (${snapshot.openCount})` : 'Questions'); if (lanesControl && !laneRenderPending) { laneRenderPending = true; queueMicrotask(() => { laneRenderPending = false; lanesControl?.render(); render(); }); } });
lanesControl = mountLanesCard(lanesFace, { getState: () => ({ inventory: laneInventory, current: laneInventoryCurrent }), reads: laneReads, questions: questionsControl,
  updates: { getFeed: laneFeed.getFeed, subscribe: laneFeed.subscribe }, visible: () => !lanesCard.hidden && seatFace === 'lanes',
  navigation: { onClose: () => { state.layout = layout.shut(state.layout, 'lanes', innerWidth); syncLayout(); } } });
questionsControl.mountCard(questionsFace, { onClose: () => setLanesVisible(false) });
store.subscribe(() => { questionsControl.update({ sessions: sessions() }); render(); checkSentReplies(); });
laneListeners.add(() => {
  questionsControl.update({ inventory: laneInventory }); lanesControl?.render();
  if (laneInventoryCurrent) assistantLabels.inventoryChanged();
  render();
});
mountThreadPopover.subscribeBrowse?.(assistantLabels.browseChanged);
laneReads.subscribe(() => render());
let recoveryEpoch = null; let recoveryPending = false; let readySignals = 0;
cc.onChatStreamFrame(frame => {
  if (frame?.threadOriginsDenied) historyReads.loseOrigins();
  else if (frame?.type === '__reconnect' || frame?.connected === false) assistantLabels.suspend();
  beforeStoreFrame(frame);
  if (frame?.type !== 'chat.event' || !historyReads.applyLive(frame)) store.applyFrame(frame);
  applyLaneFrame(frame);
  const reconnected = frame?.type === '__reconnect';
  if (reconnected || (frame?.connected === false && !laneConnection.connected)) earlierAssistantReader?.close();
  if (frame?.type === 'pong') void earlierAssistantReader?.checkScope();
  historyReads.setConnected(laneConnection.connected);
  if (reconnected) historyReads.reconnected();
  if (frame?.type === 'assistant.thread_origins.changed') {
    historyReads.invalidateOrigins(frame.stream_id, frame.refresh_only === true, frame);
    threadsControl?.refreshReview?.();
    activeThread?.refreshReview?.();
  }
  if (frame?.type === 'session.inventory') void assistantLabels.sessionsChanged();
  if ((frame?.type === 'pong' || reconnected) && assistantLabels.labels().size) void assistantLabels.checkScope();

  questionNotifications.frame(frame);
  questionsControl?.assetFrame(frame);
  applyDashboardVisibility(frame);
  hostedDashboards.frame(frame);
  if (frame?.type === 'hosts.stats' && frame.hosts) { state.hosts = frame.hosts; render(); }
  if (state.popover === 'limits') renderPopover();
  if (frame?.connected === true || reconnected) {
    readySignals++;
    if (recoveryEpoch !== null) void loadSnapshot().catch(() => {});
  }
});
async function loadSnapshot() {
  if (recoveryPending) return; recoveryPending = true;
  const signal = readySignals;
  try {
    const connection = cc.webConnectionState?.();
    const snapshotVersion = questionNotifications.readVersion();
    const snapshot = await cc.getChatStreamState();
    const current = cc.webConnectionState?.(); if (connection && (!current?.open || current.epoch !== connection.epoch)) return;
    state.connected = !!snapshot?.connected; state.hosts = snapshot?.hosts_stats || {}; const snapshotFrame = { type: 'snapshot', ...(snapshot || {}) }; applyDashboardVisibility(snapshotFrame); beforeStoreFrame(snapshotFrame); store.applyFrame(snapshotFrame); applyLaneFrame({ type: 'snapshot', ...(snapshot || {}) }); historyReads.setConnected(laneConnection.connected); questionNotifications.frame(snapshot, snapshotVersion);
    void questionNotifications.refreshIdentities();
    if (typeof cc.notificationList === 'function') {
      const startedAt = questionNotifications.readVersion();
      void cc.notificationList({ states: ['open'] }).then(reply => {
        const latest = cc.webConnectionState?.();
        if (current && latest?.epoch !== current.epoch) return;
        if (Array.isArray(reply?.notifications)) questionNotifications.ingest(reply.notifications, startedAt);
      }).catch(() => {});
    }
    if (snapshot?.connected && recoveryEpoch !== null && current?.epoch === recoveryEpoch) {
      const unresolved = Object.values(store.getState().optimisticSends || {}).filter(send => ['queued','dispatched','indeterminate'].includes(send.status));
      for (const id of new Set(unresolved.map(send => send.stream_id))) {
        if (!(await historyReads.recoverSend(id))?.ok) return;
      }
      if (cc.webConnectionState?.()?.epoch === recoveryEpoch) {
        store.webHostReady?.(recoveryEpoch); recoveryEpoch = null;
        const restore = reconnectThread; reconnectThread = null;
        if (restore && !activeThread && !state.popover && state.layout === restore.layout) {
          const scope = await cc.threadScopeGet?.();
          if (scope?.namespace === restore.namespace && scope.connectionGeneration === String(current.epoch) && !activeThread && !state.popover && state.layout === restore.layout) {
            ordinaryThreadLink = restore.id;
            try { openThreads(); } finally { ordinaryThreadLink = null; }
          }
        }
      }
    }
    render();
  } finally { recoveryPending = false; if (recoveryEpoch !== null && readySignals !== signal && cc.webConnectionState?.()?.open) void loadSnapshot().catch(() => {}); }
}
cc.onDisconnect?.(({ epoch, localNamespace, revoked }) => {
  // A browser can miss the daemon reconnect. Revisions belong to the old connection.
  applyDashboardVisibility({ connected: false });
  chatWindow.clearMarkers();
  if (revoked) historyReads.loseOrigins();
  else assistantLabels.suspend();
  if (localNamespace) disconnectLocalThreads(localNamespace, revoked);
  // A label over the assistant composer waits for the reconnect: only another account ends it.
  if (addressedThread && !addressedThread.messageId) refuseAddress(addressedThread);
  earlierAssistantReader?.close();
  if (state.popover === 'threads') closePopover();
  const id = threadContext?.id, namespace = activeThread?.getNamespace?.();
  closeThread();
  if (localNamespace) mountThreadPopover.disconnect(window, localNamespace, revoked);
  reconnectThread = !revoked && id && namespace ? { id, namespace, layout: state.layout } : null;
  recoveryEpoch = null;
  // The session list stops being current before the cards hear of the drop.
  inventoryIds = null;
  setListCurrent(false);
  for (const card of Object.values(cards)) card.setConnected(false);
  invalidateLaneInventory();
  laneFeed.disconnect();
  // The host socket dropped with no connected:false frame: slices are read again once the reconnect snapshot arrives.
  laneReads.disconnected();
  laneConnection.connected = false;
  laneConnection.stateVersion = null;
  historyReads.setConnected(false);
  lanesControl?.render();
  store.webHostDisconnected?.(epoch);
});
cc.onReconnect?.(({ epoch }) => { void askAccount(); hostedDashboards.resume(); questionsControl?.assetFrame({ type: '__reconnect' }); hostedDashboards.frame({ type: '__reconnect' }); recoveryEpoch = epoch; inventoryIds = null; for (const card of Object.values(cards)) card.setConnected(true); void loadSnapshot().catch(() => {}); checkForUpdate(); });
const designRoute = initialDesignRoute(window, 'workspace');
if (designRoute) openDesign(designRoute.target);
else syncLayout();
document.addEventListener('visibilitychange', paintChatStatus);
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') checkForUpdate(); });
document.addEventListener('selectionchange', () => { if (transcripts.some(transcript => paneFor(transcript).deferred && !selecting(transcript))) render(); });
shellBridge?.bind();
// Before the first answer the connection is not open yet, and a pong does not come on every connection.
void loadSnapshot().catch(() => render()).then(askAccount);
setInterval(askAccount, 30 * 1000);
