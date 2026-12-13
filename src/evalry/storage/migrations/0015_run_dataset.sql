-- A run may declare the approved dataset version it was built from (plan §5, §6). The declaration travels on the job, because
-- the API assembles the immutable run record from the jobs of a run, and a gate later compares it with the version it pins.
-- Nullable: runs without a dataset, and every existing row, are unchanged. Table-level grants already cover the new column.

ALTER TABLE jobs ADD COLUMN dataset jsonb;
