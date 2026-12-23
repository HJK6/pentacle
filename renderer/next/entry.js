'use strict';

// The next view uses the same browser bridge and shared chat store as the
// existing web entry. The store remains the authority for chat state.
require('../web_cc').installWebCc();
const { filterSidebarSessions } = require('../sidebar_filter');
const { uniqueAssistantComposite } = require('../workspace_layout');
const { createSpawnCatalogLoader } = require('../spawn_catalog_loader');
const { Terminal } = require('@xterm/xterm');
const { FitAddon } = require('@xterm/addon-fit');
const { Unicode11Addon } = require('@xterm/addon-unicode11');
const { WebglAddon } = require('@xterm/addon-webgl');
const layout = require('./layout');
const pictures = require('./picture');
const { createDesignViewer } = require('./design_viewer');
const { dashboardChoices } = require('./dashboard_choices');
const { createHostedDashboards } = require('./hosted_dashboards');
const hostedPanel = require('../dashboards/modeler-3d');
const { initialDesignRoute, replaceDesignAddress } = require('./design_location');
const { hydrateDesignPreviews, markDesignLinks } = require('./design_links');
const { createImageAttachments } = require('./image_attachments');
const { parseDesignRoute } = require('../../lib/design_routes.cjs');
const { mountComposer } = require('./composer');
const { setChatFullScreen } = require('./chat_frame');
const { mountChatCard, NEW_CHAT } = require('./chat_card');
const { mountStageLayout } = require('./stage_layout');
const { mountLimitsView } = require('./limits_view');
const { createUpdateCheck } = require('./update_notice');
const hostPresentation = require('../host_presentation');
const { createLaneReads } = require('./lane_reads');
const { linkAssistantNames } = require('./lane_links');
const { createQuestions } = require('./questions');
const { createQuestionNotifications } = require('./question_notifications');
const { mountLanesCard, renderLaneIcon } = require('./lanes');
const { applyVersionedConnectionState } = require('../chat_stream_connection_state');
const { mountChatList, PENCIL, TRASH } = require('./chat_list');
const { isProtectedAssistant } = require('../chat_presentation');
const { configuredAssistantRole } = require('../assistant_role');
const { isWorking, hasConfirmedWork, workingClock, createSeenMarks, mountWorkingRow, decorateSendLines, decorateAgentRows } = require('./chat_status');
const { createReadingWidth } = require('./reading_width');
const { createMicrophonePreference } = require('./microphone');
const { mountSettingsFields } = require('./settings_fields');
const { trackScroll } = require('./scroll_activity');
const { createShellBridge } = require('./shell_bridge');
const { promiseMarkers, withPromiseReceipts } = require('./promise_markers');
const { createThreadPopover } = require('./thread_popover');
const { decodeThreadTimelineKey, readAssistantHistoryPage } = require('./threads_read_model');
const { nativeSourceId, renderedSourceRow, paintSourceMarkers } = require('./thread_sources');
const { renderThreadHistory } = require('./thread_history');
const { FIRST_ROWS, PAGE_ROWS, PENTACLE_PER_STREAM_MAX_EVENTS, newTailRows, createChatHistory } = require('./chat_history');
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
const drafts = new Map();
const panes = new WeakMap();
let laneInventory = core.emptyWorkLanesInventory();
let laneInventoryCurrent = false;
let pendingLaneLink = new URLSearchParams(location.search).get('lane');
let ordinaryThreadLink = null;
let pendingThreadLink = new URLSearchParams(location.search).get('thread');
const laneReads = createLaneReads({ show: (laneId, options) => cc.workLanesShow(laneId, options) });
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
  if (frame.connected === false) {
    if (!applyVersionedConnectionState(laneConnection, frame, () => {})) return;
    renderVersionNotice();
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
  lanes: '<svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 12m-2.2 0a2.2 2.2 0 1 0 4.4 0a2.2 2.2 0 1 0-4.4 0M5 6m-1.8 0a1.8 1.8 0 1 0 3.6 0a1.8 1.8 0 1 0-3.6 0M19 6m-1.8 0a1.8 1.8 0 1 0 3.6 0a1.8 1.8 0 1 0-3.6 0M12 20m-1.8 0a1.8 1.8 0 1 0 3.6 0a1.8 1.8 0 1 0-3.6 0M6.4 7.2l3.9 3.3M17.6 7.2l-3.9 3.3M12 14.2v4"/></svg>',
  questions: '<svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM9.5 9.6a2.5 2.5 0 1 1 3.7 2.2c-.8.5-1.2 1-1.2 1.8M12 16.8h.01"/></svg>',
  dashboards: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="4" y="4" width="7" height="7" rx="1.6"/><rect x="13" y="4" width="7" height="7" rx="1.6"/><rect x="4" y="13" width="7" height="7" rx="1.6"/><rect x="13" y="13" width="7" height="7" rx="1.6"/></svg>',
  threads: '<svg aria-hidden="true" width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="10.5" cy="10.5" r="8.1"/><path d="M3.5 6.5Q12 7 14.6 17.4M6.5 3.6Q15.4 5.5 17.7 14M9.6 8.9Q5 10.2 3.7 14.6M12.1 12Q8.7 12.8 7.1 17.5M10.5 18.6c2.6 0 3.7 3 6.6 3 2.7 0 3.6-3.1 5-3.1"/></svg>',
  chats: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M4 5h12a3 3 0 0 1 3 3v6a3 3 0 0 1-3 3H9l-4 3v-3a3 3 0 0 1-2-3V8a3 3 0 0 1 1-3Z"/><path d="M19 9h1a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2v2l-3-2"/></svg>',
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
  const copy = { app_too_old: 'This Pentacle desktop is too old for your daemon. Update Pentacle desktop.',
    daemon_too_old: 'Your Pentacle daemon is too old for this desktop. Update the daemon.' }[laneConnection.error] || '';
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
const historyReads = createChatHistory({ cc, store, onChange: () => render(), setTimer: (fn, ms) => window.setTimeout(fn, ms) });
const cards = Object.fromEntries(['chat', 'chat2'].map((key, slot) => [key, mountChatCard(stage, {
  key, slot, icons, node, button, sessions, store, cc, config, drafts, history: chatHistory,
  paintTranscript, attachTranscript, transcriptPlace, catalogLoader, hostPresentation,
  terminalDeps: { Terminal, FitAddon, Unicode11Addon, WebglAddon },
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
const hostedBody = node('div', 'hosted-body', hostedCard);
let hostedMounted = null;
const hostedDashboards = createHostedDashboards({
  specId: config.dashboards?.catalogSpecId || null,
  onChange: () => {
    if (state.popover === 'dashboards') renderPopover();
    // A board no longer in the catalog closes; an outage keeps the cached entries.
    const open = catalogSlotId(state.layout.dash);
    if (open && catalogSlot(hostedDashboards.find(open)) !== state.layout.dash) closeDashboard();
  },
});
const catalogSlot = entry => entry ? (entry.kind === 'web-adapter' ? 'adapter:' : 'hosted:') + entry.id : null;
const catalogSlotId = slot => /^(?:hosted|adapter):/.test(slot || '') ? slot.slice(slot.indexOf(':') + 1) : null;
function mountCatalogEntry(entry) {
  if (entry.kind === 'web-adapter') {
    const mounted = hostedDashboards.mountAdapter(entry.id, hostedBody,
      { mode: 'interactive', width: hostedBody.clientWidth, onClose: closeDashboard, onFullScreen: toggleDashboardFullScreen });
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
const brand = button('Assistant', '<span class="logo"></span>', 'rail-button brand on'); const group = node('div', 'rail-group', rail); const lanesButton = button('Lanes', icons.lanes, 'rail-button'); const dashboardsButton = button('Dashboards', icons.dashboards, 'rail-button'); const chatsButton = button('Chats', icons.chats, 'rail-button'); const threadsButton = button('Threads', icons.threads, 'rail-button'); const questionsButton = button('Questions', icons.questions, 'rail-button'); group.append(lanesButton, dashboardsButton, chatsButton, threadsButton, questionsButton); rail.prepend(brand); node('div', 'rail-spacer', rail); const limitsButton = button('Limits and machines', icons.limits, 'rail-button'); const settingsButton = button('Settings', icons.settings, 'rail-button'); rail.append(limitsButton, settingsButton);
const popover = node('div', 'popover', root.querySelector('.next-app')); popover.hidden = true; popover.id = 'next-workspace-popover';
chatsButton.classList.add('chats-button');
chatsButton.setAttribute('aria-expanded', 'false');
chatsButton.setAttribute('aria-controls', popover.id);
let assistantComposerControl = null; let assistantComposerStream = null; let limitsControl = null;
let threadsProtection = false;
// One selection owns the scoped history. Its verified live stream and picker
// use the ordinary Chat card in that same seat, including its store and drafts.
const THREAD_PANE = Symbol('thread');
const threadCard = node('section', 'card chat-card thread-card', stage);
threadCard.hidden = true;
let threadsControl = null, activeThread = null, threadContext = null, reconnectThread = null;
const nativeSourceItems = new WeakMap();
function nativeRow(host, stream, source) {
  return renderedSourceRow(host, stream, nativeSourceId(nativeSourceItems.get(host) || [], stream, source));
}
async function jumpNativeSource(id, source, control, valid) {
  const seat = threadSeat(), stream = threadStream(), context = threadContext;
  if (!seat || context?.id !== id || !stream || cards[seat].id !== stream) return false;
  const host = cards[seat].transcript;
  if (!nativeRow(host, stream, source)) return false;
  const pane = paneFor(host);
  pane.fillDone = true; pane.pinned = false; pane.touched = Date.now();
  return control.jump(() => nativeRow(host, stream, source), () => valid() && threadContext === context && threadStream() === stream && cards[seat].id === stream);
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
  const designLink = event.target.closest('[data-next-design-link]');
  if (designLink && threadSeat()) { followDesignLink(threadSeat(), designLink.dataset.nextDesignLink); return; }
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
  threadContext.chat = chat;
  threadContext.receipts = chat ? receipts : null;
  const seat = threadSeat();
  if (seat && cards[seat].id !== threadStream()) syncLayout();
  else if (seat && chat && (prior || receipts)) paintRows(cards[seat].transcript, chat.stream_id);
}
function updateThreadSummary(control, id, model, actions) {
  if (control !== activeThread || id !== threadContext?.id) return;
  threadContext.summaryModel = model;
  threadContext.summaryActions = actions;
  const seat = threadSeat(), stream = threadStream();
  if (seat && stream && cards[seat].id === stream) {
    const card = cards[seat]; card.updateThreadSummary(model, actions);
    paintSourceMarkers(card.transcript, model.summary, source => nativeRow(card.transcript, stream, source));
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
function navigateThread(control, id, picker, browseChoice = false) {
  if (control !== threadsControl && control !== activeThread) return;
  threadContext = { id, picker, chat: null };
  if ((id || picker) && control === threadsControl) {
    activeThread?.destroy();
    activeThread = control;
    threadsControl = null;
    control.moveTo(threadCard);
    closePopover();
    state.layout = layout.show(pictures.leavePicture(state.layout, innerWidth), 'chat', THREAD_PANE, innerWidth);
    const seat = threadSeat();
    if (browseChoice && seat && state.layout.solo !== seat) state.layout = layout.toggleFullScreen(state.layout, seat, innerWidth);
    syncLayout();
  } else if (id && control === activeThread) {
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
function openThreads() {
  reconnectThread = null;
  showPopover('threads');
  threadsButton.setAttribute('aria-expanded', 'true');
}
function mountAssistantComposer(id) {
  if (!id || id === assistantComposerStream) return;
  assistantComposerControl?.dispose();
  assistantComposerStream = id;
  assistantComposerControl = mountComposer({ host: assistantComposer, transcript: assistantVoice, streamId: id,
    drafts, cc, chatStore: store, env: window, recorderOptions: microphone.recorderOptions });
}
function closePopover() {
  if (state.popover === 'threads') {
    threadSwitch?.title.setAttribute('aria-expanded', 'false');
    threadSwitch = null;
    threadsControl?.destroy();
    threadsControl = null;
    popover.classList.remove('threads-popover');
  }
  if (shellBridge && state.popover === 'chats') {
    queueMicrotask(paintChatStatus);
  }
  settingsFields?.destroy(); settingsFields = null;
  chatList?.destroy(); chatList = null;
  if (switchSeat) cards[switchSeat].title.setAttribute('aria-expanded', 'false');
  switchSeat = null;
  chatsButton.setAttribute('aria-expanded', 'false');
  limitsControl?.destroy(); limitsControl = null; state.popover = null; popover.hidden = true; dashboardsButton.classList.remove('open'); dashboardsButton.setAttribute('aria-expanded', 'false'); chatsButton.classList.remove('open'); threadsButton.classList.remove('open'); threadsButton.setAttribute('aria-expanded', 'false'); limitsButton.classList.remove('open'); settingsButton.classList.remove('open'); }
function showPopover(name) { if (state.popover === name) return; closePopover(); state.popover = name; popover.hidden = false; popover.classList.remove('chat-switch'); ({ dashboards: dashboardsButton, chats: chatsButton, threads: threadsButton, limits: limitsButton, settings: settingsButton })[name].classList.add('open'); popover.classList.toggle('bottom', name === 'limits' || name === 'settings'); popover.classList.toggle('limits-popover', name === 'limits'); popover.classList.toggle('threads-popover', name === 'threads'); renderPopover(); anchorPopover(); }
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
  if (!frame || frame.connected === false || !Array.isArray(frame.sessions) ||
      !['snapshot', 'session.inventory'].includes(frame.type)) return;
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
function paintChatStatus() {
  const a = assistantSession();
  const active = new Set(Object.values(cards).filter(card => !card.element.hidden && card.id !== NEW_CHAT).map(card => card.id));
  if (a && !assistant.hidden) active.add(a.stream_id);
  const pageVisible = shellTransport ? shellBridge?.canMarkSeen(document.hidden, state.popover) === true : !document.hidden;
  seen.update(sessions().filter(s => !hiddenClosed.has(s.stream_id)), active, pageVisible, inventorySeen);
  const unread = visibleChats().filter(s => seen.unread(s)).length;
  if (unread) chatsButton.dataset.count = String(unread); else delete chatsButton.dataset.count;
  chatsButton.setAttribute('aria-label', unread ? 'Chats, ' + unread + ' unread' : 'Chats');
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
  const selected = switchSeat ? [cards[switchSeat].id] : Object.values(cards).filter(c => !c.element.hidden).map(c => c.id);
  chatList.update(visibleChats().sort((a,b) => String(b.last_activity || b.last_event_at || '').localeCompare(String(a.last_activity || a.last_event_at || '')))
    .map(s => ({ id: s.stream_id, name: chatName(s), working: !!working(s), unread: seen.unread(s),
      selected: selected.includes(s.stream_id), protectedRow: isProtected(s),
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
  if (!seat) { openChat(id || NEW_CHAT); return; }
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
function paneFor(element) {
  let pane = panes.get(element);
  if (!pane) panes.set(element, pane = { rows: FIRST_ROWS, tail: null, anchor: null, loading: false, pinned: true, deferred: false, touched: 0, opened: true, waiting: false, lastTop: 0 });
  return pane;
}
function selecting(element) {
  const selection = document.getSelection?.();
  return !!selection && !selection.isCollapsed && (element.contains(selection.anchorNode) || element.contains(selection.focusNode));
}
const atLatest = scroller => scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 80;
// A move made here is not the reader's, so it is not later read as them scrolling up.
function moveTo(scroller, pane, top) { scroller.scrollTop = top; pane.lastTop = scroller.scrollTop; }
// The line above the messages: why there are none yet, or the way to earlier ones.
function historyNote(id, detail, status) {
  if (status.message) return `<div class="next-history-note" role="status">${status.message}${status.retry
    ? '<button type="button" class="next-history-retry">Retry</button>' : ''}</div>`;
  if (!(detail?.remainingCount > 0) && !historyReads.hasOlder(id)) return '';
  return historyReads.loadingOlder(id) ? '<div class="next-history-note" role="status">Loading earlier messages…</div>'
    : '<button type="button" class="next-history-earlier">Show earlier messages</button>';
}
// Measure real rows, not the thread's synthetic minimum height or its status line.
function transcriptRows(element) {
  return [...element.querySelectorAll('[data-transcript-key]')].filter(row => {
    const rect = row.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && !row.parentElement.closest('[data-transcript-key]');
  });
}
function normalBoundary(element) {
  const rows = transcriptRows(element), scroller = element.parentElement;
  if (!rows.length || !scroller.clientHeight) return null;
  const bottom = rows.at(-1).getBoundingClientRect().bottom;
  const padding = scroller.scrollHeight - (bottom - scroller.getBoundingClientRect().top + scroller.scrollTop);
  const leading = rows[0].getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop;
  const limit = bottom + Math.max(0, padding) + Math.max(0, leading) - 8 * scroller.clientHeight;
  return rows.find(row => row.getBoundingClientRect().top >= limit) || rows.at(-1);
}
function rowCountFor(element, id, key, max) {
  let rowId;
  try { rowId = JSON.parse(key)[1]; } catch { return max; }
  const contains = count => store.selectSessionDetail(id, { visibleCount: count, includeDraft: false })
    ?.transcriptItems?.some(item => item.id === rowId);
  if (!contains(max)) return max; // Indivisible groups and synthetic rows stay whole.
  let low = 1, high = max;
  while (low < high) {
    const mid = Math.floor((low + high) / 2);
    if (contains(mid)) high = mid; else low = mid + 1;
  }
  return low;
}
// `place` is a saved scroll offset to return to: always for a chat just opened
// here, and for one coming back into view only if its reader had moved up.
// It is taken (true) once the stage has its final widths, since text reflows
// with them, and once the chat's messages are there to return to.
let layingOut = false;
// Where a reader further up the chat is; null for one following the latest message.
function transcriptPlace(element) {
  if (paneFor(element).pinned) return null;
  const scroller = element.parentElement, top = scroller.scrollTop;
  const viewport = scroller.getBoundingClientRect();
  if (!scroller.clientHeight || viewport.width <= 0 || viewport.height <= 0) return { top };
  const rows = [...element.querySelectorAll('[data-transcript-key]')].map(row => ({ row, rect: row.getBoundingClientRect() }))
    .filter(({ rect }) => rect.width > 0 && rect.height > 0);
  const visible = rows.find(({ rect }) => rect.top >= viewport.top && rect.top < viewport.bottom)
    || rows.find(({ rect }) => rect.top < viewport.top && rect.bottom > viewport.top);
  return visible ? { top, key: visible.row.dataset.transcriptKey, offset: visible.rect.top - viewport.top } : { top };
}
function restoreTranscriptPlace(element, place) {
  const scroller = element.parentElement, viewport = scroller.getBoundingClientRect();
  if (place.key && scroller.clientHeight && viewport.width > 0 && viewport.height > 0) {
    const row = [...element.querySelectorAll('[data-transcript-key]')].find(item => item.dataset.transcriptKey === place.key);
    const rect = row?.getBoundingClientRect();
    if (rect && rect.width > 0 && rect.height > 0) return scroller.scrollTop + rect.top - viewport.top - place.offset;
  }
  return place.top;
}
function updateBottom(element) {
  const pane = paneFor(element), scroller = element.parentElement, control = pane.bottom;
  if (!control) return;
  control.hidden = !scroller.clientHeight || scroller.scrollHeight <= scroller.clientHeight || atLatest(scroller);
  control.style.top = `${scroller.offsetTop + scroller.clientHeight - 40}px`;
}
function scheduleFill(element, id) {
  const pane = paneFor(element), scroller = element.parentElement;
  if (pane.fillDone || pane.fillPending || !id || !historyReads.canFill(id)) return;
  if (pane.fillAwait) {
    const retained = historyReads.retained(id);
    if (!(retained.oldest < pane.fillAwait.oldest)) {
      if (retained.count >= PENTACLE_PER_STREAM_MAX_EVENTS) pane.fillDone = true;
      return;
    }
    pane.fillAwait = null;
  }
  const generation = pane.generation;
  pane.fillPending = true;
  window.requestAnimationFrame(async () => {
    if (pane.generation !== generation) return;
    pane.fillPending = false;
    if (element.dataset.streamId !== id || pane.fillDone || !scroller.clientHeight) return;
    const rows = transcriptRows(element);
    if (rows.length && rows.at(-1).getBoundingClientRect().bottom - rows[0].getBoundingClientRect().top >= scroller.clientHeight) {
      pane.fillDone = true; return;
    }
    const detail = store.selectSessionDetail(id, { visibleCount: pane.rows, includeDraft: false });
    if (detail?.remainingCount > 0) {
      pane.rows += Math.min(PAGE_ROWS, detail.remainingCount);
      paintTranscript(element, id); return;
    }
    if (!historyReads.hasOlder(id)) { pane.fillDone = true; return; }
    const retained = historyReads.retained(id);
    pane.fillPending = true;
    const result = await historyReads.loadOlderPage(id, () => pane.generation === generation && element.dataset.streamId === id && !pane.fillDone);
    if (pane.generation !== generation || element.dataset.streamId !== id) return;
    pane.fillPending = false;
    const repeated = pane.lastFill?.before === result?.before && pane.lastFill?.next === result?.next;
    pane.lastFill = result && { before: result.before, next: result.next };
    if (!result?.ok || !result.received || result.before === result.next || repeated) { pane.fillDone = true; return; }
    pane.fillAwait = { oldest: retained.oldest };
    const waiting = pane.fillAwait;
    window.setTimeout(() => {
      if (pane.generation === generation && pane.fillAwait === waiting) { pane.fillDone = true; pane.fillAwait = null; }
    }, 5000);
    paintTranscript(element, id);
    scheduleFill(element, id);
  });
}
function paintTranscript(element, id, place = null) {
  const pane = paneFor(element), scroller = element.parentElement;
  paintRows(element, id);
  if (!id || layingOut || pane.waiting) return false;
  const opened = pane.opened;
  pane.opened = false;
  if (place === null) return false;
  if (opened || !pane.pinned) {
    moveTo(scroller, pane, restoreTranscriptPlace(element, place));
    pane.pinned = atLatest(scroller);
  } else moveTo(scroller, pane, scroller.scrollHeight);
  return true;
}
const homeMarkers = promiseMarkers(cc, window);
const boundMarkers = promiseMarkers(cc, window);
function paintRows(element, id) {
  const activeSeat = threadSeat();
  if (activeSeat && element === cards[activeSeat].transcript && threadStream() === id && cards[activeSeat].summaryView.tab !== 'thread') return;
  const pane = paneFor(element);
  if (element.dataset.streamId !== (id || '')) {
    nativeSourceItems.delete(element);
    delete element.dataset.rendered;
    Object.assign(pane, { rows: FIRST_ROWS, tail: null, anchor: null, loading: false, older: null, pinned: true, deferred: false, touched: 0, opened: true, waiting: false, lastTop: 0, fillDone: false, fillPending: false, fillAwait: null, lastFill: null, generation: {}, expanded: false, holding: false });
  }
  element.dataset.streamId = id || '';
  if (!id) {
    if (element === assistantInner) homeMarkers.clear();
    element.textContent = 'Loading chat…';
    return;
  }
  // Repainting would drop a selection the reader is still making.
  if (element.dataset.rendered !== undefined && selecting(element)) { pane.deferred = true; return; }
  pane.deferred = false;
  const scroller = element.parentElement;
  // A pane out of view has no height to measure, so it keeps what its reader last chose.
  // A live frame can paint after native scrolling moves the viewport but before
  // its scroll event arrives. Respect that upward move before choosing to stick.
  if (element.dataset.rendered !== undefined && pane.pinned && scroller.clientHeight > 0 && scroller.getBoundingClientRect().width > 0
      && scroller.scrollTop < pane.lastTop && !atLatest(scroller)) pane.pinned = false;
  const stick = !element.dataset.rendered || pane.pinned;
  if (pane.holding && !stick) return;
  if (pane.holding) { pane.holding = false; pane.rows = FIRST_ROWS; }
  const oldHtml = element.dataset.rendered, oldRows = pane.rows, oldTail = pane.tail;
  const place = !stick && oldHtml !== undefined ? transcriptPlace(element) : null;
  const select = () => store.selectSessionDetail(id, { visibleCount: pane.rows, includeDraft: false });
  let detail = select();
  // Further up the chat, new messages extend the window instead of sliding it.
  const arrived = stick ? 0 : newTailRows(store.selectSessionDetail(id, { visibleCount: 'all', includeDraft: false })?.transcriptItems, pane.tail);
  if (arrived) { pane.rows += arrived; detail = select(); }
  pane.tail = detail?.transcriptItems?.at(-1)?.id ?? null;
  const seat = threadSeat();
  const bound = seat && element === cards[seat].transcript && threadContext?.id && threadStream() === id;
  if (bound) {
    detail = withPromiseReceipts(detail, threadContext.id, threadContext.receipts);
    nativeSourceItems.set(element, detail?.transcriptItems || []);
  } else nativeSourceItems.delete(element);
  const paintThreadMarkers = () => {
    if (bound) paintSourceMarkers(element, threadContext.summaryModel?.summary, source => nativeRow(element, id, source));
  };
  const markers = element === assistantInner ? homeMarkers : bound ? boundMarkers : null;
  if (markers) {
    const publications = (detail?.transcriptItems || []).filter(item => item.messageId?.startsWith('publication:'));
    markers.show(element, bound ? 'thread' : 'home', bound ? threadContext.id : id, publications.map(item => [item.id, item.messageId.slice(12)]));
  }
  const transcript = view.renderTranscriptTimelineHtml(detail, undefined, { showDashboardLinks: true, pictureCards: true, streamId: id, allowQueuedSendNow: true, allowFailedDiscard: true });
  const status = historyReads.status(id);
  pane.waiting = !!status.message;
  const note = historyNote(id, detail, status);
  const html = note + (transcript || (note ? '' : '<div class="empty">No messages yet.</div>'));
  const targets = element === assistantInner ? laneNameTargets() : [];
  const linkVersion = JSON.stringify(targets);
  if (element.dataset.rendered === html && element.dataset.linkVersion === linkVersion) {
    decorateSendLines(element, store); paintThreadMarkers();
    pane.anchor = null;
    updateBottom(element);
    scheduleFill(element, id);
    return;
  }
  // Open agent and tool rows stay open across a repaint.
  if (view.replaceTranscriptHtml) view.replaceTranscriptHtml(element, html);
  else element.innerHTML = html;
  decorateSendLines(element, store);
  decorateAgentRows(element);
  element.dataset.rendered = html;
  element.dataset.linkVersion = linkVersion;
  markers?.paint();
  paintThreadMarkers();
  if (element === assistantInner) {
    linkAssistantNames(element, targets);
    for (const update of element.querySelectorAll('.slot-chat-lane-update[data-lane-id]')) {
      update.tabIndex = 0;
      update.setAttribute('role', 'button');
    }
  }
  markDesignLinks(element, designCard.hidden ? null : currentDesignPath);
  pictures.markPictures(element, pictureCard.hidden ? null : currentPicture?.id);
  hydrateDesignPreviews(element, key => cc.chatFetchBlob(key));
  imageAttachments.hydrate(element);
  void view.hydrateFileAttachments(element);
  if (!pane.expanded && scroller.clientHeight && scroller.scrollHeight > 8 * scroller.clientHeight + 2) {
    const boundary = normalBoundary(element);
    const visible = place?.key && [...element.querySelectorAll('[data-transcript-key]')].find(row => row.dataset.transcriptKey === place.key);
    const first = boundary && transcriptRows(element)[0];
    const removed = first && boundary ? boundary.getBoundingClientRect().top - first.getBoundingClientRect().top : 0;
    if (place?.key && (!visible || (boundary && (visible.getBoundingClientRect().top < boundary.getBoundingClientRect().top
        || restoreTranscriptPlace(element, place) - removed < 0)))) {
      // Preserve the reader if trimming removes the row or makes its offset unreachable.
      if (view.replaceTranscriptHtml) view.replaceTranscriptHtml(element, oldHtml);
      else element.innerHTML = oldHtml;
      element.dataset.rendered = oldHtml; pane.rows = oldRows; pane.tail = oldTail; pane.holding = true;
      decorateSendLines(element, store); decorateAgentRows(element);
      if (element === assistantInner) linkAssistantNames(element, targets);
      markDesignLinks(element, designCard.hidden ? null : currentDesignPath);
      pictures.markPictures(element, pictureCard.hidden ? null : currentPicture?.id);
      hydrateDesignPreviews(element, key => cc.chatFetchBlob(key));
      imageAttachments.hydrate(element); void view.hydrateFileAttachments(element);
      moveTo(scroller, pane, restoreTranscriptPlace(element, place));
      updateBottom(element);
      return;
    }
    const count = boundary && rowCountFor(element, id, boundary.dataset.transcriptKey, pane.rows);
    if (count && count < pane.rows) {
      pane.rows = count;
      paintRows(element, id);
      if (place && !stick) moveTo(scroller, pane, restoreTranscriptPlace(element, place));
      return;
    }
  }
  if (pane.anchor) {
    // Earlier messages were added above; keep the reader's place.
    const top = pane.anchor.key ? restoreTranscriptPlace(element, pane.anchor)
      : pane.anchor.top + scroller.scrollHeight - pane.anchor.height;
    moveTo(scroller, pane, Math.max(0, top));
    pane.anchor = null;
  } else if (stick) moveTo(scroller, pane, scroller.scrollHeight);
  pane.pinned = pane.expanded ? atLatest(scroller) : stick;
  updateBottom(element);
  scheduleFill(element, id);
}
async function showEarlier(element) {
  const pane = paneFor(element), id = element.dataset.streamId, scroller = element.parentElement;
  if (!id || pane.loading) return;
  pane.fillDone = true;
  if (pane.holding) {
    const all = store.selectSessionDetail(id, { visibleCount: 'all', includeDraft: false });
    pane.rows += newTailRows(all?.transcriptItems, pane.tail);
    pane.holding = false;
  }
  const remaining = () => store.selectSessionDetail(id, { visibleCount: pane.rows, includeDraft: false })?.remainingCount || 0;
  if (!remaining()) {
    if (!historyReads.hasOlder(id)) return;
    // A chat switch resets the pane; a request from before it must not touch the pane after it.
    const request = pane.older = {};
    pane.loading = true;
    try { await historyReads.loadOlder(id, () => remaining() > 0, () => element.dataset.streamId === id); }
    catch (error) { console.warn('[next] earlier messages failed:', error?.message || error); }
    finally { if (pane.older === request) pane.loading = false; }
    if (pane.older !== request || element.dataset.streamId !== id) return;
    pane.older = null;
  }
  const more = remaining();
  if (more && !selecting(element)) {
    pane.anchor = { ...(transcriptPlace(element) || { top: scroller.scrollTop }), height: scroller.scrollHeight };
    pane.rows += Math.min(PAGE_ROWS, more);
    pane.expanded = true;
  }
  paintTranscript(element, id);
}
function attachTranscriptScroll(transcript, resetWindow, { counted = false } = {}) {
  const scroller = transcript.parentElement;
  const pane = paneFor(transcript);
  const bottom = pane.bottom = button('Scroll to bottom', '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v15m-6-6 6 6 6-6"/></svg>', 'next-scroll-bottom');
  bottom.hidden = true;
  scroller.parentElement.insertBefore(bottom, scroller.nextSibling);
  const count = counted ? node('span', 'next-scroll-bottom-count', bottom) : null;
  let unread = 0;
  if (count) { count.hidden = true; count.setAttribute('aria-hidden', 'true'); }
  function syncBottom() {
    updateBottom(transcript);
    if (!count) return;
    if (scroller.clientHeight && atLatest(scroller)) unread = 0;
    count.hidden = unread === 0;
    count.textContent = unread || '';
    bottom.setAttribute('aria-label', unread ? 'Scroll to bottom, ' + unread + ' unread' : 'Scroll to bottom');
  }
  bottom.addEventListener('click', () => {
    pane.fillDone = true; pane.expanded = false; pane.holding = false; pane.rows = FIRST_ROWS; pane.pinned = true;
    resetWindow?.();
    moveTo(scroller, pane, scroller.scrollHeight); unread = 0; syncBottom();
  });
  for (const type of ['wheel', 'touchstart']) scroller.addEventListener(type, () => { pane.fillDone = true; }, { passive: true });
  scroller.addEventListener('keydown', event => {
    if (['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' '].includes(event.key)) pane.fillDone = true;
  });
  scroller.addEventListener('scroll', () => {
    // Only the reader moving up lets go of the latest message; a pane that grows or narrows does not.
    if (!scroller.clientHeight) return;
    const top = scroller.scrollTop, up = top < pane.lastTop, down = top > pane.lastTop;
    pane.lastTop = top;
    if (up || down) pane.fillDone = true;
    if (atLatest(scroller)) {
      pane.pinned = true;
      if (pane.holding) { pane.holding = false; pane.rows = FIRST_ROWS; paintTranscript(transcript, transcript.dataset.streamId); }
    } else if (up) pane.pinned = false;
    if (down && pane.expanded) {
      const boundary = normalBoundary(transcript), viewport = scroller.getBoundingClientRect();
      if (boundary && viewport.top >= boundary.getBoundingClientRect().top) {
        const place = transcriptPlace(transcript);
        pane.expanded = false; pane.rows = rowCountFor(transcript, transcript.dataset.streamId, boundary.dataset.transcriptKey, pane.rows);
        paintTranscript(transcript, transcript.dataset.streamId, place);
      }
    }
    syncBottom();
  }, { passive: true });
  // Late pictures, a new width or a returning card change the height; a reader at the latest message stays there.
  // A row the reader just opened is theirs to read, so that growth does not move them.
  const observer = window.ResizeObserver && new ResizeObserver(() => {
    syncBottom();
    if (!pane.fillDone && !pane.fillPending) scheduleFill(transcript, transcript.dataset.streamId);
    if (!pane.pinned || pane.anchor || !scroller.clientHeight) return;
    if (Date.now() - pane.touched < 500) pane.pinned = atLatest(scroller);
    else moveTo(scroller, pane, scroller.scrollHeight);
  });
  observer?.observe(transcript);
  observer?.observe(scroller);
  transcript.addEventListener('click', event => {
    if (event.target.closest('summary')) pane.touched = Date.now();
  });
  return {
    atLatest: () => scroller.clientHeight ? atLatest(scroller) : pane.pinned,
    sync(pinned, added, reset) {
      pane.pinned = pinned;
      pane.lastTop = scroller.scrollTop;
      unread = reset ? 0 : unread + added;
      syncBottom();
    },
    dispose() { observer?.disconnect(); bottom.remove(); },
  };
}
function openPicture(transcript, thumbnail, source) {
  const picture = pictures.pictureFrom(transcript, thumbnail);
  state.layout = layout.follow(state.layout, source, picture.id, innerWidth);
  if (state.layout.dash === picture.id) {
    currentPicture = { ...picture, thread: transcript === threadCard };
    void pictureViewer.open(picture, () => imageAttachments.source(thumbnail));
  }
  syncLayout();
}
function attachTranscript(transcript, source) {
  attachTranscriptScroll(transcript, () => paintTranscript(transcript, transcript.dataset.streamId));
  transcript.addEventListener('click', event => {
  const historyButton = event.target.closest('.next-history-retry,.next-history-earlier');
  // A selection holds the transcript still; asking for history lets go of it.
  if (historyButton && selecting(transcript)) document.getSelection().removeAllRanges();
  if (historyButton?.matches('.next-history-retry')) { historyReads.retry(transcript.dataset.streamId); render(); return; }
  if (historyButton) { void showEarlier(transcript); return; }
  const designLink = event.target.closest('[data-next-design-link]');
  if (designLink) {
    followDesignLink(source, designLink.dataset.nextDesignLink);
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
  if (copy) {
    void navigator.clipboard.writeText(copy.dataset.copyText || '');
    copy.textContent = 'Copied';
    setTimeout(() => { copy.textContent = 'Copy'; }, 1200);
  }
  const retry = event.target.closest('.slot-chat-send-retry');
  if (retry) store.retryOptimisticSend(retry.dataset.optimisticId);
  const discard = event.target.closest('.slot-chat-send-discard');
  if (discard) store.discardFailedOptimisticSend(discard.dataset.optimisticId);
  const sendNow = event.target.closest('.slot-chat-send-now');
  if (sendNow && store.canSendQueuedNow(sendNow.dataset.streamId, sendNow.dataset.optimisticId)) store.sendQueuedNow(sendNow.dataset.streamId, sendNow.dataset.optimisticId);
  });
}
attachTranscript(assistantInner, 'assistant');
assistantInner.addEventListener('keydown', event => { const update = event.target.closest('.slot-chat-lane-update[data-lane-id]'); if (update && (event.key === 'Enter' || event.key === ' ')) { event.preventDefault(); openLaneTarget(update.dataset.laneId); } });
function renderPopover() {
  if (state.popover === 'threads') {
    popover.classList.toggle('next-chat-list-popover', !!threadSwitch);
    if (!threadsControl) threadsControl = mountThreadPopover(popover, {
      initialThreadId: ordinaryThreadLink, transcriptView: view, env: window, recorderOptions: microphone.recorderOptions, onClose: closeThread, onReady: anchorPopover,
      onNavigate: navigateThread, onBinding: bindThread, onSummary: updateThreadSummary, jumpNativeSource,
      onQuestion: async id => {
        const context = threadContext;
        await questionNotifications.refreshIdentities();
        if (threadContext !== context || !questionNotifications.values().some(row => row.question?.question_id === id && row.question.state === 'open')) return;
        setLanesVisible(true, 'questions'); questionsControl?.showQuestion(id);
      }, onFiling: colorThreadMark, leadChange, onRevoke: revokeThreadPicture, onSwitch: openThreadSwitch, switchFrom: threadSwitch?.id, attachTranscriptScroll, onFullScreen: () => toggleChatFullScreen(threadSeat()), icons,
      getInventory: () => ({ inventory: laneInventory, inventoryCurrent: laneInventoryCurrent }),
      subscribeInventory: listener => { laneListeners.add(listener); return () => laneListeners.delete(listener); },
    });
    return;
  }
  const isChatList = state.popover === 'chats' || state.popover === 'switch';
  popover.classList.toggle('next-chat-list-popover', isChatList);
  if (isChatList) {
    if (!chatList) {
      popover.replaceChildren();
      chatList = mountChatList(popover, { choose: chooseChat, rename: renameChat, remove: deleteChat });
    }
    if (!switchSeat) chatsButton.setAttribute('aria-expanded', 'true');
    paintChatList();
    return;
  }
  if (state.popover === 'settings' && settingsFields) return;
  if (state.popover === 'limits' && limitsControl) { limitsControl.update({ limits: store.getLimits(), hosts: state.hosts }); return; }
  popover.replaceChildren();
  if (state.popover === 'dashboards') {
    const visible = layout.fits(state.layout, innerWidth).cards.includes('dash');
    const choices = dashboardChoices(innerWidth, visible ? state.layout.dash : null, { hosted: hostedDashboards.state });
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
    activeThread?.invalidateFiling(threadContext.id);
  }
  if (!stream || stream === NEW_CHAT || cards[seat].id !== stream) boundMarkers.clear();
  if (stream && stream !== NEW_CHAT) {
    const other = seat === 'chat' ? 'chat2' : 'chat';
    if (state.layout[other] === stream) state.layout = layout.shut(state.layout, other, innerWidth);
  }
  if (!seat && currentPicture?.thread && state.layout.dash === currentPicture.id)
    state.layout = pictures.leavePicture(state.layout, innerWidth);
  document.documentElement.dataset.rail = state.layout.rail;
  const visible = layout.fits(state.layout, innerWidth);
  if ((visible.assistant || innerWidth < layout.PHONE_WIDTH) && state.layout.overlay) state.layout = layout.dismissAssistant(state.layout);
  const overlay = state.layout.overlay;
  if (!assistant.hidden && !visible.assistant && !overlay) void assistantComposerControl?.cancelRecording();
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
    card.setStream(id, id && admitted?.stream_id === id ? admitted : null, key === seat && stream ? threadContext : null);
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
  const openSlot = catalogSlot(catalogEntry) === state.layout.dash ? state.layout.dash : null;
  if ((hostedMounted?.slot ?? null) !== openSlot) {
    hostedMounted?.unmount();
    hostedMounted = null;
    if (openSlot) {
      hostedTitle.textContent = catalogEntry.name;
      hostedCard.hidden = false;
      hostedMounted = { slot: openSlot, unmount: mountCatalogEntry(catalogEntry) };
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
  const lanesWereHidden = lanesCard.hidden;
  lanesCard.hidden = !visible.cards.includes('lanes');
  lanesCard.classList.toggle('alone', !lanesCard.hidden && visible.cards.length === 1 && assistant.hidden);
  if (lanesWereHidden && !lanesCard.hidden) lanesControl?.render();
  stageLayout.paint();
  layingOut = false;
  focusOnScreen();
  for (const card of Object.values(cards)) card.settle();
  brand.classList.toggle('on', visible.assistant || overlay);
  brand.setAttribute('aria-pressed', String(visible.assistant || overlay));
  chatsButton.classList.toggle('on', Object.entries(cards).some(([key, card]) => key !== seat && !card.element.hidden));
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

function syncDesignLinkMarks() {
  const path = designCard.hidden ? null : currentDesignPath;
  markDesignLinks(assistantInner, path);
  markDesignLinks(threadCard, path);
  for (const card of Object.values(cards)) markDesignLinks(card.transcript, path);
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
  const anchor = ({ dashboards: dashboardsButton, chats: chatsButton, threads: threadsButton,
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
function openNewChat() { openChat(NEW_CHAT); }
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
  older.textContent = 'Load earlier messages';
  older.hidden = true;
  const transcript = node('div', 'thread-inner', body);
  const entries = new Map();
  const markers = promiseMarkers(cc, window);
  let cursor, loading = false, checkingScope = false, rendered;
  function matchesScope(current) {
    return current?.namespace === scope.namespace && current.connectionGeneration === scope.connectionGeneration;
  }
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
    const stamp = JSON.stringify(rows.map(row => row.identity));
    if (stamp === rendered) return;
    rendered = stamp;
    renderThreadHistory(transcript, rows.reverse(), view);
    hydrateDesignPreviews(transcript, async key => {
      if (!dialog.open || !matchesScope(await cc.threadScopeGet())) return null;
      const result = await cc.chatFetchBlob(key);
      return dialog.open && matchesScope(await cc.threadScopeGet()) ? result : null;
    });
    markers.showHistory(transcript, 'home', streamId, rows);
    if (!rows.length && cursor === null) transcript.textContent = 'Earlier history unavailable';
  }
  const reader = { streamId, refresh, checkScope, close: () => { entries.clear(); if (dialog.open) dialog.close(); } };
  earlierAssistantReader = reader;
  dialog.addEventListener('close', () => {
    markers.clear();
    dialog.remove();
    if (earlierAssistantReader !== reader) return;
    earlierAssistantReader = null;
    if (place && assistantSession()?.stream_id === streamId) assistantThread.scrollTop = restoreTranscriptPlace(assistantInner, place);
  }, { once: true });
  closeButton.onclick = reader.close;
  transcript.addEventListener('click', async event => {
    const link = event.target.closest('[data-next-design-link]');
    if (!link) return;
    try {
      if (!dialog.open || !matchesScope(await cc.threadScopeGet())) return;
      reader.close();
      followDesignLink('assistant', link.dataset.nextDesignLink);
    } catch { reader.close(); }
  });
  async function load() {
    if (!dialog.open || loading || cursor === null || anchorKey === null) return;
    loading = true;
    older.disabled = true;
    try {
      const first = cursor === undefined;
      const reply = await cc.threadHomeHistory(scope.namespace, sourceId, cursor ?? null, first ? anchorKey : undefined);
      const current = await cc.threadScopeGet();
      if (!dialog.open || earlierAssistantReader !== reader) return;
      if (!matchesScope(current)) {
        reader.close(); return;
      }
      const page = readAssistantHistoryPage(reply, sourceId, streamId, first ? anchorKey : undefined);
      if (cursor && JSON.stringify(page.nextKey) === JSON.stringify(cursor)) throw new Error('History cursor did not advance');
      const top = body.scrollTop, height = body.scrollHeight;
      for (const entry of page.entries) entries.set(JSON.stringify(entry.identity), entry);
      cursor = page.nextKey;
      older.hidden = cursor === null;
      rendered = undefined;
      refresh();
      if (first && anchorKey) body.scrollTop = body.scrollHeight;
      else if (!first) body.scrollTop = top + body.scrollHeight - height;
    } catch {
      if (!dialog.open || earlierAssistantReader !== reader) return;
      markers.clear();
      entries.clear();
      older.hidden = true;
      cursor = null;
      rendered = undefined;
      refresh();
    } finally {
      loading = false;
      older.disabled = false;
    }
  }
  older.onclick = () => void load();
  dialog.showModal();
  if (anchorKey === null) {
    cursor = null;
    refresh();
  } else void load();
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
    const pane = paneFor(assistantInner);
    const sameReader = () => assistantSession()?.stream_id === session.stream_id
      && assistantInner.dataset.streamId === session.stream_id && !assistant.hidden;
    let oldest;
    while (messageId && sameReader()) {
      const detail = store.selectSessionDetail(session.stream_id, { visibleCount: 'all', includeDraft: false });
      const index = detail?.transcriptItems.findIndex(item => item.messageId === messageId) ?? -1;
      if (index >= 0) {
        pane.rows = detail.transcriptItems.length;
        pane.expanded = true;
        paintRows(assistantInner, session.stream_id);
        const key = JSON.stringify([session.stream_id, detail.transcriptItems[index].id]);
        transcriptRows(assistantInner).find(row => row.dataset.transcriptKey === key)?.scrollIntoView({ block: 'center' });
        return;
      }
      const retained = historyReads.retained(session.stream_id).oldest;
      if (!historyReads.hasOlder(session.stream_id) || retained === oldest) break;
      oldest = retained;
      const page = await historyReads.loadOlderPage(session.stream_id, sameReader);
      if (!page?.ok || !page.received) break;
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
    case 'chats':
      showPopover(destination);
      break;
  }
}
chatsButton.onclick = () => togglePopover('chats');
threadsButton.setAttribute('aria-controls', popover.id); threadsButton.setAttribute('aria-expanded', 'false');
threadsButton.onclick = () => { togglePopover('threads'); threadsButton.setAttribute('aria-expanded', String(state.popover === 'threads')); };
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
    const anchor = threadSwitch?.title || (switchSeat ? cards[switchSeat].title : chatsButton);
    closePopover(); anchor.focus(); return;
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
document.addEventListener('click', event => {
  const path = event.composedPath?.() || [];
  if (state.popover === 'switch') {
    if (!path.includes(cards[switchSeat].title) && !path.includes(popover)) closePopover();
    return;
  }
  if (state.popover === 'threads' && !threadSwitch) {
    if (!path.includes(popover) && !path.includes(threadsButton)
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
questionsControl.subscribe(snapshot => { shellBridge?.publish({ questions: snapshot.openCount }); questionsButton.dataset.count = String(snapshot.openCount); questionsButton.setAttribute('aria-label', snapshot.openCount ? `Questions (${snapshot.openCount})` : 'Questions'); if (lanesControl && !laneRenderPending) { laneRenderPending = true; queueMicrotask(() => { laneRenderPending = false; lanesControl?.render(); }); } });
lanesControl = mountLanesCard(lanesFace, { getState: () => ({ inventory: laneInventory, current: laneInventoryCurrent }), reads: laneReads, questions: questionsControl,
  navigation: { onClose: () => { state.layout = layout.shut(state.layout, 'lanes', innerWidth); syncLayout(); } } });
questionsControl.mountCard(questionsFace, { onClose: () => setLanesVisible(false) });
store.subscribe(() => { questionsControl.update({ sessions: sessions() }); render(); });
laneListeners.add(() => { questionsControl.update({ inventory: laneInventory }); lanesControl?.render(); render(); });
laneReads.subscribe(() => render());
let recoveryEpoch = null; let recoveryPending = false; let readySignals = 0;
cc.onChatStreamFrame(frame => {
  beforeStoreFrame(frame);
  store.applyFrame(frame);
  applyLaneFrame(frame);
  const reconnected = frame?.type === '__reconnect';
  if (reconnected || (frame?.connected === false && !laneConnection.connected)) earlierAssistantReader?.close();
  if (frame?.type === 'pong') void earlierAssistantReader?.checkScope();
  historyReads.setConnected(laneConnection.connected);
  if (reconnected) historyReads.reconnected();
  questionNotifications.frame(frame);
  questionsControl?.assetFrame(frame);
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
    state.connected = !!snapshot?.connected; state.hosts = snapshot?.hosts_stats || {}; const snapshotFrame = { type: 'snapshot', ...(snapshot || {}) }; beforeStoreFrame(snapshotFrame); store.applyFrame(snapshotFrame); applyLaneFrame({ type: 'snapshot', ...(snapshot || {}) }); historyReads.setConnected(laneConnection.connected); questionNotifications.frame(snapshot, snapshotVersion);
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
      for (const id of new Set(unresolved.map(send => send.stream_id))) { const result = await cc.requestStreamEvents({ streamId:id, limit:1 }); if (!result?.ok) return; }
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
cc.onDisconnect?.(({ epoch }) => {
  homeMarkers.clear();
  boundMarkers.clear();
  earlierAssistantReader?.close();
  if (state.popover === 'threads') closePopover();
  const id = threadContext?.id, namespace = activeThread?.getNamespace?.();
  closeThread();
  reconnectThread = id && namespace ? { id, namespace, layout: state.layout } : null;
  recoveryEpoch = null;
  inventoryIds = null;
  invalidateLaneInventory();
  laneConnection.connected = false;
  laneConnection.stateVersion = null;
  historyReads.setConnected(false);
  lanesControl?.render();
  store.webHostDisconnected?.(epoch);
});
cc.onReconnect?.(({ epoch }) => { questionsControl?.assetFrame({ type: '__reconnect' }); recoveryEpoch = epoch; inventoryIds = null; void loadSnapshot().catch(() => {}); checkForUpdate(); });
const designRoute = initialDesignRoute(window, 'workspace');
if (designRoute) openDesign(designRoute.target);
else syncLayout();
document.addEventListener('visibilitychange', paintChatStatus);
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') checkForUpdate(); });
document.addEventListener('selectionchange', () => { if (transcripts.some(transcript => paneFor(transcript).deferred && !selecting(transcript))) render(); });
shellBridge?.bind();
void loadSnapshot().catch(() => render());
