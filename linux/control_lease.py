"""Single-broker, fenced control ownership, separate from OS screen permission.

This coordinates trusted clients of one Unix user; it is not a security
boundary against another program with that user's filesystem access.
"""
import hmac
import secrets
import time


def elapsed_clock():
    return time.clock_gettime(time.CLOCK_BOOTTIME) if hasattr(time,'CLOCK_BOOTTIME') else time.monotonic()


class ControlError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class ControlLease:
    def __init__(self, now=elapsed_clock, cancelled=lambda lease_id: False):
        self.now, self.cancelled = now, cancelled
        self.epoch = secrets.token_hex(16)
        self.owner = None
        self.last_reason = None

    def _expire(self):
        if self.owner is not None:
            if self.cancelled(self.owner['leaseId']):
                self.revoke('released')
            elif self.now() >= self.owner['deadline']:
                self.revoke('expired')

    def _matches(self, session, token):
        return bool(self.owner and session == self.owner['session'] and isinstance(token,str)
                    and hmac.compare_digest(token,self.owner['token']))

    def status(self, session=None, token=None):
        self._expire()
        owner = None
        if self.owner:
            owner = {k:self.owner[k] for k in ('session','label','leaseId')}
            owner['expiresInMs'] = max(0,int((self.owner['deadline']-self.now())*1000))
        return {'supported':True,'epoch':self.epoch,'owner':owner,
                'heldByCaller':self._matches(session,token),'lastReason':self.last_reason}

    def claim(self, session, token=None, label=None, ttl=60):
        if not isinstance(session,str) or not 1 <= len(session) <= 128:
            raise ControlError('invalid_client','A bounded, nonempty agent session ID is required')
        ttl = float(ttl)
        if not 5 <= ttl <= 300:
            raise ControlError('invalid_ttl','Lease duration must be 5–300 seconds')
        self._expire()
        if self.owner:
            if not self._matches(session,token):
                raise ControlError('control_busy','Another lease owns desktop control; it must release or expire first')
        else:
            self.owner={'session':session,'label':str(label or session)[:128],
                        'token':secrets.token_hex(32),'leaseId':secrets.token_hex(16)}
        self.owner.update(ttl=ttl,deadline=self.now()+ttl)
        self.last_reason = None
        return {**self.status(session,self.owner['token']),'leaseToken':self.owner['token']}

    def require(self, session, token, renew=True):
        self._expire()
        if not self._matches(session,token):
            raise ControlError('control_required' if self.owner is None else 'control_busy',
                               'Claim desktop control with a fresh lease before sending input')
        if renew:
            self.owner['deadline']=self.now()+self.owner['ttl']
        return self.status(session,token)

    def release(self, session, token):
        self._expire()
        if self.owner is None:
            return {'released':False,**self.status()}
        self.require(session,token,renew=False)
        self.revoke('released')
        return {'released':True,**self.status()}

    def revoke(self, reason):
        self.owner=None
        self.last_reason=reason
