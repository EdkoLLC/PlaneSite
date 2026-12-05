-- one row per calendar month (UTC): Esri tiles asked for by all PlaneSite installs together
CREATE TABLE IF NOT EXISTS usage (
  month TEXT PRIMARY KEY,
  tiles INTEGER NOT NULL DEFAULT 0
);
