-- A gate can require held-out tasks by tag (plan §6). The API cannot read held-out items, so the dataset record keeps the tags of
-- each gradable held-out task next to its id (labels only, never content). Versions created before this get an empty map: a tag
-- selects nothing in them, and the gate refuses rather than require nothing.

ALTER TABLE dataset_versions ADD COLUMN held_out_tags jsonb NOT NULL DEFAULT '{}';
