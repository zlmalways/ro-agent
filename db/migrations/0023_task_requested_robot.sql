-- An explicit choice belongs to one conversation turn and does not reserve the robot.
ALTER TABLE ra_tasks
    ADD COLUMN requested_robot_binding_id text,
    ADD FOREIGN KEY (customer_id, requested_robot_binding_id)
        REFERENCES ra_robot_bindings (customer_id, binding_id);

CREATE INDEX ra_tasks_requested_robot_pending ON ra_tasks (customer_id, requested_robot_binding_id)
    WHERE requested_robot_binding_id IS NOT NULL AND state IN ('RECEIVED','QUEUED','NEEDS_CLARIFICATION');
