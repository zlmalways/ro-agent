-- A planning choice identifies the connection without reserving it for execution.
ALTER TABLE ra_tasks
    ADD COLUMN planning_robot_id text,
    ADD COLUMN planning_generation bigint,
    ADD CHECK ((planning_robot_id IS NULL) = (planning_generation IS NULL));

CREATE INDEX ra_tasks_planning_robot ON ra_tasks (customer_id, planning_robot_id)
    WHERE state = 'PLANNING';
