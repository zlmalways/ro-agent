"""Runtime background loop resilience: dependency retry, DB recovery, and exhaustion."""
import asyncio

import pytest

from robot_agent.domain.models import DependencyUnavailable
from robot_agent.runtime import Runtime


class OwnerFixture:
    def __init__(self):
        self.disabled = False
        self.closed = False

    async def acquire(self):
        return True

    async def healthy(self):
        return not self.disabled

    def _disable(self):
        self.disabled = True

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_runtime_retries_scanning_after_dependency_failure():
    second_pass = asyncio.Event()

    class ServiceFixture:
        calls = 0

        def raise_background_error(self):
            pass

        async def recover(self, deployment_id):
            pass

        async def close_work(self):
            pass

        async def expire_commands(self, deployment_id):
            pass

        async def schedule_and_dispatch(self, deployment_id):
            self.calls += 1
            if self.calls == 1:
                raise DependencyUnavailable("test resources temporarily unavailable")
            second_pass.set()

    service = ServiceFixture()
    owner = OwnerFixture()
    runtime = Runtime(owner=owner, service=service, deployment_id="test", scan_interval=0.01)
    await runtime.start()
    try:
        await asyncio.wait_for(second_pass.wait(), 1)
        assert service.calls >= 2
    finally:
        await runtime.close()
    assert owner.closed


@pytest.mark.asyncio
async def test_runtime_recovers_after_database_connection_probe_succeeds():
    recovered = asyncio.Event()

    class StoreFixture:
        write_available = False
        probes = 0

        async def probe_connection(self):
            self.probes += 1
            self.write_available = True
            return True

    class ServiceFixture:
        def __init__(self):
            self.store = StoreFixture()
            self.calls = 0

        def raise_background_error(self):
            pass

        async def recover(self, deployment_id):
            pass

        async def close_work(self):
            pass

        async def expire_commands(self, deployment_id):
            pass

        async def schedule_and_dispatch(self, deployment_id):
            self.calls += 1
            if self.calls == 1:
                raise ConnectionError("database connection lost")
            recovered.set()

    service = ServiceFixture()
    owner = OwnerFixture()
    runtime = Runtime(owner=owner, service=service, deployment_id="test", scan_interval=0.005,
                      db_probe_interval=0.005, db_probe_attempts=5)
    await runtime.start()
    try:
        await asyncio.wait_for(recovered.wait(), 1)
        assert service.store.probes == 1
        assert await owner.healthy()
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_runtime_disables_owner_after_five_database_probe_failures():
    exhausted = asyncio.Event()

    class StoreFixture:
        write_available = False
        probes = 0

        async def probe_connection(self):
            self.probes += 1
            if self.probes >= 5:
                exhausted.set()
            return False

    class ServiceFixture:
        def __init__(self):
            self.store = StoreFixture()

        def raise_background_error(self):
            pass

        async def recover(self, deployment_id):
            pass

        async def close_work(self):
            pass

        async def expire_commands(self, deployment_id):
            pass

        async def schedule_and_dispatch(self, deployment_id):
            raise ConnectionError("database connection lost")

    owner = OwnerFixture()
    service = ServiceFixture()
    runtime = Runtime(owner=owner, service=service, deployment_id="test", scan_interval=0.005,
                      db_probe_interval=0.005, db_probe_attempts=5)
    await runtime.start()
    try:
        await asyncio.wait_for(exhausted.wait(), 1)
        await asyncio.sleep(0.05)
        assert service.store.probes == 5
        assert not await owner.healthy()
    finally:
        await runtime.close()
    assert owner.closed
