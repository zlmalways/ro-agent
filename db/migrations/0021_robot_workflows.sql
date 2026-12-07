CREATE TABLE ra_robot_workflows (
    customer_id text NOT NULL,
    binding_id text NOT NULL,
    workflow_id text NOT NULL,
    name text NOT NULL CHECK (btrim(name) <> ''),
    steps jsonb NOT NULL CHECK (jsonb_typeof(steps) = 'array' AND jsonb_array_length(steps) > 0),
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    PRIMARY KEY (customer_id, binding_id, workflow_id),
    UNIQUE (customer_id, binding_id, name),
    FOREIGN KEY (customer_id, binding_id) REFERENCES ra_robot_bindings (customer_id, binding_id)
);
