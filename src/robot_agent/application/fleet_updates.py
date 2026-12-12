"""Coalesce committed changes by customer for connected viewers."""
import asyncio
from collections import defaultdict
from contextlib import contextmanager


class ChangeSubscription:
    def __init__(self):
        self.ready = asyncio.Event()
        self.changed_ids = set()

    def notify(self, item_id):
        self.changed_ids.add(item_id)
        self.ready.set()

    def take_changes(self):
        changed, self.changed_ids = self.changed_ids, set()
        self.ready.clear()
        return changed


class CustomerUpdates:
    def __init__(self):
        self._viewers = defaultdict(set)
        self.closed = False

    def close(self):
        """Wake all viewers, including those waiting for their next heartbeat."""
        self.closed = True
        for viewers in self._viewers.values():
            for subscription in viewers:
                subscription.ready.set()

    @contextmanager
    def subscribe(self, customer_id):
        subscription = ChangeSubscription()
        viewers = self._viewers[customer_id]
        viewers.add(subscription)
        try:
            yield subscription
        finally:
            viewers.remove(subscription)
            if not viewers:
                del self._viewers[customer_id]

    def notify(self, customer_id, item_id):
        for subscription in self._viewers.get(customer_id, ()):
            subscription.notify(item_id)
