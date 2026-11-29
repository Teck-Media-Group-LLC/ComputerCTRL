"""Private per-agent lease receipts and authenticated broker transport."""
import atexit
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket


def runtime():
    if os.environ.get('COMPUTERCTRL_STATE_DIR'):
        return Path(os.environ['COMPUTERCTRL_STATE_DIR']).expanduser()
    return Path(os.environ.get('XDG_RUNTIME_DIR') or os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state')/'computerctrl'


def session_id():
    return os.environ.get('COMPUTERCTRL_SESSION_ID') or f'cli-{os.getpid()}'


def receipt_path():
    key=hashlib.sha256(session_id().encode()).hexdigest()
    return runtime()/'leases'/f'{key}.json'


def load_receipt():
    try:
        return json.loads(receipt_path().read_text())
    except (OSError,ValueError):
        return {}


def save_receipt(value):
    path=receipt_path();path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    path.parent.chmod(0o700)
    temporary=path.with_suffix('.'+secrets.token_hex(6)+'.tmp')
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'w') as out:json.dump(value,out)
    temporary.replace(path)


def envelope(args):
    receipt=load_receipt()
    return {'protocol':2,'session':session_id(),'lease':receipt.get('leaseToken'),
            'requestId':secrets.token_hex(12),'args':[str(arg) for arg in args]}


def request(args, timeout=5):
    state=Path(os.environ.get('COMPUTERCTRL_STATE_DIR') or Path(os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state')/'computerctrl')
    token=(state/'sock_token').read_text().strip()
    path=os.environ.get('COMPUTERCTRL_WL_SOCK') or str(Path(os.environ['COMPUTERCTRL_STATE_DIR'])/'wayland.sock' if os.environ.get('COMPUTERCTRL_STATE_DIR') else runtime()/'wayland.sock')
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout);connection.connect(path)
        connection.sendall((token+'\n'+json.dumps(envelope(args))).encode());connection.shutdown(socket.SHUT_WR)
        chunks=[]
        while part:=connection.recv(65536):chunks.append(part)
    response=b''.join(chunks).decode()
    if not response.startswith('ok '):raise RuntimeError(response.strip() or 'Broker closed without a response')
    result=json.loads(response[3:])
    if result.get('ok') is False:raise RuntimeError(result.get('message') or result.get('error') or 'Control request failed')
    return result


def claim(label=None, ttl=60):
    result=request(['control_claim',label or session_id(),ttl])
    receipt={'session':session_id(),'leaseToken':result['leaseToken'],'leaseId':result['owner']['leaseId'],'epoch':result['epoch']}
    save_receipt(receipt)
    if not os.environ.get('COMPUTERCTRL_SESSION_ID'):
        atexit.register(_release_at_exit)
    return {key:value for key,value in result.items() if key!='leaseToken'}


def check():
    # A one-shot local CLI command owns only its process lifetime. Named agents
    # must explicitly claim, so stale/expired work is never silently reacquired.
    if not os.environ.get('COMPUTERCTRL_SESSION_ID') and not load_receipt():
        claim('Local CLI')
    return request(['control_check'])


def cancel(lease_id):
    if not isinstance(lease_id,str) or len(lease_id)!=32 or any(c not in '0123456789abcdef' for c in lease_id):
        raise ValueError('Invalid lease ID')
    path=runtime()/'control-cancel'/lease_id
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700);path.parent.chmod(0o700)
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600);os.close(fd)


def release():
    receipt=load_receipt()
    if not receipt:return {'released':False}
    cancel(receipt['leaseId'])  # Interrupt a long command before its next event.
    try:
        result=request(['control_release'],timeout=2)
        return {**result,'releaseRequested':True}
    finally:receipt_path().unlink(missing_ok=True)


def _release_at_exit():
    try:release()
    except Exception:pass  # Cancellation marker/lease expiry still fence input.
