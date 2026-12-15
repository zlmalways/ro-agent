-- Both scheduling and disabled-robot cleanup read unfinished turns in queue order.
-- Keep the predicate aligned with TERMINAL_TASK_STATES. Add a new migration if it changes.
CREATE INDEX ra_unfinished_queue ON ra_tasks (queue_seq)
    WHERE state NOT IN ('CANCELLED', 'COMPLETED_WITH_SKIPS', 'FAILED', 'REPLIED', 'SUCCEEDED');
