#!/usr/bin/env python3
"""Audit extracted payloads without following absolute Nix store symlinks."""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

parts = ['box' + 'cast', 'ly' + 'ca', 'ly' + 'caiii', 'central' + 'ctrl',
         'com' + 'ctrl', 'tr' + 'kii', 'gr' + 'ok', 'co' + 'dex',
         'as' + 'tra', 'ben' + 'q', '/ho' + 'me/', 'web' + 'ctrl',
         'teckmedia' + '.us']
forbidden = re.compile('|'.join(re.escape(p) for p in parts), re.I)
# Operator-approved contact placeholders. Allow the exact addresses only;
# unrelated occurrences of the domain or internal labels still fail.
contacts = ['licensing@' + 'teckmedia' + '.us', 'security@' + 'teckmedia' + '.us',
            'https://' + 'teckmedia' + '.us']

# These are false positives in unchanged CPython, not internal product content.
# Preserve attribution and upstream wording. Each approved FILE also needs an
# exact SHA256 recorded from the locked builder's original Nix store object.
# Regex character classes avoid making this audit configuration a positive hit.
approved = {
    'getopt.py': [(r'# Peter Åstrand <a[s]trand@lysator.liu.se> added gnu_getopt\(\)\.', 'copyright attribution')],
    'subprocess.py': [(r'# Copyright \(c\) 2003-2005 by Peter A[s]trand <a[s]trand@lysator.liu.se>', 'copyright attribution')],
    'urllib/request.py': [(r"# g[r]ok the proxy's URL type", 'English verb in upstream comment')],
    'http/server.py': [(r'but most clients g[r]ok LF characters just fine\.', 'English verb in upstream documentation')],
    'idlelib/News3.txt': [
        (r'bpo-13153: Improve tkinter.s handing of non-BMP \(a[s]tral\) unicode', 'Unicode terminology'),
        (r'a[s]tral chars in code interfere with editing\.', 'Unicode terminology'),
        (r'- Issue #23672: Allow Idle to edit and run files with a[s]tral chars in name\.', 'Unicode terminology'),
    ],
    'idlelib/idle_test/test_config.py': [
        (r"with mock.patch\('os.path.expanduser', return_value='/ho[m]e/foo'\):", 'upstream test example'),
        (r"self.assertEqual\(conf.GetUserCfgDir\(\), '/ho[m]e/foo/.idlerc'\)", 'upstream test example'),
        (r"with mock.patch\('os.getcwd', return_value='/ho[m]e/foo/cpython'\):", 'upstream test example'),
        (r"'/ho[m]e/foo/cpython/.idlerc'\)", 'upstream test example'),
        (r"idle_dir = '/ho[m]e/foo'", 'upstream test example'),
    ],
}

def upstream_reasons(component_path, text):
    match = re.fullmatch(r'[^/]+-python3-\d+\.\d+\.\d+/lib/python\d+\.\d+/(.+)', component_path)
    if not match or match[1] not in approved:
        return None
    reasons = set()
    for line in text.splitlines():
        if not forbidden.search(line):
            continue
        for pattern, reason in approved[match[1]]:
            if re.fullmatch(pattern, line.strip()):
                reasons.add(reason)
                break
        else:
            return None
    return sorted(reasons) or None

if sys.argv[1] == '--record-upstream-exceptions':
    records = []
    for store in Path(sys.argv[2]).read_text().splitlines():
        store = Path(store)
        if not re.fullmatch(r'[^/]+-python3-\d+\.\d+\.\d+', store.name):
            continue
        for lib in (store/'lib').glob('python[0-9]*'):
            for name in approved:
                path = lib/name
                if not path.is_file():
                    continue
                data = path.read_bytes()
                component = store.name + '/' + str(path.relative_to(store))
                reasons = upstream_reasons(component, data.decode('utf-8'))
                if reasons:
                    records.append({'componentPath': component,
                        'sha256': hashlib.sha256(data).hexdigest(), 'reasons': reasons})
    Path(sys.argv[3]).write_text(json.dumps({'schemaVersion': 1, 'files': records}, indent=2) + '\n')
    print(f'Recorded {len(records)} unchanged CPython text exceptions')
    sys.exit(0)

root = Path(sys.argv[1])
# Nix store hashes are random base-32 and can spell anything; never scan them.
store_hash = re.compile(r'/nix/store/[0-9a-z]{32}-')
# Our own content: the ComputerCTRL derivation in the bundled store, plus every
# file outside the bundled store (AppRun, launchers, /usr wrappers, desktop
# entry, user units, our documentation). Third-party store components are
# upstream content: they are inventoried in licenses.json, not text-scanned.
own_component = re.compile(r'[0-9a-z]{32}-computerctrl-[^/]*(/|$)')
def is_own(relative):
    if 'nix/store/' not in relative:
        return True
    return bool(own_component.match(relative.split('nix/store/', 1)[-1]))
exception_file = root/'usr/share/doc/computerctrl/upstream-text-exceptions.json'
exceptions = {entry['componentPath']: entry for entry in json.loads(exception_file.read_text())['files']} if exception_file.exists() else {}
errors = []
keeps = 0
for directory, dirs, names in os.walk(root, followlinks=False):
    for name in dirs + names:
        candidate_rel = Path(directory, name).relative_to(root).as_posix()
        # .git and the internal app are forbidden anywhere; bytecode caches only
        # in our own component (upstream Python packages legitimately ship them).
        if name in {'.git', 'refund' + '-desk'} or (name == '__pycache__' and is_own(candidate_rel)):
            errors.append(str(Path(directory, name)) + ': forbidden path')
    for name in names:
        path = Path(directory, name)
        if path.is_symlink():
            # Validate in-bundle /nix/store links against the extracted store,
            # never against the builder's populated host /nix/store.
            target = os.readlink(path)
            if target.startswith('/nix/store/'):
                candidate = root / target.lstrip('/')
                # System packages nest their AppDir below opt/computerctrl.
                if not candidate.exists():
                    candidate = root / 'opt/computerctrl/AppDir' / target.lstrip('/')
                if not candidate.exists() and not candidate.is_symlink():
                    errors.append(str(path) + ': missing bundled symlink target ' + target)
            continue
        if not path.is_file():
            continue
        if not is_own(path.relative_to(root).as_posix()):
            continue
        data = path.read_bytes()
        # Match git grep / grep -I's text policy: random binary bytes are not
        # project text. All text files, including third-party notices, are checked.
        if b'\0' in data:
            continue
        text = data.decode('utf-8', errors='replace')
        for contact in contacts:
            text = text.replace(contact, '')
        text = store_hash.sub('/nix/store/', text)
        match = forbidden.search(text)
        if match:
            relative = path.relative_to(root).as_posix()
            component = relative.split('nix/store/', 1)[-1] if 'nix/store/' in relative else ''
            record = exceptions.get(component)
            reasons = upstream_reasons(component, text)
            if record and reasons and record['reasons'] == reasons and record['sha256'] == hashlib.sha256(data).hexdigest():
                keeps += 1
            else:
                errors.append(str(path) + ': forbidden text ' + match.group(0))
if errors:
    print('\n'.join(errors), file=sys.stderr)
    sys.exit(1)
print(f'Payload audit passed ({keeps} justified upstream files): {root}')
