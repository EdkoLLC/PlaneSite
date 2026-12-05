-- one row per calendar month (UTC): Esri tiles asked for by all PlaneSite installs together
CREATE TABLE IF NOT EXISTS usage (
  month TEXT PRIMARY KEY,
  tiles INTEGER NOT NULL DEFAULT 0
);

-- suggestions sent from PlaneSite's Feedback window (the Worker also makes this table on first use)
CREATE TABLE IF NOT EXISTS feedback (
  id INTEGER PRIMARY KEY,
  ts INTEGER NOT NULL,          -- milliseconds since 1970 (UTC)
  ip TEXT, version TEXT, os TEXT, name TEXT, email TEXT,
  message TEXT NOT NULL
);
