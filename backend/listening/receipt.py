"""One in-memory queue receipt per room. Never store login, search or room IDs."""
from dataclasses import dataclass
import time


@dataclass
class EnqueueReceipt:
    song: str
    title: str
    artist: str
    by: str
    state: str = 'checking'
    reason: str = ''
    observed: bool = False
    first_seen: float | None = None

    def observe(self, track):
        if not track.queue:
            self.first_seen = None
        elif self.song not in track.ids:
            self.first_seen = None
            if self.observed:
                self.state = 'missing'
        else:
            self.observed = True
            # A later appearance alone cannot be attributed to our write.
            if self.state in ('missing', 'unconfirmed'):
                self.state = 'present'

    def stable(self, track, version, expected):
        seen = track.queue and track.queue['version']
        if seen is None or seen < version or track.ids != expected:
            self.first_seen = None
            return False
        now = time.monotonic()
        if self.first_seen is None:
            self.first_seen = now
        return now - self.first_seen >= 1

    def finish(self, reason):
        if self.state != 'confirmed':
            self.reason = reason
            if self.state == 'checking':
                self.state = 'present' if self.observed else 'unconfirmed'

    def public(self, track, fresh=True):
        known = bool(fresh and track.fresh() and track.queue)
        position = track.ids.index(self.song)+1 if known and self.song in track.ids else None
        state = self.state
        if not known and state in ('confirmed', 'missing', 'present'):
            state = 'unconfirmed'
        return dict(song=self.song, title=self.title, artist=self.artist, by=self.by,
                    state=state, confirmed=state=='confirmed' and position is not None,
                    present=bool(position) if known else None, position=position,
                    page=(position-1)//20+1 if position else None,
                    reason=self.reason if state in ('unconfirmed', 'not_sent') else '')
