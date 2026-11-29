"""Test-only installation and analysis of moved-module import records."""
import codecs
import json
import os
from pathlib import Path
import shutil

HERE = Path(__file__).resolve().parent
HOOK = '00_import_audit.pth'
OBSERVER = 'import_audit_observer.py'
CONFIG = 'import_audit_config.json'
# 131072 is Linux's per-argument limit, so no argv string is cut; -q (not -qq) keeps "+++ killed by" exit lines.
TRACE_OPTIONS = ['-ff', '--seccomp-bpf', '-e', 'trace=execve,execveat', '-s', '131072', '-q']


def site_packages(venv):
    matches = list((Path(venv) / 'lib').glob('python*/site-packages'))
    if len(matches) != 1:
        raise ValueError('expected one venv site-packages')
    return matches[0]


def install(venv, evidence, names):
    site = site_packages(venv)
    evidence = Path(evidence)
    evidence.mkdir(parents=True, exist_ok=False)
    if any((site / name).exists() for name in (HOOK, OBSERVER, CONFIG)):
        raise ValueError('existing import observer')
    (site / CONFIG).write_text(json.dumps({'output': str(evidence.resolve()), 'names': names}))
    shutil.copyfile(HERE / "import_audit.py", site / OBSERVER)
    (site / HOOK).write_text('import import_audit_observer\n')


def mapping(checkout):
    root = Path(checkout)
    aliases = json.loads((root / 'scripts/test-selection.json').read_text()).get('module_aliases', {})
    service = root / 'services/chat-stream-v2'
    moved = {path.resolve() for directory in ('core', 'features')
             for path in (service / directory).rglob('*.py')}
    mapped = {(root / dest).resolve() for dest in aliases}
    if moved != mapped:
        raise ValueError('moved tree and module map differ')
    names = {}
    for dest in aliases:
        name = Path(dest).stem
        if name.casefold() in {n.casefold() for n in names}:
            raise ValueError('duplicate moved stem')
        names[name] = str((root / dest).resolve().parent)
    retained = {path.stem.casefold() for path in service.glob('*.py')}
    if retained.intersection(name.casefold() for name in names):
        raise ValueError('moved stem collides with retained root')
    return names


def verdict(evidence):
    errors = []
    starts = 0
    for file in Path(evidence).glob('*.jsonl'):
        for line in file.read_text().splitlines():
            row = json.loads(line)
            if row.get('start'):
                starts += 1
            elif not row.get('ok'):
                errors.append('failed import ' + row['name'])
            elif not row['origin'] or Path(row['origin']).resolve().parent != Path(row['allowed']).resolve():
                errors.append('wrong origin ' + row['name'])
    if not starts:
        errors.append('no observer starts')
    return errors


def trace_verdict(trace, evidence, venv, test_tmp=None, checkout=None):
    """Compare successful Python execs with independent observer starts."""
    import re
    starts = {}
    for file in Path(evidence).glob('*.jsonl'):
        for line in file.read_text().splitlines():
            row = json.loads(line)
            if row.get('start'):
                starts[row['pid']] = starts.get(row['pid'], 0) + 1
    errors, executions, killed = [], {}, set()
    python_execs = 0
    pattern = re.compile(r'^execve(?:at)?\((.*)\)\s+=\s+0\s*$')
    files = [path for path in Path(trace).parent.glob(Path(trace).name + '.*')
             if path.name[len(Path(trace).name) + 1:].isdigit()]
    if not files:
        raise FileNotFoundError('no per-process exec traces')
    for file in files:
        pid = int(file.name.rsplit('.', 1)[1])
        for line in file.read_text().splitlines():
            match = pattern.match(line)
            if not match:
                if line.startswith('+++ killed by'):
                    killed.add(pid)
                if 'execve' in line and ('<unfinished' in line or 'resumed>' in line):
                    errors.append('incomplete exec trace')
                continue
            args = match[1]
            if re.search(r'"\.\.\.|, \.\.\.\]', args):
                errors.append('truncated exec trace')
                continue
            quoted = re.findall(r'"(?:\\.|[^"\\])*"', args)
            if not quoted:
                errors.append('unparseable exec trace')
                continue
            values = [os.fsdecode(codecs.escape_decode(item[1:-1].encode('utf-8'))[0]) for item in quoted]
            executions.setdefault(pid, []).append((values[0], values[1:]))
    for pid, images in executions.items():
        for index, (executable, argv) in enumerate(images):
            if not re.fullmatch(r'(?:python(?:[0-9.]*)?|pypy(?:[0-9.]*)?)', Path(executable).name):
                continue
            python_execs += 1
            flags = []
            for arg in argv[1:]:
                if arg in ('-c', '-m', '--') or not arg.startswith('-'):
                    break
                flags.append(arg)
            isolated = any(flag.startswith('-') and not flag.startswith('--') and 'I' in flag[1:] for flag in flags)
            no_site = any(flag.startswith('-') and not flag.startswith('--') and 'S' in flag[1:] for flag in flags)
            trampoline = (isolated and no_site and
                          any('signal.signal(signal.SIGINT, signal.SIG_DFL)' in item and
                              'os.execvp(sys.argv[1], sys.argv[1:])' in item for item in argv))
            if trampoline:
                if index + 1 == len(images):
                    errors.append('trampoline did not exec')
                continue
            if no_site or Path(executable).parent != Path(venv) / 'bin':
                parent = Path(executable).parent.resolve()  # the parent only: a venv python links to its base
                roots = [('gate_venv', Path(venv) / 'bin'), ('runner_temp', os.environ.get('RUNNER_TEMP')),
                         ('toolcache', os.environ.get('RUNNER_TOOL_CACHE')),
                         ('test_tmp', test_tmp), ('checkout', checkout)]
                roots += [('system', root) for root in ('/usr/bin', '/usr/local/bin', '/bin')]
                location = next((name for name, root in roots
                                 if root and Path(root).resolve() in (parent, *parent.parents)), 'other')
                errors.append('unwitnessed Python interpreter: %s %s %s' % (
                    Path(executable).name, 'no_site' if no_site else 'outside_venv', location))
            elif starts.get(pid, 0):
                starts[pid] -= 1
            elif not (pid in killed and index + 1 == len(images)):  # a kill before site leaves no start
                errors.append('Python exec missing observer start')
    if not python_execs:
        errors.append('trace contains no Python execs')
    return errors
