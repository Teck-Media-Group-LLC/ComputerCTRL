#!/usr/bin/env python3
"""Join actual nix-store -qR output to evaluated derivation meta.license."""
import json
import sys
from pathlib import Path

closure, metadata, info, output = map(Path, sys.argv[1:])
index = {}
for entry in json.loads(metadata.read_text()):
    current = index.get(entry['storePath'])
    if current is None or (not current['licenses'] and entry['licenses']):
        index[entry['storePath']] = entry
entries = []
for store_path in sorted(set(closure.read_text().splitlines())):
    if store_path in index:
        entry = dict(index[store_path])
        entry['metadataStatus'] = 'available' if entry['licenses'] else 'missing-license'
    else:
        entry = {'storePath': store_path, 'name': store_path.split('-', 1)[-1],
                 'version': None, 'licenses': [], 'metadataStatus': 'unmapped'}
    entries.append(entry)
output.write_text(json.dumps({'schemaVersion': 1,
    'build': json.loads(info.read_text()), 'closure': entries,
    'embeddedRuntime': {'bundler': 'nix-appimage',
        'license': 'MIT',
        'note': 'AppRun and type-2 runtime are MIT; static dependency licenses are separate. See buildDependencyMetadata and upstream notices.'},
    'buildDependencyMetadata': [e for e in index.values() if e['storePath'] not in {c['storePath'] for c in entries}],
}, indent=2, sort_keys=True) + '\n')
missing = [e['storePath'] for e in entries if e['metadataStatus'] != 'available']
if missing:
    print('License metadata needs review for ' + str(len(missing)) + ' store objects:', file=sys.stderr)
    print('\n'.join(missing), file=sys.stderr)
