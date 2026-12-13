-- A suite version may record the approved dataset version it was built from (plan §5, §8): the exact id, version and content
-- hash. A run of the suite declares that dataset, and a gate can pin it, so provenance holds from dataset to decision.
-- Nullable: hand-written suites and every existing row are unchanged. The suites table is already immutable and tenant-scoped,
-- and table-level grants cover the new column.

ALTER TABLE suites ADD COLUMN source jsonb;
