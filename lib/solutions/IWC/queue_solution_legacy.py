from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import IntEnum

# LEGACY CODE ASSET
# RESOLVED on deploy
from solutions.IWC.task_types import TaskSubmission, TaskDispatch

class Priority(IntEnum):
    """Represents the queue ordering tiers observed in the legacy system."""
    HIGH = 1
    NORMAL = 2
    LOW = 3

@dataclass
class Provider:
    name: str
    base_url: str
    depends_on: list[str]

MAX_TIMESTAMP = datetime.max.replace(tzinfo=None)

COMPANIES_HOUSE_PROVIDER = Provider(
    name="companies_house", base_url="https://fake.companieshouse.co.uk", depends_on=[]
)


CREDIT_CHECK_PROVIDER = Provider(
    name="credit_check",
    base_url="https://fake.creditcheck.co.uk",
    depends_on=["companies_house"],
)


BANK_STATEMENTS_PROVIDER = Provider(
    name="bank_statements", base_url="https://fake.bankstatements.co.uk", depends_on=[]
)

ID_VERIFICATION_PROVIDER = Provider(
    name="id_verification", base_url="https://fake.idv.co.uk", depends_on=[]
)


REGISTERED_PROVIDERS: list[Provider] = [
    BANK_STATEMENTS_PROVIDER,
    COMPANIES_HOUSE_PROVIDER,
    CREDIT_CHECK_PROVIDER,
    ID_VERIFICATION_PROVIDER,
]

class Queue:
    """
    Class managing the task queue with the specified behaviors:
    
    1. Rule of 3: When a customer has 3+ tasks, all their tasks move to the front.
    2. Timestamp Ordering: Older timestamps are processed first when priorities are equal.
    3. Dependency Resolution: When a task is enqueued, its dependencies are automatically added to the queue.
    4. R3 Bank Statements Deprioritization: bank_statements tasks are deprioritized relative to other providers.
    """

    def __init__(self) -> None:
        """Initialize the queue."""
        self._queue = []

    def _collect_dependencies(self, task: TaskSubmission) -> list[TaskSubmission]:
        """Collect all dependencies for a given task recursively."""
        provider = next((p for p in REGISTERED_PROVIDERS if p.name == task.provider), None)
        if provider is None:
            return []

        tasks: list[TaskSubmission] = []
        for dependency in provider.depends_on:
            dependency_task = TaskSubmission(
                provider=dependency,
                user_id=task.user_id,
                timestamp=task.timestamp,
            )
            tasks.extend(self._collect_dependencies(dependency_task))
            tasks.append(dependency_task)
        return tasks

    @staticmethod
    def _priority_for_task(task: TaskSubmission) -> int:
        metadata = task.metadata
        raw_priority = metadata.get("priority", Priority.NORMAL)
        try:
            return Priority(raw_priority)
        except (TypeError, ValueError):
            return Priority.NORMAL

    @staticmethod
    def _earliest_group_timestamp_for_task(task: TaskSubmission) -> datetime:
        metadata = task.metadata
        return metadata.get("group_earliest_timestamp", MAX_TIMESTAMP)

    @staticmethod
    def _timestamp_for_task(task: TaskSubmission) -> datetime:
        timestamp = task.timestamp
        if isinstance(timestamp, datetime):
            return timestamp.replace(tzinfo=None)
        if isinstance(timestamp, str):
            return datetime.fromisoformat(timestamp).replace(tzinfo=None)
        return timestamp

    def enqueue(self, item: TaskSubmission) -> int:
        """Enqueue a task along with its dependencies, applying deduplication and updating timestamps as needed."""
        tasks = [*self._collect_dependencies(item), item]

        for task in tasks:
            metadata = task.metadata
            metadata.setdefault("priority", Priority.NORMAL)
            metadata.setdefault("group_earliest_timestamp", MAX_TIMESTAMP)
            metadata.setdefault("enqueue_time", datetime.now())

            existing = next(
                (t for t in self._queue if t.user_id == task.user_id and t.provider == task.provider),
                None,
            )
            if existing is not None:
                if self._timestamp_for_task(task) < self._timestamp_for_task(existing):
                    existing.timestamp = task.timestamp
            else:
                self._queue.append(task)

        return self.size

    def dequeue(self) -> TaskDispatch | None:
        """Dequeue the next task based on the specified ordering rules."""
        if self.size == 0:
            return None

        user_ids = {task.user_id for task in self._queue}
        task_count = {}
        priority_timestamps = {}
        for user_id in user_ids:
            user_tasks = [t for t in self._queue if t.user_id == user_id]
            earliest_timestamp = sorted(user_tasks, key=lambda t: t.timestamp)[0].timestamp
            priority_timestamps[user_id] = earliest_timestamp
            task_count[user_id] = len(user_tasks)

        for task in self._queue:
            metadata = task.metadata
            current_earliest = metadata.get("group_earliest_timestamp", MAX_TIMESTAMP)
            raw_priority = metadata.get("priority")
            try:
                priority_level = Priority(raw_priority)
            except (TypeError, ValueError):
                priority_level = None

            if priority_level is None or priority_level in (Priority.NORMAL, Priority.LOW):
                metadata["group_earliest_timestamp"] = MAX_TIMESTAMP
                if task_count[task.user_id] >= 3:
                    metadata["group_earliest_timestamp"] = priority_timestamps[task.user_id]
                    metadata["priority"] = Priority.HIGH
                elif task.provider == "bank_statements":
                    metadata["priority"] = Priority.LOW
                else:
                    metadata["priority"] = Priority.NORMAL
            else:
                metadata["group_earliest_timestamp"] = current_earliest
                metadata["priority"] = priority_level
            
            # R5: Promote aged bank_statements tasks (>= 5 min) from LOW to NORMAL
            if (
                task.provider == "bank_statements"
                and metadata.get("priority") == Priority.LOW
            ):
                enqueue_time = metadata.get("enqueue_time")
                if enqueue_time:
                    age_seconds = (datetime.now() - enqueue_time).total_seconds()
                    if age_seconds >= 300:  # 5 minutes = 300 seconds
                        metadata["priority"] = Priority.NORMAL

        self._queue.sort(
            key=lambda i: (
                # R5: Promoted bank_statements tasks sort by timestamp without being bound to Rule of 3 groups
                not (i.provider == "bank_statements" and self._priority_for_task(i) != Priority.LOW),
                self._priority_for_task(i),
                self._earliest_group_timestamp_for_task(i),
                # R3: bank_statements at LOW priority are deprioritized;
                # promoted bank_statements (at NORMAL/HIGH) are not deprioritized by this factor
                i.provider == "bank_statements" and self._priority_for_task(i) == Priority.LOW,
                self._timestamp_for_task(i),
            )
        )

        task = self._queue.pop(0)
        return TaskDispatch(
            provider=task.provider,
            user_id=task.user_id,
        )

    @property
    def size(self) -> int:
        """Return the current size of the queue."""
        return len(self._queue)

    @property
    def age(self) -> int:
        """Return the time gap in seconds between the oldest and newest task timestamps, or 0 if the queue is empty."""
        if not self._queue:
            return 0
        timestamps = [self._timestamp_for_task(t) for t in self._queue]
        return int((max(timestamps) - min(timestamps)).total_seconds())

    def purge(self) -> bool:
        """Permanently clear all tasks from the queue."""
        self._queue.clear()
        return True

"""
===================================================================================================

The following code is only to visualise the final usecase.
No changes are needed past this point.

To test the correct behaviour of the queue system, import the `Queue` class directly in your tests.

===================================================================================================

```python
import asyncio
import logging
from fastapi import FastAPI
from contextlib import asynccontextmanager

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(queue_worker())
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        logger.info("Queue worker cancelled on shutdown.")


app = FastAPI(lifespan=lifespan)
queue = Queue()


@app.get("/")
def read_root():
    return {
        "registered_providers": [
            {"name": p.name, "base_url": p.base_url} for p in registered_providers
        ]
    }


class DataRequest(BaseModel):
    user_id: int
    providers: list[str]


@app.post("/fetch_customer_data")
def fetch_customer_data(data: DataRequest):
    provider_names = [p.name for p in registered_providers]

    for provider in data.providers:
        if provider not in provider_names:
            logger.warning(f"Provider {provider} doesn't exists. Skipping")
            continue

        queue.enqueue(
            TaskSubmission(
                provider=provider,
                user_id=data.user_id,
                timestamp=datetime.now(),
            )
        )

    return {"status": f"{len(data.providers)} Task(s) added to queue"}


async def queue_worker():
    while True:
        if queue.size == 0:
            await asyncio.sleep(1)
            continue

        task = queue.dequeue()
        if not task:
            continue

        logger.info(f"Processing task: {task}")
        await asyncio.sleep(2)
        logger.info(f"Finished task: {task}")
```
"""

### Test code for current behaviours using pytest
import pytest


class TestQueueRuleOf3:
    """Tests for the Rule of 3: When a customer has 3+ tasks, all their tasks move to front."""

    def test_rule_of_3_triggers_at_third_task(self):
        """Verify that Rule of 3 activates exactly when a user reaches 3 tasks."""
        queue = Queue()
        
        # User 1 enqueues tasks
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:00:00'))
        
        # User 2 enqueues a task (should be first out since no Rule of 3 yet)
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=2, timestamp='2025-10-20 12:00:00'))
        
        # User 1 enqueues 3rd task (Rule of 3 triggers)
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00'))
        
        # All of User 1's tasks should come out first despite being enqueued last
        assert queue.dequeue().user_id == 1
        assert queue.dequeue().user_id == 1
        assert queue.dequeue().user_id == 1
        assert queue.dequeue().user_id == 2

    def test_rule_of_3_example_from_requirements(self):
        """Test the exact example from IWC_R1.txt Example #1."""
        queue = Queue()
        
        assert queue.enqueue(TaskSubmission(provider="companies_house", user_id=1, timestamp='2025-10-20 12:00:00')) == 1
        assert queue.enqueue(TaskSubmission(provider="bank_statements", user_id=2, timestamp='2025-10-20 12:00:00')) == 2
        assert queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:00:00')) == 3
        assert queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00')) == 4
        
        task1 = queue.dequeue()
        assert task1.user_id == 1 and task1.provider == "companies_house"
        task2 = queue.dequeue()
        assert task2.user_id == 1 and task2.provider == "id_verification"
        task3 = queue.dequeue()
        assert task3.user_id == 1 and task3.provider == "bank_statements"
        task4 = queue.dequeue()
        assert task4.user_id == 2 and task4.provider == "bank_statements"

    def test_multiple_users_with_rule_of_3(self):
        """Verify Rule of 3 works correctly with multiple users."""
        queue = Queue()
        
        # User 1 enqueues 3 tasks
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:00:00'))
        
        # User 2 enqueues credit_check, which auto-adds companies_house as a dependency (2 tasks total, no Rule of 3)
        queue.enqueue(TaskSubmission(provider="credit_check", user_id=2, timestamp='2025-10-20 11:00:00'))
        
        # All of User 1's tasks should come out first
        for _ in range(3):
            assert queue.dequeue().user_id == 1
        assert queue.dequeue().user_id == 2


class TestQueueRuleOf3Boundaries:
    """Boundary tests for the Rule of 3 threshold."""

    def test_rule_of_3_does_not_trigger_with_two_tasks(self):
        """Verify Rule of 3 does NOT activate when a user has fewer than 3 tasks."""
        queue = Queue()

        # User 2 has a non-bank task with an older timestamp — NORMAL priority
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=2, timestamp='2025-10-20 11:00:00'))

        # User 1 has 2 tasks (below the threshold) with a newer timestamp
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:00:00'))

        # User 2's older NORMAL timestamp wins; Rule of 3 must not fire for user 1
        assert queue.dequeue().user_id == 2

    def test_rule_of_3_tie_broken_by_group_earliest_timestamp(self):
        """Verify two users both with 3+ tasks are ordered by their group's earliest timestamp."""
        queue = Queue()

        # User 2 submits 3 tasks with an earlier timestamp
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=2, timestamp='2025-10-20 11:00:00'))
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=2, timestamp='2025-10-20 11:00:00'))
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=2, timestamp='2025-10-20 11:00:00'))

        # User 1 submits 3 tasks with a later timestamp
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=1, timestamp='2025-10-20 12:00:00'))

        # Both trigger Rule of 3; user 2's earlier group timestamp should take priority
        for _ in range(3):
            assert queue.dequeue().user_id == 2
        for _ in range(3):
            assert queue.dequeue().user_id == 1


class TestQueueTimestampOrdering:
    """Tests for timestamp ordering: Older timestamps processed first when priorities are equal."""

    def test_timestamp_ordering_example_from_requirements(self):
        """Test the exact example from IWC_R1.txt Example #2."""
        queue = Queue()
        
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:05:00'))
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=2, timestamp='2025-10-20 12:00:00'))
        
        # User 2 has older timestamp, should come out first
        task1 = queue.dequeue()
        assert task1.user_id == 2
        task2 = queue.dequeue()
        assert task2.user_id == 1

    def test_timestamp_ordering_with_multiple_users(self):
        """Verify tasks are ordered by timestamp across different users."""
        queue = Queue()
        
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:10:00'))
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=2, timestamp='2025-10-20 12:02:00'))
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=3, timestamp='2025-10-20 12:05:00'))
        
        # Should come out in timestamp order: user 2, user 3, user 1
        assert queue.dequeue().user_id == 2
        assert queue.dequeue().user_id == 3
        assert queue.dequeue().user_id == 1

    def test_timestamp_ordering_within_same_user(self):
        """Verify timestamp ordering works when same user has multiple tasks.

        With 3 tasks the Rule of 3 fires (all HIGH). Under R3, bank_statements sorts
        last within the HIGH group regardless of its individual timestamp.
        """
        queue = Queue()

        queue.enqueue(TaskSubmission(provider="companies_house", user_id=1, timestamp='2025-10-20 12:10:00'))
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:05:00'))
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:08:00'))

        # Non-bank tasks come first in timestamp order; bank_statements is last within the HIGH group
        assert queue.dequeue().provider == "id_verification"
        assert queue.dequeue().provider == "companies_house"
        assert queue.dequeue().provider == "bank_statements"


class TestQueueDependencyResolution:
    """Tests for dependency resolution: Dependencies are added when task is enqueued."""

    def test_dependency_resolution_example_from_requirements(self):
        """Test the exact example from IWC_R1.txt Example #3."""
        queue = Queue()
        
        # credit_check depends on companies_house
        size = queue.enqueue(TaskSubmission(provider="credit_check", user_id=1, timestamp='2025-10-20 12:00:00'))
        
        # Both the dependency and the task should be in queue
        assert size == 2
        
        # Dependency should come out first
        task1 = queue.dequeue()
        assert task1.provider == "companies_house"
        task2 = queue.dequeue()
        assert task2.provider == "credit_check"

    def test_unknown_provider_enqueues_without_dependencies(self):
        """Verify an unknown provider is still enqueued even though no dependencies can be resolved."""
        queue = Queue()

        size = queue.enqueue(TaskSubmission(provider="unknown_provider", user_id=1, timestamp='2025-10-20 12:00:00'))

        assert size == 1
        task = queue.dequeue()
        assert task.provider == "unknown_provider"

    def test_dependency_chain_bank_statements_and_id_verification(self):
        """Verify providers without dependencies can be enqueued directly."""
        queue = Queue()
        
        # bank_statements has no dependencies
        size = queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00'))
        assert size == 1
        
        # id_verification has no dependencies
        size = queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:00:00'))
        assert size == 2


class TestQueueIntegration:
    """Integration tests combining multiple queue behaviors."""

    def test_rule_of_3_overrides_timestamp_ordering(self):
        """Verify Rule of 3 takes precedence over timestamp ordering."""
        queue = Queue()
        
        # User 2 with very old timestamp
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=2, timestamp='2025-01-01 00:00:00'))
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=2, timestamp='2025-01-01 00:00:00'))

        # User 1 with newer timestamp, but triggers Rule of 3
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=1, timestamp='2025-10-20 12:00:00'))
        
        # User 1 should be processed first despite newer timestamp (Rule of 3)
        for _ in range(3):
            assert queue.dequeue().user_id == 1
        
        for _ in range(2):
            assert queue.dequeue().user_id == 2

    def test_queue_size_reflects_dependencies(self):
        """Verify queue size includes dependency tasks."""
        queue = Queue()
        
        # credit_check has 1 dependency (companies_house)
        size1 = queue.enqueue(TaskSubmission(provider="credit_check", user_id=1, timestamp='2025-10-20 12:00:00'))
        assert size1 == 2
        
        # bank_statements has no dependencies
        size2 = queue.enqueue(TaskSubmission(provider="bank_statements", user_id=2, timestamp='2025-10-20 12:00:00'))
        assert size2 == 3

    def test_empty_queue_returns_none(self):
        """Verify dequeue returns None for empty queue."""
        queue = Queue()
        assert queue.dequeue() is None

    def test_purge_clears_queue(self):
        """Verify purge empties the queue."""
        queue = Queue()
        
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="credit_check", user_id=2, timestamp='2025-10-20 12:00:00'))
        
        assert queue.size == 3  # credit_check + dependency + bank_statements
        
        result = queue.purge()
        assert result is True
        assert queue.size == 0
        assert queue.dequeue() is None

    def test_datetime_and_string_timestamp_formats(self):
        """Verify queue handles both datetime and string timestamp formats."""
        queue = Queue()

        # String timestamp
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:05:00'))

        # Datetime object
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=2, timestamp=datetime.fromisoformat('2025-10-20 12:00:00')))

        # User 2 (older timestamp) should come out first
        assert queue.dequeue().user_id == 2
        assert queue.dequeue().user_id == 1

    def test_age_returns_zero_for_empty_queue(self):
        """Verify age() always returns 0 as documented."""
        queue = Queue()
        assert queue.age == 0
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00'))
        assert queue.age == 0

    @pytest.mark.parametrize("timestamps, expected_age", [
        (['2025-10-20 12:00:00', '2025-10-20 12:05:00'], 300),
        (['2025-10-20 12:00:00', '2025-10-20 12:10:00'], 600),
        (['2025-10-20 12:00:00', '2025-10-20 12:00:00'], 0),
    ])
    def test_age_returns_difference_between_oldest_and_newest_timestamps(self, timestamps, expected_age):
        """Verify age() returns the difference between the oldest and newest task timestamps."""
        queue = Queue()
        for i, ts in enumerate(timestamps):
            queue.enqueue(TaskSubmission(provider="bank_statements", user_id=i+1, timestamp=ts))
        assert queue.age == expected_age


class TestQueueDeduplication:
    """Tests for R2 deduplication: each (user_id, provider) pair may appear at most once."""

    def test_dedup_example_from_requirements(self):
        """Test the exact example from IWC_R2.txt."""
        queue = Queue()

        assert queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00')) == 1
        assert queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:05:00')) == 1
        assert queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:05:00')) == 2

        # Under R3 id_verification (NORMAL) comes before bank_statements (LOW) for user 1
        task1 = queue.dequeue()
        assert task1.user_id == 1 and task1.provider == "id_verification"
        task2 = queue.dequeue()
        assert task2.user_id == 1 and task2.provider == "bank_statements"

    def test_dedup_drops_later_timestamp(self):
        """Verify a duplicate with a later timestamp is silently dropped."""
        queue = Queue()

        assert queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00')) == 1
        assert queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:05:00')) == 1

    def test_dedup_earlier_timestamp_replaces_existing(self):
        """Verify a duplicate with an earlier timestamp updates the queued task and affects ordering."""
        queue = Queue()

        # User 1 queued at 12:05, user 2 at 12:03 — user 2 would normally dequeue first
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:05:00'))
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=2, timestamp='2025-10-20 12:03:00'))

        # Re-enqueue user 1 with 12:00 — earlier, replaces in-place; size unchanged
        assert queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00')) == 2

        # User 1 now has the earliest timestamp and should dequeue first
        assert queue.dequeue().user_id == 1
        assert queue.dequeue().user_id == 2

    def test_dedup_equal_timestamp_keeps_existing(self):
        """Verify an exact duplicate (same timestamp) is dropped and size is unchanged."""
        queue = Queue()

        assert queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00')) == 1
        assert queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00')) == 1

    def test_dedup_different_users_same_provider_not_deduplicated(self):
        """Verify same provider for different users are treated as distinct tasks."""
        queue = Queue()

        assert queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00')) == 1
        assert queue.enqueue(TaskSubmission(provider="bank_statements", user_id=2, timestamp='2025-10-20 12:00:00')) == 2

    def test_dedup_dependency_already_in_queue(self):
        """Verify dedup applies to auto-added dependencies when the dependency is already queued."""
        queue = Queue()

        # companies_house is already queued for user 1
        assert queue.enqueue(TaskSubmission(provider="companies_house", user_id=1, timestamp='2025-10-20 12:00:00')) == 1

        # credit_check depends on companies_house — dependency deduped, only credit_check added
        assert queue.enqueue(TaskSubmission(provider="credit_check", user_id=1, timestamp='2025-10-20 12:05:00')) == 2

        assert queue.dequeue().provider == "companies_house"
        assert queue.dequeue().provider == "credit_check"

    def test_dedup_does_not_inflate_rule_of_3_count(self):
        """Verify duplicate enqueues do not count towards the Rule of 3 threshold."""
        queue = Queue()

        # User 2 with a non-bank task and an older timestamp (NORMAL priority)
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=2, timestamp='2025-10-20 11:00:00'))

        # User 1: 2 unique tasks + 1 duplicate — must remain at 2 tasks, not trigger Rule of 3
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="credit_check", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=1, timestamp='2025-10-20 12:05:00'))

        # Rule of 3 must not fire for user 1; user 2's older NORMAL timestamp wins
        assert queue.dequeue().user_id == 2

    def test_dedup_with_rule_of_3_still_promotes_unique_tasks(self):
        """Verify Rule of 3 still fires correctly when 3 distinct tasks are enqueued with no duplicates."""
        queue = Queue()

        # User 2 with older timestamp — would normally come first
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=2, timestamp='2025-10-20 11:00:00'))

        # User 1: 3 genuinely distinct tasks — Rule of 3 fires
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00'))

        # User 1's 3 tasks go first despite newer timestamps
        for _ in range(3):
            assert queue.dequeue().user_id == 1
        assert queue.dequeue().user_id == 2


class TestQueueBankStatementsDeprioritization:
    """Tests for R3: bank_statements is deprioritized relative to other providers."""

    def test_bank_statements_example_from_requirements(self):
        """Test the exact example from IWC_R3.txt."""
        queue = Queue()

        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:01:00'))
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=2, timestamp='2025-10-20 12:02:00'))

        assert queue.dequeue() == TaskDispatch(provider="id_verification", user_id=1)
        assert queue.dequeue() == TaskDispatch(provider="companies_house", user_id=2)
        assert queue.dequeue() == TaskDispatch(provider="bank_statements", user_id=1)

    def test_bank_statements_goes_to_global_end_below_rule_of_3(self):
        """Verify bank_statements is pushed behind all NORMAL tasks when user has fewer than 3 tasks."""
        queue = Queue()

        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 11:00:00'))
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=2, timestamp='2025-10-20 12:00:00'))

        # bank_statements has an older timestamp but must still yield to id_verification
        assert queue.dequeue().provider == "id_verification"
        assert queue.dequeue().provider == "bank_statements"

    def test_bank_statements_ordered_after_users_other_tasks_under_rule_of_3(self):
        """Verify bank_statements is last among a Rule of 3 user's tasks, but still before lower-priority users."""
        queue = Queue()

        # User 2 with a single task — no Rule of 3
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=2, timestamp='2025-10-20 11:00:00'))

        # User 1 triggers Rule of 3; bank_statements must come after their other two tasks
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:01:00'))
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=1, timestamp='2025-10-20 12:02:00'))

        task1 = queue.dequeue()
        assert task1.user_id == 1 and task1.provider == "id_verification"
        task2 = queue.dequeue()
        assert task2.user_id == 1 and task2.provider == "companies_house"
        task3 = queue.dequeue()
        assert task3.user_id == 1 and task3.provider == "bank_statements"
        task4 = queue.dequeue()
        assert task4.user_id == 2 and task4.provider == "id_verification"

    def test_bank_statements_low_priority_between_two_users(self):
        """Verify bank_statements from two users without Rule of 3 are ordered by timestamp."""
        queue = Queue()

        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:05:00'))
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=2, timestamp='2025-10-20 12:00:00'))

        # Both are LOW priority; older timestamp wins
        assert queue.dequeue().user_id == 2
        assert queue.dequeue().user_id == 1

    def test_bank_statements_promoted_to_high_under_rule_of_3(self):
        """Verify bank_statements is not stuck at LOW after a user reaches 3 tasks."""
        queue = Queue()

        # User 2 — normal task, older timestamp, would win without Rule of 3
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=2, timestamp='2025-10-20 11:00:00'))

        # User 1 — bank_statements enqueued first (gets LOW), then reaches Rule of 3
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:01:00'))
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=1, timestamp='2025-10-20 12:02:00'))

        # All 3 user 1 tasks (including bank_statements) must come before user 2
        results = [queue.dequeue().user_id for _ in range(4)]
        assert results == [1, 1, 1, 2]


class TestQueueTimeSensitiveBankStatements:
    """Tests for R5: bank_statements tasks aged >= 5 min are promoted out of LOW priority."""

    def test_bank_statements_promoted_example_1_from_requirements(self):
        """Test exact Example #1 from IWC_R5.txt.

        bank_statements (12:01) is 6 minutes older than companies_house (12:07), so it is
        promoted past companies_house.  It cannot skip id_verification (12:00) because that
        task has an older timestamp.
        """
        queue = Queue()
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=2, timestamp='2025-10-20 12:01:00'))
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=3, timestamp='2025-10-20 12:07:00'))

        assert queue.dequeue() == TaskDispatch(provider="id_verification", user_id=1)
        assert queue.dequeue() == TaskDispatch(provider="bank_statements", user_id=2)
        assert queue.dequeue() == TaskDispatch(provider="companies_house", user_id=3)

    def test_bank_statements_promoted_example_2_fifo_tiebreaker(self):
        """Test exact Example #2 from IWC_R5.txt.

        Two promoted bank_statements tasks share the same timestamp (12:02); FIFO (insertion
        order) decides — user 2 was enqueued before user 1, so user 2 goes first even though
        user 1 is in a Rule of 3 group.
        """
        queue = Queue()
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=2, timestamp='2025-10-20 12:02:00'))
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:02:00'))
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=1, timestamp='2025-10-20 12:03:00'))
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=3, timestamp='2025-10-20 12:10:00'))

        assert queue.dequeue() == TaskDispatch(provider="id_verification", user_id=1)
        assert queue.dequeue() == TaskDispatch(provider="bank_statements", user_id=2)
        assert queue.dequeue() == TaskDispatch(provider="bank_statements", user_id=1)
        assert queue.dequeue() == TaskDispatch(provider="companies_house", user_id=1)
        assert queue.dequeue() == TaskDispatch(provider="companies_house", user_id=3)

    def test_bank_statements_not_promoted_below_threshold(self):
        """Verify bank_statements with age < 5 minutes stays LOW priority (R3 behaviour unchanged)."""
        queue = Queue()
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=2, timestamp='2025-10-20 12:02:00'))
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=3, timestamp='2025-10-20 12:04:00'))

        # bank_statements age = 4 min < 5 min → stays LOW; NORMAL tasks come first
        assert queue.dequeue() == TaskDispatch(provider="id_verification", user_id=2)
        assert queue.dequeue() == TaskDispatch(provider="companies_house", user_id=3)
        assert queue.dequeue() == TaskDispatch(provider="bank_statements", user_id=1)

    def test_bank_statements_promoted_at_exactly_5_minute_boundary(self):
        """Verify bank_statements is promoted at exactly 300 seconds (the boundary is inclusive)."""
        queue = Queue()
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=2, timestamp='2025-10-20 12:02:00'))
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=3, timestamp='2025-10-20 12:05:00'))

        # bank_statements age = exactly 300 s → promoted
        # bank_statements (12:00) < id_verification (12:02) < companies_house (12:05)
        # promoted bank_statements sorts by its own timestamp, so it comes first
        assert queue.dequeue() == TaskDispatch(provider="bank_statements", user_id=1)
        assert queue.dequeue() == TaskDispatch(provider="id_verification", user_id=2)
        assert queue.dequeue() == TaskDispatch(provider="companies_house", user_id=3)

    def test_promoted_bank_statements_cannot_skip_tasks_with_older_timestamps(self):
        """Verify a promoted bank_statements task slots in by timestamp, not at the very front."""
        queue = Queue()
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:00:00'))
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=2, timestamp='2025-10-20 12:01:00'))
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=3, timestamp='2025-10-20 12:03:00'))
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=4, timestamp='2025-10-20 12:10:00'))

        # bank_statements age = 7 min → promoted
        # Tasks at 12:00 and 12:01 are older → bank_statements cannot skip them
        # Task at 12:10 is newer → bank_statements skips it
        assert queue.dequeue() == TaskDispatch(provider="id_verification", user_id=1)
        assert queue.dequeue() == TaskDispatch(provider="companies_house", user_id=2)
        assert queue.dequeue() == TaskDispatch(provider="bank_statements", user_id=3)
        assert queue.dequeue() == TaskDispatch(provider="id_verification", user_id=4)

    def test_promoted_bank_statements_beats_rule_of_3_group_with_newer_timestamps(self):
        """Verify promotion overrides Rule of 3 priority when bank_statements timestamp is older than the group."""
        queue = Queue()
        # bank_statements with a much older timestamp
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=4, timestamp='2025-10-20 12:00:00'))
        # User 1 triggers Rule of 3 with newer timestamps — without R5, HIGH group comes first
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=1, timestamp='2025-10-20 12:06:00'))
        queue.enqueue(TaskSubmission(provider="companies_house", user_id=1, timestamp='2025-10-20 12:07:00'))
        queue.enqueue(TaskSubmission(provider="bank_statements", user_id=1, timestamp='2025-10-20 12:08:00'))
        # Newest task makes bank_statements (user_4) age = 10 min; user_1's bank_statements age = 2 min (not promoted)
        queue.enqueue(TaskSubmission(provider="id_verification", user_id=5, timestamp='2025-10-20 12:10:00'))

        # bank_statements (user_4, 12:00): age = 10 min → promoted; oldest in queue → comes first
        # User 1 Rule of 3 (HIGH, group_ts=12:06): id_verification, companies_house, bank_statements (last in group)
        # id_verification (user_5, 12:10): NORMAL → last
        assert queue.dequeue() == TaskDispatch(provider="bank_statements", user_id=4)
        assert queue.dequeue() == TaskDispatch(provider="id_verification", user_id=1)
        assert queue.dequeue() == TaskDispatch(provider="companies_house", user_id=1)
        assert queue.dequeue() == TaskDispatch(provider="bank_statements", user_id=1)
        assert queue.dequeue() == TaskDispatch(provider="id_verification", user_id=5)


