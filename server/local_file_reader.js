'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { executionHost, quote } = require('../main/execution_host');

const REMOTE_READER = String.raw`import errno,json,os,re,stat,sys
def emit(value):
 sys.stdout.buffer.write(json.dumps(value,separators=(',',':')).encode('utf-8')+b'\n');sys.stdout.buffer.flush()
line=sys.stdin.buffer.readline(1048577)
if not line or len(line)>1048576:
 emit({'ok':False,'code':'invalid_request'});sys.exit(2)
try:
 request=json.loads(line.decode('utf-8'))
 candidate=request.get('path') if isinstance(request,dict) else None
 if not isinstance(candidate,str) or not candidate.startswith('/') or '\x00' in candidate: raise ValueError()
 mount=request.get('mount')
 if mount is not None and (not isinstance(mount,str) or not mount.startswith('/') or '\x00' in mount): raise ValueError()
except Exception:
 emit({'ok':False,'code':'invalid_request'});sys.exit(2)
if mount is not None and (not candidate.startswith(mount.rstrip('/')+'/') or not os.path.ismount(mount)):
 emit({'ok':False,'code':'drive_unavailable'});sys.exit(1)
paths=[candidate]
match=re.search(r':([0-9]+)$',candidate)
if match: paths.append(candidate[:match.start()])
fd=None
for index,value in enumerate(paths):
 try:
  fd=os.open(value,os.O_RDONLY|getattr(os,'O_NONBLOCK',0))
  break
 except OSError as error:
  if index==0 and len(paths)>1 and error.errno in (errno.ENOENT,errno.ENOTDIR): continue
  code='not_found' if error.errno in (errno.ENOENT,errno.ENOTDIR) else 'permission_denied' if error.errno in (errno.EACCES,errno.EPERM) else 'read_failed'
  emit({'ok':False,'code':code});sys.exit(1)
try:
 metadata=os.fstat(fd)
 if not stat.S_ISREG(metadata.st_mode):
  os.close(fd);fd=None;emit({'ok':False,'code':'not_regular'});sys.exit(1)
 emit({'ok':True,'size':metadata.st_size,'basename':os.path.basename(value)})
 while True:
  chunk=os.read(fd,65536)
  if not chunk: break
  sys.stdout.buffer.write(chunk);sys.stdout.buffer.flush()
finally:
 if fd is not None: os.close(fd)`;

class FileReadError extends Error {
  constructor(code) { super(code); this.name = 'FileReadError'; this.code = code; }
}

function localErrorCode(error) {
  if (error?.code === 'ENOENT' || error?.code === 'ENOTDIR') return 'not_found';
  if (error?.code === 'EACCES' || error?.code === 'EPERM') return 'permission_denied';
  return 'read_failed';
}

function withLineFallback(value) {
  const candidates = [value];
  if (/:[0-9]+$/.test(value)) candidates.push(value.replace(/:[0-9]+$/, ''));
  return candidates;
}

// A drive-letter link names a drive mount; an unmounted drive leaves an ordinary
// directory behind, so the mount must be a mount point before anything under it is read.
async function requireDriveMount(filePath, mount) {
  if (mount === undefined) return;
  if (typeof mount !== 'string' || !filePath.startsWith(`${mount.replace(/\/+$/, '')}/`)) throw new FileReadError('drive_unavailable');
  try {
    const [here, parent] = await Promise.all([fs.promises.stat(mount), fs.promises.stat(path.join(mount, '..'))]);
    if (here.dev !== parent.dev || here.ino === parent.ino) return;
  } catch {}
  throw new FileReadError('drive_unavailable');
}

async function openLocalReader(filePath, { mount } = {}) {
  await requireDriveMount(filePath, mount);
  let handle;
  let lastError;
  for (const candidate of withLineFallback(filePath)) {
    try {
      handle = await fs.promises.open(candidate, fs.constants.O_RDONLY | (fs.constants.O_NONBLOCK || 0));
    } catch (error) {
      lastError = error;
      if (candidate !== filePath && (error?.code === 'ENOENT' || error?.code === 'ENOTDIR')) break;
      if (candidate === filePath && withLineFallback(filePath).length > 1
          && (error?.code === 'ENOENT' || error?.code === 'ENOTDIR')) continue;
      throw new FileReadError(localErrorCode(error));
    }
    const stat = await handle.stat().catch(async error => { await handle.close().catch(() => {}); throw new FileReadError(localErrorCode(error)); });
    if (!stat.isFile()) {
      await handle.close().catch(() => {});
      throw new FileReadError('not_regular');
    }
    const stream = handle.createReadStream({ autoClose: false, start: 0, highWaterMark: 64 * 1024 });
    let closePromise = null;
    return {
      size: stat.size,
      basename: path.basename(candidate),
      stream,
      close: async () => {
        if (closePromise) return closePromise;
        closePromise = (async () => {
          if (!stream.closed) {
            const didClose = new Promise(resolve => stream.once('close', resolve));
            stream.destroy();
            await didClose;
          }
          await handle.close().catch(() => {});
        })();
        return closePromise;
      },
    };
  }
  throw new FileReadError(localErrorCode(lastError));
}

function shellTarget(remote) {
  const host = String(remote?.host || '');
  const user = String(remote?.user || '');
  const port = Number(remote?.port || 22);
  if (!/^[A-Za-z0-9_.:-]+$/.test(host) || (user && !/^[A-Za-z0-9_.-]+$/.test(user))
      || !Number.isInteger(port) || port < 1 || port > 65535) throw new FileReadError('transport_unavailable');
  return { target: user ? `${user}@${host}` : host, port };
}

function readRemoteHeader(readable, { maxBytes = 4096, timeoutMs = 12000, signal } = {}) {
  return new Promise((resolve, reject) => {
    let prefix = Buffer.alloc(0);
    const timer = setTimeout(() => finish(reject, new FileReadError('transport_unavailable')), timeoutMs);
    timer.unref?.();
    const cleanup = () => {
      clearTimeout(timer);
      readable.off('data', onData);
      readable.off('end', onEnd);
      readable.off('error', onError);
      signal?.removeEventListener('abort', onAbort);
    };
    const finish = (fn, value) => { cleanup(); fn(value); };
    const onError = error => { cleanup(); reject(error); };
    const onEnd = () => finish(reject, new FileReadError('reader_unavailable'));
    const onAbort = () => finish(reject, new FileReadError('cancelled'));
    const onData = chunk => {
      const data = Buffer.from(chunk);
      const newline = data.indexOf(0x0a);
      if (newline < 0) {
        if (prefix.length + data.length > maxBytes) { finish(reject, new FileReadError('reader_unavailable')); return; }
        prefix = Buffer.concat([prefix, data]);
        return;
      }
      const headerBytes = Buffer.concat([prefix, data.subarray(0, newline)]);
      if (headerBytes.length > maxBytes) { finish(reject, new FileReadError('reader_unavailable')); return; }
      const remainder = data.subarray(newline + 1);
      readable.pause();
      cleanup();
      if (remainder.length) readable.unshift(remainder);
      try { resolve(JSON.parse(headerBytes.toString('utf8'))); }
      catch { reject(new FileReadError('reader_unavailable')); }
    };
    readable.on('data', onData);
    readable.once('end', onEnd);
    readable.once('error', onError);
    signal?.addEventListener('abort', onAbort, { once: true });
    if (signal?.aborted) onAbort();
  });
}

function remoteReaderCommand(host, spawnProcess = spawn) {
  let file;
  let args;
  if (host.kind === 'wsl') {
    const distro = String(host.wsl?.distro || '');
    const user = String(host.wsl?.user || '');
    if (!/^[A-Za-z0-9_.-]+$/.test(distro) || (user && !/^[A-Za-z0-9_.-]+$/.test(user))) {
      throw new FileReadError('transport_unavailable');
    }
    args = ['-d', distro];
    if (user) args.push('-u', user);
    args.push('--', 'python3', '-c', REMOTE_READER);
    file = 'wsl.exe';
  } else {
    const { target, port } = shellTarget(host.remote);
    args = ['-T', '-oBatchMode=yes', '-oConnectTimeout=5', '-oServerAliveInterval=15',
      '-p', String(port), '--', target, `python3 -c ${quote(REMOTE_READER)}`];
    file = 'ssh';
  }
  return spawnProcess(file, args, { stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true });
}

async function openRemoteReader(host, filePath, spawnProcess = spawn, signal, { mount } = {}) {
  let child;
  try { child = remoteReaderCommand(host, spawnProcess); }
  catch (error) { throw error instanceof FileReadError ? error : new FileReadError('transport_unavailable'); }
  child.stderr?.resume();
  let childClosed = false;
  let closeTask = null;
  const childClose = new Promise(resolve => child.once('close', (...args) => {
    childClosed = true;
    resolve(args);
  }));
  child.once('error', () => {});
  child.stdin?.on('error', () => {});
  const close = async () => {
    if (closeTask) return closeTask;
    if (childClosed) return;
    child.stdout?.destroy();
    child.stdin?.destroy();
    child.kill('SIGTERM');
    const timer = setTimeout(() => child.kill('SIGKILL'), 1000);
    timer.unref?.();
    closeTask = Promise.race([childClose, new Promise(resolve => setTimeout(resolve, 1500))])
      .finally(() => clearTimeout(timer));
    return closeTask;
  };
  try {
    const wirePath = JSON.stringify(mount === undefined ? { path: filePath } : { path: filePath, mount }) + '\n';
    if (Buffer.byteLength(wirePath, 'utf8') > 1024 * 1024) throw new FileReadError('invalid_path');
    child.stdin.end(wirePath, 'utf8');
    const header = await readRemoteHeader(child.stdout, { signal });
    if (header?.ok !== true) throw new FileReadError(typeof header?.code === 'string' ? header.code : 'reader_unavailable');
    if (!Number.isSafeInteger(header.size) || header.size < 0) throw new FileReadError('reader_unavailable');
    const basename = typeof header.basename === 'string' && header.basename && !/[\/\\\0]/.test(header.basename)
      ? header.basename : path.posix.basename(filePath);
    return { size: header.size, basename, stream: child.stdout, close };
  } catch (error) {
    await close();
    if (error instanceof FileReadError) throw error;
    if (error?.code === 'EACCES' || error?.code === 'EPERM') throw new FileReadError('permission_denied');
    throw new FileReadError('transport_unavailable');
  }
}

async function openHostFileReader(config, hostId, filePath, { spawnProcess = spawn, signal, mount } = {}) {
  if (typeof filePath !== 'string' || !filePath.startsWith('/') || filePath.includes('\0')) {
    throw new FileReadError('invalid_path');
  }
  let host;
  try { host = executionHost(config, hostId); }
  catch { throw new FileReadError('origin_unavailable'); }
  if (host.kind === 'local') return openLocalReader(filePath, { mount });
  if (host.kind === 'wsl' || host.kind === 'ssh') return openRemoteReader(host, filePath, spawnProcess, signal, { mount });
  throw new FileReadError('origin_unavailable');
}

module.exports = { FileReadError, openHostFileReader, openLocalReader, openRemoteReader, REMOTE_READER };
