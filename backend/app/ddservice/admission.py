"""Upload-step leases; task execution is controlled separately by Workflow."""
import time


class Admission:
    def __init__(self, lease_seconds=300, clock=time.monotonic):
        self.lease_seconds = lease_seconds
        self.clock = clock
        self.owner = None
        self.expires = 0
        self.activities = {}
        self.uploading = set()

    def _expire(self):
        now = self.clock()
        if self.owner and self.owner not in self.uploading and now >= self.expires:
            self.owner = None
        self.activities = {token: expiry for token, expiry in self.activities.items()
                           if token in self.uploading or now < expiry}

    def acquire(self, token, busy=False, eligible=False):
        self._expire()
        if not token:
            return None
        if eligible:
            self.activities[token] = self.clock() + self.lease_seconds
            return token
        if token == self.owner:
            self.expires = self.clock() + self.lease_seconds
            return token
        if self.owner or busy or any(other != token for other in self.activities):
            return None
        self.owner = token
        self.expires = self.clock() + self.lease_seconds
        return token

    def heartbeat(self, token):
        self._expire()
        if self.owner == token:
            self.expires = self.clock() + self.lease_seconds
            return True
        if token in self.activities:
            self.activities[token] = self.clock() + self.lease_seconds
            return True
        return False

    def begin(self, token, eligible=False):
        self._expire()
        if not token or token in self.uploading:
            return False
        if self.owner != token and not (eligible and token in self.activities):
            return False
        self.uploading.add(token)
        return True

    def end(self, token, submitted=False):
        self.uploading.discard(token)
        if submitted:
            self.release(token)
        else:
            self.heartbeat(token)

    def release(self, token):
        if token in self.uploading:
            return
        if token == self.owner:
            self.owner = None
        self.activities.pop(token, None)
