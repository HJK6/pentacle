'use strict';

const { mountChatFrame, setChatFullScreen } = require('./chat_frame');
const { chatFor, threadMarkSvg } = require('./chat');
const { registeredSendGuard } = require('./thread_chat');
const { mountNewChatForm } = require('./new_chat');
const { statusRollup, nextMode } = require('./status_card');
const { createTerminalView, disposeTerminalView } = require('../terminal_view');
const { createTerminalPaste } = require('../terminal_paste');
const { holdTyping } = require('./terminal_library');
const { mountWorkingRow, modelAndEffort } = require('./chat_status');
const { mountThreadStatus } = require('./thread_summary_view');
const { setLaneHue } = require('./thread_filing');
let machineSigil;
try { ({ machineSigil } = require('./machine_sigil.ts')); } catch (_) { /* jsdom can provide the already bundled component */ }
const NEW_CHAT = '__new__';
const COPY = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M10.5 9h8a1.5 1.5 0 0 1 1.5 1.5v8a1.5 1.5 0 0 1-1.5 1.5h-8A1.5 1.5 0 0 1 9 18.5v-8A1.5 1.5 0 0 1 10.5 9zM15 6V5.5A1.5 1.5 0 0 0 13.5 4h-8A1.5 1.5 0 0 0 4 5.5v8A1.5 1.5 0 0 0 5.5 15H6"/></svg>';
const TICK = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>';

// One card owns its DOM, recorder, form generation and PTY slot. The shared
// store remains the source for transcript/status, and drafts stay per stream.
function mountChatCard(stage, { key, slot, icons, node, button, sessions, store, cc, config,
  drafts, history, paintTranscript, attachTranscript, transcriptPlace, catalogLoader,
  hostPresentation, loadTerminal, onClose, onFullScreen, onStarted, onUse, onSwitch, nameFor, recorderOptions, onMode,
  onRename, onDelete, canEdit, isPending, knownHosts = () => [] }) {
  const env = stage.ownerDocument.defaultView;
  const card = node('section', 'card chat-card', stage);
  card.dataset.pane = key;
  card.hidden = true;
  const machine = node('span', 'next-chat-machine'); machine.hidden = true;
  const statusButton = button('Status', icons.status, 'icon-button');
  const terminalButton = button('Terminal', icons.terminal, 'icon-button');
  const renameButton = button('Rename', icons.rename, 'icon-button');
  const deleteButton = button('Delete', icons.trash, 'icon-button');
  const { head, heading, titleRow, title, titleName, subtitle: model, fullButton, closeButton, body, inner, composerMount } =
    mountChatFrame(card, { icons, leading: machine, tools: [statusButton, terminalButton, renameButton, deleteButton],
      onSwitch: event => { if (thread) event.stopPropagation(); onSwitch(key); },
      onFullScreen: () => onFullScreen(key), onClose: () => onClose(key) });
  const copyButton = button('Copy agent ID', COPY, 'next-chat-copy');
  titleRow.append(copyButton);
  let copyPending = false, copyTimer = null;
  function resetCopy() { clearTimeout(copyTimer); copyPending = false; copyButton.innerHTML = COPY; copyButton.classList.remove('copied'); copyButton.setAttribute('aria-label', 'Copy agent ID'); copyButton.title = 'Copy agent ID'; }
  copyButton.onclick = async event => {
    event.stopPropagation(); if (copyPending || !selected) return;
    const generation = selection, id = selected; copyPending = true; clearTimeout(copyTimer);
    let ok = false;
    try {
      if (typeof cc.writeClipboard === 'function') { await cc.writeClipboard(id); ok = true; }
      else if (env.navigator.clipboard?.writeText) { await env.navigator.clipboard.writeText(id); ok = true; }
    } catch (_) {}
    if (generation !== selection) return;
    copyPending = false; copyButton.innerHTML = ok ? TICK : COPY; copyButton.classList.toggle('copied', ok);
    copyButton.setAttribute('aria-label', ok ? 'Copied' : 'Copy failed'); copyButton.title = copyButton.getAttribute('aria-label');
    copyTimer = setTimeout(resetCopy, 1200);
  };
  // Rename and Delete follow the chat list: Enter or blur saves, Escape cancels,
  // and Delete asks in place before closing the session.
  const controls = [statusButton, terminalButton, renameButton, deleteButton, fullButton, closeButton];
  let editing = null, asking = null, wasSolo = false, wasCovered = false;

  const voice = node('div', 'voice-host', body);
  const terminalMount = node('div', 'terminal', card);
  const statusMount = node('div', 'status', card);
  card.append(composerMount);
  const newChatMount = node('div', 'new-chat-host', card);
  const showWorking = mountWorkingRow(composerMount);
  for (const el of [terminalMount, statusMount, newChatMount]) el.hidden = true;

  let selected = null, admitted = null, mode = 'thread', composer = null;
  let summaryModel = {}, summaryActions = {};
  const summaryView = mountThreadStatus(card, { head, body,
    onOpen: (...args) => summaryActions.onOpen?.(...args), onFilter: (...args) => summaryActions.onFilter?.(...args),
    onRetry: (...args) => summaryActions.onRetry?.(...args), onMore: (...args) => summaryActions.onMore?.(...args),
    onBack: () => summaryActions.onBack?.(), onOlder: () => summaryActions.onOlder?.(), onSource: (...args) => summaryActions.onSource?.(...args),
    onQuestion: (...args) => summaryActions.onQuestion?.(...args), onDesign: (...args) => summaryActions.onDesign?.(...args) });
  summaryView.setEnabled(false);
  let thread = null, newChatControl = null, selection = 0, restoredScroll = null;
  let terminal = null, terminalGeneration = 0, terminalQueue = Promise.resolve();
  let held = null; // what is typed until the terminal is attached
  const session = () => sessions().find(s => s.stream_id === selected) ??
    (admitted?.stream_id === selected ? admitted : null);
  const getSessionName = s => nameFor(s);

  function disposeTerminal() {
    terminalGeneration++;
    held?.remove();
    held = null;
    if (!terminal) return;
    const previous = terminal;
    terminal = null;
    disposeTerminalView(previous);
    terminalQueue = terminalQueue.catch(() => {}).then(() => cc.killPty(slot)).catch(() => {});
    terminalMount.replaceChildren();
  }

  async function openTerminal(s) {
    // A layout pass, such as a window resize, leaves an opening terminal alone.
    if (terminal || held || card.hidden || !s) return;
    const generation = ++terminalGeneration;
    terminalMount.replaceChildren();
    held = holdTyping(terminalMount);
    const [library] = await Promise.all([loadTerminal(), terminalQueue]);
    if (generation !== terminalGeneration || card.hidden || mode !== 'terminal') return;
    const style = env.getComputedStyle(stage.ownerDocument.documentElement);
    const css = name => style.getPropertyValue(name).trim();
    const view = createTerminalView(terminalMount, { background: css('--term-bg'), foreground: css('--term-text'), cursor: css('--accent') }, library);
    terminal = view;
    await new Promise(resolve => env.requestAnimationFrame(resolve));
    if (generation !== terminalGeneration) return;
    view.fitAddon.fit();
    const isCurrent = () => generation === terminalGeneration && !!terminal?.paneId;
    const paste = createTerminalPaste({ term: view.term, readClipboard: () => cc.readClipboard(), pastePty: text => cc.pastePty(slot, text), isCurrent });
    view.term.element.addEventListener('paste', paste.nativePaste, { capture: true });
    view.term.attachCustomKeyEventHandler(event => paste.key(event, /mac/i.test(env.navigator.platform)));
    view.term.onData(data => { if (isCurrent() && !paste.captureData(data)) { cc.exitCopyMode(slot); cc.writePty(slot, data); } });
    const hostId = (config.hostIds || ['local']).find(id => hostPresentation.streamHost(config, id).toLowerCase() === String(s.host || '').toLowerCase()) || s.hostId || s.host;
    terminalQueue = Promise.resolve(cc.createPty(slot, s.session_name || s.name, hostId, view.term.cols, view.term.rows));
    const paneId = await terminalQueue;
    if (generation !== terminalGeneration) return;
    view.paneId = paneId;
    held.release(text => { cc.exitCopyMode(slot); cc.writePty(slot, text); }, () => view.term.focus());
    held = null;
    view.observer = new env.ResizeObserver(() => {
      if (!isCurrent()) return;
      const {cols, rows} = view.term;
      view.fitAddon.fit();
      if (cols !== view.term.cols || rows !== view.term.rows) cc.resizePty(slot, view.term.cols, view.term.rows);
    });
    view.observer.observe(terminalMount);
  }

  function renderStatus(s) {
    const c = s.status_card;
    statusMount.replaceChildren();
    if (!c) return;
    const plan = Array.isArray(c.plan) ? c.plan.filter(Boolean) : [];
    const rollup = statusRollup(c);
    const top = node('div', 'status-top', statusMount);
    const chip = node('span', 'status-chip', top);
    chip.textContent = rollup.label;
    chip.hidden = !plan.length;
    if (c.updated_at && Number.isFinite(Date.parse(c.updated_at))) {
      const seconds = Math.max(0, Math.floor((Date.now() - Date.parse(c.updated_at)) / 1000));
      node('span', 'status-age', top).textContent = `updated ${seconds < 60 ? 'just now' : seconds < 3600 ? `${Math.floor(seconds / 60)}m ago` : `${Math.floor(seconds / 3600)}h ago`}`;
    }
    const add = (heading, text) => {
      if (!text) return;
      node('h2', '', statusMount).textContent = heading;
      node('p', '', statusMount).textContent = text;
    };
    add('Goal', c.goal);
    if (plan.length) {
      node('h2', '', statusMount).textContent = 'Plan';
      const bar = node('div', 'meter', statusMount);
      node('span', '', bar).style.width = `${rollup.percent}%`;
      const list = node('ol', '', statusMount);
      for (const step of plan) {
        const item = node('li', step.status || 'pending', list);
        node('span', 'status-glyph', item).textContent = step.status === 'done' ? '✓' : step.status === 'active' ? '◉' : '○';
        item.append(document.createTextNode(step.text));
      }
    }
    add('Latest update', c.update);
  }

  function render() {
    const s = selected && selected !== NEW_CHAT ? session() : null;
    copyButton.hidden = !s || mode === 'new' || !!editing;
    const host = s && (s.host || (String(s.stream_id || '').includes(':') ? s.stream_id.split(':')[0] : ''));
    const roster = config.hostIds || ['local'];
    machine.hidden = !host || !hostPresentation.showMachineIcons(config, roster, knownHosts());
    if (thread) {
      machine.hidden = false;
      machine.title = 'Thread';
      machine.setAttribute('role', 'img');
      machine.setAttribute('aria-label', 'Thread');
      const mark = threadMarkSvg(machine.ownerDocument, summaryModel.mark);
      if (mark) machine.replaceChildren(mark); else machine.innerHTML = icons.threads;
    } else if (!machine.hidden) {
      const label = hostPresentation.hostLabel(config, host); machine.title = label; machine.setAttribute('role', 'img'); machine.setAttribute('aria-label', label);
      const sigil = (machineSigil || env.PentacleCosmic?.machineSigil)?.(hostPresentation.hostSigil(config, host, roster), {size: 22, color: 'currentColor'});
      machine.replaceChildren(...(sigil ? [sigil] : []));
    }
    if (mode !== 'new' && s) {
      titleName.textContent = thread?.id && summaryModel.title ? summaryModel.title : getSessionName(s);
      title.setAttribute('aria-label', getSessionName(s));
      title.title = getSessionName(s);
      model.textContent = thread?.id && summaryModel.lane ? summaryModel.lane : modelAndEffort(s);
      model.hidden = !model.textContent;
      if (!asking) {
        statusButton.hidden = !!thread?.id || !s.status_card;
        renameButton.hidden = deleteButton.hidden = !editable();
        renameButton.disabled = deleteButton.disabled = isPending(s.stream_id);
      }
      const place = !card.hidden && mode === 'thread' ? restoredScroll : null;
      if (paintTranscript(inner, s.stream_id, place)) restoredScroll = null;
      if (mode === 'status') renderStatus(s);
    } else if (mode !== 'new' && !asking) {
      // A chat whose row is gone offers nothing the list would refuse.
      renameButton.hidden = deleteButton.hidden = true;
    }
  }

  function editable() {
    const s = selected && selected !== NEW_CHAT ? session() : null;
    return !!s && mode !== 'new' && canEdit(s);
  }

  function finishRename(edit, save, restoreFocus) {
    if (editing !== edit) return; // Escape may cause a subsequent blur.
    editing = null;
    const name = edit.input.value.trim();
    edit.input.remove();
    title.hidden = false;
    if (save && name && name !== edit.name) void onRename(edit.id, name);
    else render();
    // Enter and Escape return focus to the title; a blur leaves it where the reader put it.
    if (restoreFocus) title.focus();
  }

  function startRename() {
    const s = session();
    if (!editable() || editing || asking || isPending(s.stream_id)) return;
    const input = node('input', 'next-chat-edit');
    input.type = 'text';
    input.value = getSessionName(s);
    input.spellcheck = false;
    input.autocomplete = 'off';
    input.setAttribute('aria-label', 'Chat name');
    const edit = editing = { id: s.stream_id, name: input.value, input };
    input.addEventListener('blur', () => finishRename(edit, true, false));
    input.addEventListener('keydown', event => {
      if (event.isComposing || !['Enter', 'Escape'].includes(event.key)) return;
      event.preventDefault();
      event.stopPropagation();
      finishRename(edit, event.key === 'Enter', true);
    });
    title.hidden = true; copyButton.hidden = true;
    heading.prepend(input);
    input.focus(); input.select();
  }

  function endAsk(restore) {
    if (!asking) return;
    asking.remove();
    asking = null;
    renderMode();
    if (restore) deleteButton.focus();
  }

  function startDelete() {
    const s = session();
    if (!editable() || editing || asking || isPending(s.stream_id)) return;
    const id = s.stream_id;
    const ask = asking = node('span', 'next-chat-ask');
    const question = node('span', 'next-chat-question', ask);
    question.textContent = 'Delete chat?';
    const cancel = button('Cancel', '', 'next-chat-cancel');
    cancel.textContent = 'Cancel';
    const confirm = button('Delete', '', 'next-chat-confirm');
    confirm.textContent = 'Delete';
    ask.append(cancel, confirm);
    cancel.onclick = () => endAsk(true);
    confirm.onclick = () => { endAsk(false); void onDelete(id); };
    for (const control of controls) control.hidden = true;
    head.append(ask);
    cancel.focus();
  }

  function renderMode() {
    const form = mode === 'new';
    const edit = editable();
    terminalButton.hidden = form;
    fullButton.hidden = closeButton.hidden = false;
    renameButton.hidden = deleteButton.hidden = !edit;
    statusButton.hidden = form || !!thread?.id || !session()?.status_card;
    summaryView.setEnabled(!!thread?.id && mode === 'thread');
    body.hidden = mode !== 'thread';
    composerMount.hidden = mode === 'terminal' || form;
    terminalMount.hidden = mode !== 'terminal';
    statusMount.hidden = mode !== 'status';
    newChatMount.hidden = !form;
    terminalButton.classList.toggle('active', mode === 'terminal');
    statusButton.classList.toggle('active', mode === 'status');
    if (asking) for (const control of controls) control.hidden = true;
  }

  function startTerminal() {
    const pending = openTerminal(session());
    const generation = terminalGeneration;
    void pending.catch(error => {
      if (generation !== terminalGeneration) return;
      disposeTerminal();
      if (mode === 'terminal' && !card.hidden) terminalMount.textContent = error.message || 'Unable to open terminal';
    });
  }

  // The host ends a tab's terminals with its connection. Say so while it is down,
  // and open the terminal again in a card that still shows one.
  function setConnected(connected) {
    if (mode !== 'terminal' || card.hidden) return;
    if (!connected) {
      disposeTerminal();
      terminalMount.textContent = 'Connection lost. The terminal opens again when the connection is back.';
    } else if (!terminal) startTerminal();
  }

  function setMode(requested) {
    const s = session();
    if (!s) return;
    const previous = mode;
    if (previous === 'thread') history.set(selected, { scroll: transcriptPlace(inner) });
    mode = nextMode(mode, requested);
    if (mode === 'terminal') void composer?.cancelRecording();
    if (previous === 'terminal' && mode !== 'terminal') disposeTerminal();
    renderMode();
    if (mode === 'terminal') startTerminal();
    render();
    onMode?.();
  }

  async function paintNewChat(generation) {
    newChatMount.textContent = 'Loading…';
    try {
      const response = await catalogLoader.load({ refresh: true });
      if (generation !== selection) return;
      if (!response?.ok) throw new Error(response?.error || 'Unable to load models');
      const hosts = Array.isArray(config.hostIds) && config.hostIds.length ? config.hostIds : ['local'];
      newChatControl = mountNewChatForm(newChatMount, {
        catalog: response.catalog, machineOptions: hosts.map(id => ({ id, label: hostPresentation.hostLabel(config, id) })),
        localHostId: config.chatStream?.localHost || config.localHostId || 'local', accountLabels: config.chatStream?.accountLabels || {},
        thread: !!thread, spawn: thread?.picker || (request => cc.chatSpawnV2(request)),
        store: thread ? null : store,
        onStarted: ({ streamId, session }) => { if (generation === selection) onStarted(key, streamId, session); },
      });
    } catch (error) {
      if (generation === selection) newChatMount.textContent = error.message || 'Unable to load models';
    }
  }

  function saveHistory() {
    if (selected && selected !== NEW_CHAT) history.set(selected, {
      scroll: mode === 'thread' && !card.hidden ? transcriptPlace(inner) : history.get(selected)?.scroll ?? null,
    });
  }

  function setStream(id, seed, context = null) {
    if (id === selected && thread === context) return;
    summaryView.setEnabled(false); summaryModel = context?.summaryModel || {}; summaryActions = context?.summaryActions || {}; summaryView.update(summaryModel);
    thread = context;
    machine.removeAttribute('data-hue');
    machine.style.removeProperty('--thread-lane-color');
    ++selection;
    resetCopy();
    if (editing) { const edit = editing; editing = null; edit.input.remove(); title.hidden = false; }
    endAsk(false);
    newChatControl?.destroy();
    newChatControl = null;
    disposeTerminal();
    void composer?.dispose();
    composerMount.replaceChildren();
    composer = null;
    selected = id;
    admitted = seed;
    titleName.textContent = id === NEW_CHAT ? 'New chat' : '';
    title.hidden = !id || id === NEW_CHAT;
    model.hidden = true;
    showWorking(false, '');
    chatFor(inner).clear();
    delete inner.dataset.rendered;
    delete inner.dataset.linkVersion;
    inner.dataset.streamId = '';
    body.scrollTop = 0;
    const previous = id ? history.get(id) : null;
    restoredScroll = previous?.scroll ?? null;
    mode = id === NEW_CHAT ? 'new' : 'thread';
    renderMode();
    if (id === NEW_CHAT) void paintNewChat(selection);
    else if (id) {
      const registered = thread?.id ? { verify: registeredSendGuard({ cc, namespace: thread.namespace,
        threadId: thread.id, streamId: id, generation: thread.chat?.generation }) } : undefined;
      composer = chatFor(inner).compose({ host: composerMount, transcript: voice, streamId: id, drafts, cc, chatStore: store, env, recorderOptions, registered });
    }
    render();
  }

  function setVisible(visible, solo, covered = false) {
    const wasVisible = !card.hidden;
    if (wasVisible && !visible) {
      if (selected && mode === 'thread') restoredScroll = transcriptPlace(inner);
      void composer?.cancelRecording();
      disposeTerminal();
    }
    // A pending Delete question never outlives a change of what the card shows,
    // including the Assistant overlay coming over it or going away.
    if (asking && (!visible || !wasVisible || solo !== wasSolo || covered !== wasCovered)) endAsk(false);
    wasSolo = solo;
    wasCovered = covered;
    card.hidden = !visible;
    setChatFullScreen(fullButton, icons, solo);
    if (visible && mode === 'terminal' && (!wasVisible || !terminal)) startTerminal();
    if (!wasVisible && visible) render();
  }

  attachTranscript(inner, key);
  for (const event of ['focusin', 'pointerdown']) card.addEventListener(event, () => onUse(key));
  statusButton.onclick = () => setMode('status');
  terminalButton.onclick = () => setMode('terminal');
  renameButton.onclick = startRename;
  deleteButton.onclick = startDelete;
  // Escape answers an open Delete question before the page uses it (for example to leave full screen).
  card.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || !asking) return;
    event.preventDefault();
    event.stopPropagation();
    endAsk(true);
  });

  return { element: card, transcript: inner, title, render, setStream, setVisible, showWorking, session, saveHistory,
    setThreadMarkHue(hue) { if (thread && selected !== NEW_CHAT) setLaneHue(machine, hue); },
    updateThreadSummary(model, actions) { if (!thread?.id) return; summaryModel = model; summaryActions = actions; summaryView.update(model); render(); },
    get summaryView() { return summaryView; },
    // The working row is on screen only in a visible card whose composer shows.
    workingShown: () => !card.hidden && !composerMount.hidden,
    // After a layout pass: take a saved place that was waiting for final widths.
    settle() { if (restoredScroll !== null) render(); },
    writeTerminal(data) { terminal?.term.write(data); }, setConnected,
    focus() { composer?.focus(); }, get id() { return selected; } };
}

module.exports = { mountChatCard, NEW_CHAT };
