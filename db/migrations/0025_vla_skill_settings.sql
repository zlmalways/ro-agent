-- Per-robot VLA skill execution settings (e.g. keep_grippers_on_ready).
ALTER TABLE ra_robot_bindings
    ADD COLUMN vla_skill_settings jsonb NOT NULL DEFAULT '{}'::jsonb;
