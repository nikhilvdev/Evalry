-- Held-out items in runs (plan §5): the API cannot read held-out items, so the dataset record keeps the ids of the held-out code
-- tasks a worker can grade (ids only; they appear in run results anyway), and a job says it is for a held-out item, which only a
-- worker reads, at run time. Existing versions get an empty list: they have no held-out tasks to run until recreated.

ALTER TABLE dataset_versions ADD COLUMN held_out_gradable jsonb NOT NULL DEFAULT '[]';
ALTER TABLE jobs ADD COLUMN held_out boolean NOT NULL DEFAULT false;
