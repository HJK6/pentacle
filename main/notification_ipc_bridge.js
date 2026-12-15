'use strict';

function defaultNormalizeError(error) {
  if (error && typeof error === 'object') {
    return String(error.error || error.message || JSON.stringify(error));
  }
  return String(error || 'Chat stream command failed');
}

function registerNotificationIpcHandlers(ipcMain, chatStreamClient, normalizeError = defaultNormalizeError) {
  ipcMain.handle('chat-stream:prompt-list', async (_, args) => {
    try {
      const reply = await chatStreamClient.promptList(args || null);
      return { ok: true, ...reply };
    } catch (error) {
      return { ok: false, error: normalizeError(error) };
    }
  });
  ipcMain.handle('chat-stream:prompt-snooze', async (_, args) => {
    try {
      const reply = await chatStreamClient.promptSnooze(args || {});
      return { ok: true, ...reply };
    } catch (error) {
      return { ok: false, error: normalizeError(error) };
    }
  });
  ipcMain.handle('chat-stream:notification-list', async (_, args) => {
    try {
      const reply = await chatStreamClient.notificationList(args || null);
      return { ok: true, ...reply };
    } catch (error) {
      return { ok: false, error: normalizeError(error) };
    }
  });
  ipcMain.handle('chat-stream:notification-resolve', async (_, args) => {
    const a = args || {};
    try {
      const payload = {
        notification_id: a.notificationId,
        action_kind: a.actionKind,
        choice: a.choice,
        selections: a.selections,
        text: a.text,
        custom_text: a.custom_text !== undefined ? a.custom_text : a.customText,
        note: a.note,
        submit: a.submit,
        by: a.by || 'operator',
        spawn: a.spawn,
      };
      if (a.action_id !== undefined) payload.action_id = a.action_id;
      else if (a.actionId !== undefined) payload.action_id = a.actionId;
      const reply = await chatStreamClient.notificationResolve(payload);
      // reply carries `notification` (the updated record).
      return { ok: true, ...reply };
    } catch (error) {
      return { ok: false, error: normalizeError(error) };
    }
  });
  // Save on a secret entry card. A refusal returns only the daemon's rule name, never a message: no
  // text from below this layer, which could quote what was sent, reaches the page.
  ipcMain.handle('chat-stream:secret-put', async (_, args) => {
    const a = args || {};
    try {
      const reply = await chatStreamClient.secretPut({ question_id: a.question_id, values: a.values });
      return { ok: true, question_id: reply?.question_id, name: reply?.name };
    } catch (error) {
      const code = error && typeof error === 'object' && typeof error.error_code === 'string' && /^secret_[a-z_]+$/.test(error.error_code)
        ? error.error_code : error && error.error === 'timed_out' ? 'timed_out' : 'failed';
      return { ok: false, error: code };
    }
  });
  ipcMain.handle('chat-stream:notification-create', async (_, args) => {
    try {
      const reply = await chatStreamClient.notificationCreate(args || {});
      return { ok: true, ...reply };
    } catch (error) {
      return { ok: false, error: normalizeError(error) };
    }
  });
}

module.exports = {
  registerNotificationIpcHandlers,
};
