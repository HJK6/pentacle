"""Deterministic guidance selection from accepted first-parent history.

Read only: every Git call here is a read, none fetches, pulls, writes the
index or touches a ref. No model decides what a reviewer sees; the output is a
batch packet a later commission hands over unchanged. Cursors, batches and the
outbound notice live in guidance_cursor.py.
"""
from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass, field

# Generic defaults only. The real scope list is deployment configuration supplied through Config.
SCOPES = ('AGENTS.md', 'work/README.md', 'agents/', 'docs/agents/', 'docs/config/')
# Catalogs, personal records and routine logs never carry guidance.
EXCLUDE = ('*catalog*', 'docs/personal/*', 'docs/contacts/*', '*/log.md', '*.log', '*.jsonl')
MAX_BLOB = 200_000
ADJACENT_CHARS = 600
HEADING = re.compile(r'^(#{1,6})\s+(.+?)\s*$')
OPERATOR = re.compile(r'operator\s+instruction\s+#?(\w+)', re.I)
TRAILERS = ('Operator-Source', 'Memory-Request-Id', 'Memory-Principal')
GIT_ENV = {'GIT_OPTIONAL_LOCKS': '0', 'GIT_TERMINAL_PROMPT': '0', 'LC_ALL': 'C'}


class GitError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    repo: str
    ref: str = 'HEAD'
    scopes: tuple = SCOPES
    exclude: tuple = EXCLUDE
    max_commits: int = 2000
    max_part_bytes: int = 120_000
    initial_since: str | None = None
    initial_from: str | None = None
    fallback_since: str = '7 days ago'

    def __post_init__(self):
        for name in ('scopes', 'exclude'):
            value = getattr(self, name)
            if not isinstance(value, tuple) or any(not isinstance(item, str) or not item for item in value):
                raise ValueError('guidance_config_invalid:' + name)
        for name in ('max_commits', 'max_part_bytes'):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError('guidance_config_invalid:' + name)


def git(repo, *args, check=True):
    out = subprocess.run(['git', '-C', repo, '-c', 'core.quotepath=off', '--no-optional-locks', *args],
                         capture_output=True, env={**os.environ, **GIT_ENV})
    if check and out.returncode:
        raise GitError(out.stderr.decode('utf-8', 'replace').strip()[:300])
    return out


def text(repo, *args):
    return git(repo, *args).stdout.decode('utf-8', 'replace')


def resolve(repo, rev):
    out = git(repo, 'rev-parse', '--verify', '--quiet', rev + '^{commit}', check=False)
    return out.stdout.decode().strip() if out.returncode == 0 else None


def is_ancestor(repo, old, new):
    return git(repo, 'merge-base', '--is-ancestor', old, new, check=False).returncode == 0


def commit_count(repo, base, head):
    return int(text(repo, 'rev-list', '--first-parent', '--count', f'{base}..{head}' if base else head))


def in_scope(path, scopes):
    # A scope names a file or a directory; git's own pathspec reads `docs/config` and `docs/config/` alike.
    return any(path == s or path.startswith(s.rstrip('/') + '/') for s in scopes)


def excluded(path, patterns):
    return any(fnmatch.fnmatchcase(path, p) for p in patterns)


def parse_log(raw):
    """Commits oldest first: sha, parent, time, subject, body, [(status, path, old_path)]."""
    commits = []
    for chunk in raw.split('\x1e')[1:]:
        head, _, names = chunk.partition('\x1d')
        sha, parent, when, subject, body = (head.split('\x1f') + [''] * 5)[:5]
        touches = []
        for line in names.strip().splitlines():
            parts = line.split('\t')
            if len(parts) >= 2 and parts[0][:1] in 'AMDRCT':
                touches.append((parts[0][:1], parts[-1], parts[1] if parts[0][:1] in 'RC' else None))
        commits.append({'sha': sha, 'parent': parent.split(' ')[0] if parent else None, 'at': when,
                        'subject': subject, 'body': body, 'touches': touches})
    return commits


def read_range(cfg, base, head):
    """Scope-touching first-parent commits in base..head, oldest first."""
    rng = f'{base}..{head}' if base else head
    raw = text(cfg.repo, 'log', '--first-parent', '--reverse', '-M', '--name-status',
               '--format=%x1e%H%x1f%P%x1f%cI%x1f%s%x1f%b%x1d', rng, '--', *cfg.scopes)
    return parse_log(raw)


def bound_head(cfg, base, head):
    """Read the oldest max_commits commits so a long backlog advances contiguously."""
    if commit_count(cfg.repo, base, head) <= cfg.max_commits:
        return head, False
    revs = text(cfg.repo, 'rev-list', '--first-parent', '--reverse', f'{base}..{head}' if base else head).split()
    return revs[cfg.max_commits - 1], True


def start_point(cfg, head):
    """First-run lower bound: an explicit commit, else the parent of the first commit since a time."""
    if cfg.initial_from:
        return resolve(cfg.repo, cfg.initial_from)
    since = cfg.initial_since or cfg.fallback_since
    first = text(cfg.repo, 'rev-list', '--first-parent', '--reverse', f'--since={since}', head).split()
    if not first:
        return head
    return resolve(cfg.repo, first[0] + '^')


def unpublished(cfg):
    """Scope paths changed in the working tree but not yet committed by the publisher."""
    out = text(cfg.repo, 'status', '--porcelain', '--untracked-files=all', '--', *cfg.scopes)
    paths = sorted({line[3:].split(' -> ')[-1].strip('"') for line in out.splitlines() if len(line) > 3})
    return [p for p in paths if in_scope(p, cfg.scopes) and not excluded(p, cfg.exclude)]


class Blobs:
    """One long-lived `cat-file --batch` reader: a read-only process instead of a spawn per blob."""

    def __init__(self, repo):
        self.proc = subprocess.Popen(['git', '-C', repo, '--no-optional-locks', 'cat-file', '--batch'], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={**os.environ, **GIT_ENV})

    def get(self, sha, path):
        """(text, flag): text is None with a flag when it cannot be read exactly."""
        if not sha or not path:
            return None, None
        self.proc.stdin.write(f'{sha}:{path}\n'.encode())
        self.proc.stdin.flush()
        header = self.proc.stdout.readline().split()
        if len(header) != 3 or header[1] != b'blob':
            return None, 'blob_missing'
        size = int(header[2])
        if size > MAX_BLOB:
            # Drain the reply in small pieces so an oversized blob never sits in memory.
            left = size + 1
            while left:
                chunk = self.proc.stdout.read(min(left, 65536))
                if not chunk:
                    break
                left -= len(chunk)
            return None, 'blob_too_large'
        raw = self.proc.stdout.read(size + 1)[:-1]
        try:
            return raw.decode('utf-8'), None
        except UnicodeDecodeError:
            return None, 'not_text'

    def close(self):
        self.proc.stdin.close()
        self.proc.wait()


def sections(body):
    """Ordered [(key, heading, text)] split at headings outside code fences; repeated titles are numbered."""
    out, seen, fence = [], {}, False
    title, lines = '(preamble)', []
    def close():
        if title != '(preamble)' or any(x.strip() for x in lines):
            n = seen.get(title, 0)
            seen[title] = n + 1
            out.append((title if not n else f'{title} #{n + 1}', title, '\n'.join(lines).rstrip()))
    for line in body.split('\n'):
        if line.lstrip().startswith(('```', '~~~')):
            fence = not fence
        m = None if fence else HEADING.match(line)
        if m:
            close()
            title, lines = m.group(2), [line]
        else:
            lines.append(line)
    close()
    return out


def digest(value):
    return hashlib.sha256((value or '').encode()).hexdigest()


def operator_source(commit):
    ids = sorted(set(OPERATOR.findall(commit['subject'] + '\n' + commit['body'])))
    trailers = {}
    for line in commit['body'].splitlines():
        key, _, value = line.partition(':')
        if key in TRAILERS and value.strip():
            trailers[key] = value.strip()
    return {'instructions': ids, 'trailers': trailers} if ids or trailers else None


def revisions(blobs, commit, status, path, old_path):
    """Per changed section of one touch: (section key, heading, before text, after text, flags)."""
    after, flag_a = blobs.get(commit['sha'], path) if status != 'D' else (None, None)
    before, flag_b = blobs.get(commit['parent'], old_path or path) if status != 'A' and commit['parent'] else (None, None)
    flags = sorted({f for f in (flag_a, flag_b) if f})
    if flags or (after is None and before is None):
        return [('(file)', '(file)', before, after, flags or ['blob_missing'])]
    if status == 'D':
        flags.append('file_deleted')
    if status == 'A':
        flags.append('file_added')
    if old_path:
        flags.append('renamed_from:' + old_path)
    b = {k: (h, t) for k, h, t in sections(before or '')}
    a = {k: (h, t) for k, h, t in sections(after or '')}
    if len(a) <= 1 and len(b) <= 1 and not any(h != '(preamble)' for h, _ in [*a.values(), *b.values()]):
        # No heading to anchor a rule: surface the whole file and say so rather than guess.
        return [('(file)', '(file)', before, after, [*flags, 'section_ambiguous'])] if before != after else []
    out = []
    for key in [*b, *[k for k in a if k not in b]]:
        bt, at = b.get(key, (None, None))[1], a.get(key, (None, None))[1]
        if bt != at:
            out.append((key, (a.get(key) or b.get(key))[0], bt, at, flags))
    return out


def neighbours(blobs, sha, path, key):
    body, _ = blobs.get(sha, path)
    if body is None:
        return []
    items = sections(body)
    idx = next((i for i, (k, _, _) in enumerate(items) if k == key), None)
    if idx is None:
        return []
    return [{'section': items[i][0], 'where': 'before' if i < idx else 'after', 'text': items[i][2][:ADJACENT_CHARS]}
            for i in (idx - 1, idx + 1) if 0 <= i < len(items)]


def select(cfg, base, head, carry=None):
    """Cases for base..head. carry, if given, keeps only those revision ids (a deferred retry)."""
    blobs = Blobs(cfg.repo)
    try:
        return _select(cfg, blobs, base, head, carry)
    finally:
        blobs.close()


def _select(cfg, blobs, base, head, carry):
    commits = read_range(cfg, base, head)
    stats = {'scope_commits': len(commits), 'scope_touches': 0, 'scope_paths': 0,
             'excluded_touches': 0, 'duplicates_dropped': 0, 'noop_dropped': 0}
    paths, cases, order, seen = set(), {}, [], set()
    for commit in commits:
        src = operator_source(commit)
        for status, path, old in commit['touches']:
            if not in_scope(path, cfg.scopes):
                continue
            stats['scope_touches'] += 1
            paths.add(path)
            if excluded(path, cfg.exclude):
                stats['excluded_touches'] += 1
                continue
            for key, heading, bt, at, flags in revisions(blobs, commit, status, path, old):
                rev_id = digest(f'{path}\0{key}\0{commit["sha"]}')[:16]
                if carry is not None and rev_id not in carry:
                    continue
                if bt == at and not flags:
                    stats['noop_dropped'] += 1
                    continue
                same = (path, key, digest(bt), digest(at))
                if same in seen:
                    stats['duplicates_dropped'] += 1
                    cases[(path, key)]['after'] = at  # the repeat still leaves the file in this state
                    continue
                seen.add(same)
                case = cases.get((path, key))
                if case is None:
                    case = cases[(path, key)] = {'path': path, 'section': key, 'heading': heading, 'flags': set(),
                                                 'before': bt, 'revisions': []}
                    order.append((path, key))
                case['after'], case['head_sha'] = at, commit['sha']
                case['flags'].update(flags)
                case['revisions'].append({'rev_id': rev_id, 'sha': commit['sha'], 'at': commit['at'],
                                          'subject': commit['subject'], 'operator_source': src,
                                          'before': bt, 'after': at})
    stats['scope_paths'] = len(paths)
    out = []
    for path, key in order:
        case = cases[(path, key)]
        case['adjacent'] = neighbours(blobs, case['head_sha'], path, key) if case['after'] is not None else []
        if not any(r['operator_source'] for r in case['revisions']):
            case['flags'].add('operator_source_missing')
        case['flags'] = sorted(case['flags'])
        case['case_id'] = digest(f'{path}\0{key}\0{case["revisions"][0]["rev_id"]}')[:16]
        del case['head_sha']
        out.append(case)
    return out, stats


def bucket(path):
    parts = path.split('/')
    return '/'.join(parts[:2]) if parts[0] in ('docs',) and len(parts) > 2 else parts[0]


def size(case):
    return len(json.dumps(case, sort_keys=True))


def split_parts(cases, budget):
    """Pack cases into parts at natural topic boundaries: scope bucket, then path, then section.

    A path that fits stays whole. One that does not splits between its cases (sections), in order,
    never inside a case. A single case still over budget stays whole in a part of its own and is
    flagged oversize_case, never dropped or truncated."""
    groups = {}
    for case in cases:
        if size(case) > budget and 'oversize_case' not in case['flags']:
            case['flags'] = sorted([*case['flags'], 'oversize_case'])
        groups.setdefault((bucket(case['path']), case['path']), []).append(case)
    parts, cur, used = [], [], 0
    for _, items in sorted(groups.items()):
        weight = sum(size(c) for c in items)
        if weight <= budget:
            if cur and used + weight > budget:
                parts.append(cur)
                cur, used = [], 0
            cur.extend(items)
            used += weight
            continue
        if cur:
            parts.append(cur)
            cur, used = [], 0
        for case in items:
            w = size(case)
            if cur and used + w > budget:
                parts.append(cur)
                cur, used = [], 0
            cur.append(case)
            used += w
    if cur:
        parts.append(cur)
    return parts


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def delta(rev):
    """A concise unified delta of one revision of a section, with its context lines trimmed."""
    lines = difflib.unified_diff((rev['before'] or '').splitlines(), (rev['after'] or '').splitlines(), lineterm='', n=1)
    body = [line for line in lines if not line.startswith(('---', '+++'))]
    return '\n'.join(body) if body else '(no textual change)'


def render_commission(packet, index=None):
    """The reviewer brief for one part, built from the stored packet alone."""
    parts = packet['parts']
    chosen = [(i, p) for i, p in enumerate(parts, 1) if index in (None, i)]
    head = [f"Guidance review batch {packet['batch_id']} range {packet['ranges'][0]['from'] or 'start'}..{packet['ranges'][-1]['to']}",
            f"cases {sum(len(p) for _, p in chosen)}; report covered case ids and any context gaps; propose no edit",
            ]
    for gap in packet.get('gaps', []):
        head.append(f"GAP {gap['kind']}: {gap['ref']} {gap['reason']}")
    for path in packet.get('unpublished', []):
        head.append(f'UNPUBLISHED (not reviewed here): {path}')
    lines = list(head)
    for i, part in chosen:
        lines.append(f'== part {i}/{len(parts)} ==')
        for case in part:
            lines.append(f"-- case {case['case_id']} {case['path']} :: {case['section']} flags={','.join(case['flags']) or 'none'}")
            many = len(case['revisions']) > 1
            for n, rev in enumerate(case['revisions'], 1):
                src = rev['operator_source']
                lines.append(f"revision {n}/{len(case['revisions'])} {rev['sha']} {rev['at']} {rev['subject']} operator_source={canonical(src) if src else 'missing'}")
                if many:
                    # Every intermediate state reaches the reviewer, including one a later edit reverted.
                    lines.append('DELTA:\n' + delta(rev))
            lines.append('BEFORE (first revision):\n' + (case['before'] if case['before'] is not None else '(absent)'))
            lines.append('AFTER (final):\n' + (case['after'] if case['after'] is not None else '(absent)'))
            for adj in case['adjacent']:
                lines.append(f"ADJACENT ({adj['where']}) {adj['section']}:\n{adj['text']}")
    return '\n'.join(lines)
