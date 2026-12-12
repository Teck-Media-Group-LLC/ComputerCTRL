"""Private local settings, per-app permissions, and redacted audit log.

Stored under $XDG_STATE_HOME/computerctrl (or COMPUTERCTRL_STATE_DIR) with 0700
directories and atomic 0600 files so secrets and policy stay private to this
Unix user.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import time

DEFAULT_BLOCKED_APPS = (
    '1password',
    'bitwarden',
    'keepassxc',
    'gnome-keyring',
    'seahorse',
)

DEFAULT_SETTINGS = {
    'schemaVersion': 1,
    'allowAnyApplication': True,
    'approvedApplications': [],
    'blockedApplications': list(DEFAULT_BLOCKED_APPS),
    'inputStyle': 'robot',
    'hudEnabled': False,
    'screenGlow': 'active',
    'waylandInputMode': 'auto',
    'defaultLeaseTtl': 60,
    'auditLogEnabled': True,
    'uiTheme': 'light',
    'uiAccent': 'tiffany',
}

SENSITIVE_VERBS = frozenset({'type', 'paste', 'fill'})
MAX_AUDIT_ENTRIES = 500
MAX_PENDING_APPROVALS = 32


def state_dir() -> Path:
    override = os.environ.get('COMPUTERCTRL_STATE_DIR')
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get('XDG_STATE_HOME')
    if xdg:
        return Path(xdg).expanduser() / 'computerctrl'
    return Path.home() / '.local' / 'state' / 'computerctrl'


def settings_path() -> Path:
    return state_dir() / 'settings.json'


def pending_approvals_path() -> Path:
    return state_dir() / 'pending_approvals.json'


def audit_log_path() -> Path:
    return state_dir() / 'audit.jsonl'


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.chmod(0o700)
    except OSError:
        pass


def _atomic_write_text(path: Path, text: str) -> None:
    _ensure_private_dir(path.parent)
    tmp = path.with_name(f'.{path.name}.{secrets.token_hex(6)}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(text)
        tmp.replace(path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def normalize_app_name(value: str | None) -> str:
    if not isinstance(value, str):
        return ''
    return ' '.join(value.strip().split())[:128]


def _normalize_app_list(values) -> list[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    seen: dict[str, str] = {}
    for item in values:
        cleaned = normalize_app_name(item)
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key not in seen:
            seen[key] = cleaned
        if len(seen) >= 256:
            break
    return sorted(seen.values(), key=str.casefold)


def validate_settings(raw: dict | None) -> dict:
    merged = dict(DEFAULT_SETTINGS)
    if isinstance(raw, dict):
        if isinstance(raw.get('allowAnyApplication'), bool):
            merged['allowAnyApplication'] = raw['allowAnyApplication']
        if 'approvedApplications' in raw:
            merged['approvedApplications'] = _normalize_app_list(raw.get('approvedApplications'))
        if 'blockedApplications' in raw:
            merged['blockedApplications'] = _normalize_app_list(raw.get('blockedApplications'))
        style = raw.get('inputStyle')
        if style in ('robot', 'human'):
            merged['inputStyle'] = style
        if isinstance(raw.get('hudEnabled'), bool):
            merged['hudEnabled'] = raw['hudEnabled']
        if raw.get('screenGlow') in ('active', 'always', 'static', 'off'):
            merged['screenGlow'] = raw['screenGlow']
        mode = raw.get('waylandInputMode')
        if mode in ('auto', 'portal', 'wlroots'):
            merged['waylandInputMode'] = mode
        ttl = raw.get('defaultLeaseTtl')
        if isinstance(ttl, (int, float)) and not isinstance(ttl, bool):
            merged['defaultLeaseTtl'] = max(5, min(300, int(round(ttl))))
        if isinstance(raw.get('auditLogEnabled'), bool):
            merged['auditLogEnabled'] = raw['auditLogEnabled']
        if raw.get('uiTheme') in ('light', 'dark'):
            merged['uiTheme'] = raw['uiTheme']
        if raw.get('uiAccent') in ('tiffany', 'periwinkle', 'sage', 'ink'):
            merged['uiAccent'] = raw['uiAccent']
    merged['schemaVersion'] = 1
    return merged


def load_settings() -> dict:
    path = settings_path()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return validate_settings(None)
    return validate_settings(data)


def save_settings(settings: dict) -> dict:
    validated = validate_settings(settings)
    _atomic_write_text(settings_path(), json.dumps(validated, indent=2, sort_keys=True) + '\n')
    return validated


def update_settings(patch: dict) -> dict:
    if not isinstance(patch, dict):
        raise ValueError('Settings update must be a JSON object')
    current = load_settings()
    current.update(patch)
    return save_settings(current)


def _matches_rule(candidate: str, rules: list[str], *, substring: bool) -> str | None:
    if not candidate:
        return None
    low = candidate.casefold()
    for rule in rules:
        rule_low = rule.casefold()
        if low == rule_low:
            return rule
        if substring and rule_low in low:
            return rule
    return None


def check_app_permission(
    app_name: str | None,
    window_title: str | None = None,
    settings: dict | None = None,
) -> dict:
    """Evaluate whether agent input may target the active application."""
    cfg = validate_settings(settings) if settings is not None else load_settings()
    app_clean = normalize_app_name(app_name)
    title_clean = normalize_app_name(window_title)
    display = app_clean or title_clean

    blocked = cfg['blockedApplications']
    blocked_match = _matches_rule(app_clean, blocked, substring=True) or _matches_rule(
        title_clean, blocked, substring=True
    )
    if blocked_match:
        return {
            'allowed': False,
            'code': 'app_blocked',
            'app': display or blocked_match,
            'rule': blocked_match,
            'message': (
                f'Application "{display or blocked_match}" is protected in ComputerCtrl '
                'Settings; desktop input was blocked.'
            ),
        }

    if cfg['allowAnyApplication']:
        return {'allowed': True, 'app': display, 'reason': 'allow_any'}

    if not display:
        return {
            'allowed': False,
            'code': 'app_unknown',
            'app': '',
            'message': (
                'Per-app approval is enabled, but the active application could not be '
                'identified via accessibility. Enable Accessibility or allow any app in '
                'ComputerCtrl Settings.'
            ),
        }

    approved = cfg['approvedApplications']
    approved_match = _matches_rule(app_clean, approved, substring=False) or _matches_rule(
        title_clean, approved, substring=False
    )
    if approved_match:
        return {'allowed': True, 'app': display, 'rule': approved_match, 'reason': 'approved'}

    return {
        'allowed': False,
        'code': 'app_not_approved',
        'app': display,
        'message': (
            f'Application "{display}" is not approved for agent control. '
            'Open ComputerCtrl (computerctrl-app) to approve it.'
        ),
    }


def list_pending_approvals() -> list[dict]:
    path = pending_approvals_path()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [entry for entry in data if isinstance(entry, dict) and entry.get('app')]


def record_pending_approval(app_name: str, window_title: str = '', session: str = '') -> dict | None:
    app_clean = normalize_app_name(app_name)
    if not app_clean:
        return None
    now_ms = int(time.time() * 1000)
    entries = [e for e in list_pending_approvals() if e.get('app', '').casefold() != app_clean.casefold()]
    entry = {
        'app': app_clean,
        'window': normalize_app_name(window_title),
        'session': str(session or '')[:128],
        'requestedAtMs': now_ms,
    }
    entries.insert(0, entry)
    entries = entries[:MAX_PENDING_APPROVALS]
    _atomic_write_text(pending_approvals_path(), json.dumps(entries, indent=2) + '\n')
    return entry


def dismiss_pending_approval(app_name: str) -> list[dict]:
    target = normalize_app_name(app_name).casefold()
    entries = [e for e in list_pending_approvals() if e.get('app', '').casefold() != target]
    _atomic_write_text(pending_approvals_path(), json.dumps(entries, indent=2) + '\n')
    return entries


def approve_application(app_name: str) -> dict:
    cleaned = normalize_app_name(app_name)
    if not cleaned:
        raise ValueError('Application name must not be empty')
    cfg = load_settings()
    approved = list(cfg['approvedApplications'])
    if not any(item.casefold() == cleaned.casefold() for item in approved):
        approved.append(cleaned)
    blocked = [item for item in cfg['blockedApplications'] if item.casefold() != cleaned.casefold()]
    cfg['approvedApplications'] = approved
    cfg['blockedApplications'] = blocked
    saved = save_settings(cfg)
    dismiss_pending_approval(cleaned)
    return saved


def revoke_application(app_name: str) -> dict:
    target = normalize_app_name(app_name).casefold()
    cfg = load_settings()
    cfg['approvedApplications'] = [
        item for item in cfg['approvedApplications'] if item.casefold() != target
    ]
    return save_settings(cfg)


def block_application(app_name: str) -> dict:
    cleaned = normalize_app_name(app_name)
    if not cleaned:
        raise ValueError('Application name must not be empty')
    cfg = load_settings()
    blocked = list(cfg['blockedApplications'])
    if not any(item.casefold() == cleaned.casefold() for item in blocked):
        blocked.append(cleaned)
    approved = [item for item in cfg['approvedApplications'] if item.casefold() != cleaned.casefold()]
    cfg['blockedApplications'] = blocked
    cfg['approvedApplications'] = approved
    saved = save_settings(cfg)
    dismiss_pending_approval(cleaned)
    return saved


def unblock_application(app_name: str) -> dict:
    target = normalize_app_name(app_name).casefold()
    cfg = load_settings()
    cfg['blockedApplications'] = [
        item for item in cfg['blockedApplications'] if item.casefold() != target
    ]
    return save_settings(cfg)


def clear_approved_applications() -> dict:
    cfg = load_settings()
    cfg['approvedApplications'] = []
    return save_settings(cfg)


def sanitize_audit_args(verb: str, args: list | tuple | None) -> str:
    if not args:
        return ''
    if verb in SENSITIVE_VERBS:
        length = len(str(args[0])) if args else 0
        return f'<{length} chars redacted>'
    joined = ' '.join(str(a) for a in args[:6])
    return joined[:160]


def record_audit(
    verb: str,
    *,
    session: str = '',
    ok: bool = True,
    app: str = '',
    args: list | tuple | None = None,
    error: str | None = None,
) -> None:
    cfg = load_settings()
    if not cfg.get('auditLogEnabled', True):
        return
    entry = {
        'ts': int(time.time() * 1000),
        'verb': str(verb)[:64],
        'session': str(session or '')[:128],
        'app': normalize_app_name(app),
        'summary': sanitize_audit_args(verb, args),
        'ok': bool(ok),
    }
    if error:
        err_text = str(error)
        if verb in SENSITIVE_VERBS:
            err_text = 'Input failed [redacted]'
        entry['error'] = err_text[:240]
    path = audit_log_path()
    _ensure_private_dir(path.parent)
    existing: list[str] = []
    try:
        if path.exists():
            existing = path.read_text(encoding='utf-8').splitlines()
    except OSError:
        existing = []
    existing.append(json.dumps(entry, separators=(',', ':')))
    if len(existing) > MAX_AUDIT_ENTRIES:
        existing = existing[-MAX_AUDIT_ENTRIES:]
    _atomic_write_text(path, '\n'.join(existing) + '\n')


def read_audit(limit: int = 100) -> list[dict]:
    path = audit_log_path()
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except OSError:
        return []
    items: list[dict] = []
    for line in reversed(lines[-max(1, min(limit, MAX_AUDIT_ENTRIES)):]):
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                items.append(obj)
        except ValueError:
            continue
    return items


def clear_audit() -> None:
    try:
        audit_log_path().unlink(missing_ok=True)
    except OSError:
        pass
