CREATE TABLE IF NOT EXISTS ra_skills (
    customer_id text NOT NULL,
    skill_id text NOT NULL,
    name text NOT NULL,
    description text NOT NULL DEFAULT '',
    keep_grippers_on_ready boolean NOT NULL DEFAULT false,
    version bigint NOT NULL DEFAULT 1 CHECK (version > 0),
    updated_by text NOT NULL DEFAULT '',
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (customer_id, skill_id)
);

-- Migrate latest capability resource entries into ra_skills (newest name wins on conflict).
INSERT INTO ra_skills (customer_id, skill_id, name, updated_by, updated_at)
SELECT DISTINCT ON (h.customer_id, kv.key)
    h.customer_id,
    kv.key AS skill_id,
    kv.value AS name,
    v.created_by,
    v.created_at
FROM ra_resource_heads h
JOIN ra_resource_versions v
  ON v.customer_id = h.customer_id
 AND v.kind = h.kind
 AND v.resource_id = h.binding_id
 AND v.revision = h.revision
CROSS JOIN LATERAL jsonb_each_text(v.payload) AS kv(key, value)
WHERE h.kind = 'capability'
  AND btrim(kv.key) <> ''
  AND btrim(kv.value) <> ''
ORDER BY h.customer_id, kv.key, v.created_at DESC, v.revision DESC
ON CONFLICT (customer_id, skill_id) DO NOTHING;

-- Carry over any existing per-robot keep_grippers_on_ready=true flags into ra_skills.
UPDATE ra_skills s
SET keep_grippers_on_ready = true
WHERE EXISTS (
    SELECT 1
    FROM ra_robot_bindings b,
         LATERAL jsonb_each(b.vla_skill_settings) AS sv(key, val)
    WHERE b.customer_id = s.customer_id
      AND sv.key = s.skill_id
      AND lower(COALESCE(sv.val->>'keep_grippers_on_ready', 'false')) = 'true'
);
