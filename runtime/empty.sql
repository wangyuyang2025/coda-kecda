BEGIN TRANSACTION;
CREATE TABLE archives(id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, action TEXT NOT NULL, at TEXT NOT NULL, text TEXT, files TEXT, folder TEXT, before TEXT, after TEXT, origin TEXT, source TEXT, extra TEXT);
CREATE TABLE cards(id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, sha256 TEXT NOT NULL, at TEXT NOT NULL, source TEXT);
CREATE TABLE client_ids(client_id TEXT PRIMARY KEY, student TEXT NOT NULL, kind TEXT NOT NULL, tx TEXT, at TEXT);
CREATE TABLE course_versions(until_week TEXT PRIMARY KEY, rows TEXT NOT NULL, at TEXT, source TEXT);
CREATE TABLE courses(
  id TEXT PRIMARY KEY, name TEXT, students TEXT NOT NULL, day TEXT NOT NULL,
  start TEXT NOT NULL, end TEXT NOT NULL, teacher TEXT, units INTEGER NOT NULL DEFAULT 1,
  dual TEXT, removed INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'cli');
CREATE TABLE edits(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, student TEXT, label TEXT, from_json TEXT, to_json TEXT, source TEXT);
CREATE TABLE evidence(sha256 TEXT PRIMARY KEY, kind TEXT NOT NULL, ext TEXT NOT NULL, size INTEGER NOT NULL, original_name TEXT, added_at TEXT NOT NULL, source TEXT);
CREATE TABLE evidence_links(id INTEGER PRIMARY KEY AUTOINCREMENT, tx_id TEXT NOT NULL, sha256 TEXT NOT NULL, role TEXT NOT NULL, sheet_id TEXT, page INTEGER, row_id TEXT, info TEXT, at TEXT NOT NULL, source TEXT, UNIQUE(tx_id, sha256, role));
CREATE TABLE evidence_names(id INTEGER PRIMARY KEY AUTOINCREMENT, sha256 TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, info TEXT, at TEXT NOT NULL, source TEXT, UNIQUE(kind, name));
CREATE TABLE gap_dismissed(student TEXT NOT NULL, date TEXT NOT NULL, time TEXT NOT NULL, at TEXT, source TEXT, PRIMARY KEY(student, date, time));
CREATE TABLE inbox_events(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, item TEXT NOT NULL, field TEXT NOT NULL, old TEXT, new TEXT, source TEXT, note TEXT);
CREATE TABLE inbox_imports(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, ok INTEGER NOT NULL, summary TEXT);
CREATE TABLE inbox_items(id TEXT PRIMARY KEY, note_id INTEGER, sha256 TEXT NOT NULL, kind TEXT NOT NULL, students TEXT NOT NULL, shot_at TEXT NOT NULL, size INTEGER, device TEXT, text TEXT, origin TEXT NOT NULL, added_at TEXT NOT NULL, extra TEXT);
CREATE TABLE inbox_missing(key TEXT PRIMARY KEY, status TEXT, reason TEXT, at TEXT);
CREATE TABLE inbox_state(id TEXT PRIMARY KEY, sha256 TEXT, students TEXT, status TEXT NOT NULL DEFAULT '新', edit TEXT, sent_to TEXT, auto TEXT, text TEXT, seen TEXT, updated_at TEXT);
CREATE TABLE ledger(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, student TEXT NOT NULL,
  kind TEXT NOT NULL, date TEXT NOT NULL, units INTEGER, delta INTEGER NOT NULL,
  time TEXT, course TEXT, teacher TEXT, note TEXT, target TEXT,
  created_at TEXT, sort_ts TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT 'cli', raw TEXT, money TEXT);
CREATE TABLE mark_events(id INTEGER PRIMARY KEY AUTOINCREMENT, mark TEXT NOT NULL, action TEXT NOT NULL, data TEXT, at TEXT NOT NULL, source TEXT);
CREATE TABLE marks(id TEXT PRIMARY KEY, students TEXT NOT NULL, course TEXT, week TEXT, date TEXT, start TEXT, end TEXT, by TEXT, removed INTEGER NOT NULL DEFAULT 0, at TEXT, updated_at TEXT);
CREATE TABLE media(sha256 TEXT PRIMARY KEY, ext TEXT NOT NULL, size INTEGER NOT NULL, kind TEXT NOT NULL, original_name TEXT, added_at TEXT NOT NULL, source TEXT);
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
INSERT INTO "meta" VALUES('schema_version','1');
CREATE TABLE note_aliases(source_key TEXT PRIMARY KEY, note_id INTEGER NOT NULL, at TEXT);
CREATE TABLE note_edits(id INTEGER PRIMARY KEY AUTOINCREMENT, note_id INTEGER NOT NULL, at TEXT NOT NULL, source TEXT, student TEXT, date TEXT, old_text TEXT, new_text TEXT);
CREATE TABLE note_files(
  note_id INTEGER NOT NULL REFERENCES notes(id), path TEXT NOT NULL, sha256 TEXT NOT NULL,
  PRIMARY KEY(note_id, path));
CREATE TABLE notes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, student TEXT NOT NULL, date TEXT NOT NULL, text TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'cli', source_key TEXT UNIQUE, created_at TEXT, extra TEXT);
CREATE TABLE packages(
  id TEXT PRIMARY KEY, student TEXT NOT NULL, start TEXT, end TEXT, per_week INTEGER, note TEXT,
  weeks TEXT, source TEXT NOT NULL DEFAULT 'import');
CREATE TABLE pair_codes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
  fails INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'open');
CREATE TABLE pair_events(id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, kind TEXT NOT NULL, rid TEXT, phone_no INTEGER, decision TEXT, source TEXT);
CREATE TABLE pair_requests(rid TEXT PRIMARY KEY, secret_hash TEXT NOT NULL, code6 TEXT NOT NULL, name TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL, state TEXT NOT NULL DEFAULT 'pending', decided_at REAL, phone_no INTEGER);
CREATE TABLE paper_events(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, action TEXT NOT NULL, detail TEXT, at TEXT NOT NULL, source TEXT);
CREATE TABLE paper_items(name TEXT PRIMARY KEY, sha256 TEXT NOT NULL, state TEXT NOT NULL, student TEXT, date TEXT, remaining INTEGER, result TEXT, updated_at TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 0);
CREATE TABLE phones(
  no INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
  paired_at REAL NOT NULL, last_seen REAL, revoked_at REAL, role TEXT);
CREATE TABLE prep_events(id INTEGER PRIMARY KEY AUTOINCREMENT, prep TEXT NOT NULL, action TEXT NOT NULL, data TEXT, at TEXT NOT NULL, source TEXT);
CREATE TABLE prep_profiles(student TEXT PRIMARY KEY, instrument TEXT NOT NULL DEFAULT '', series TEXT NOT NULL DEFAULT '', level TEXT NOT NULL DEFAULT '', updated TEXT NOT NULL);
CREATE TABLE preps(id TEXT PRIMARY KEY, student TEXT NOT NULL, source_date TEXT NOT NULL, source_course TEXT NOT NULL, status TEXT NOT NULL, round_no INTEGER NOT NULL DEFAULT 1, song TEXT NOT NULL DEFAULT '', eid TEXT NOT NULL DEFAULT '', path TEXT NOT NULL DEFAULT '', view_mode TEXT NOT NULL DEFAULT '', instrument TEXT NOT NULL DEFAULT '', series TEXT NOT NULL DEFAULT '', level TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '', stuck TEXT NOT NULL DEFAULT '', created TEXT NOT NULL, updated TEXT NOT NULL, released TEXT);
CREATE TABLE sheet_checks(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, data TEXT NOT NULL, source TEXT);
CREATE TABLE sheet_review_events(id INTEGER PRIMARY KEY AUTOINCREMENT, review_id TEXT NOT NULL, action TEXT NOT NULL, detail TEXT, at TEXT NOT NULL, source TEXT);
CREATE TABLE sheet_review_state(review_id TEXT PRIMARY KEY, state TEXT NOT NULL, acked TEXT NOT NULL DEFAULT '[]', names TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 0);
CREATE TABLE sheet_reviews(review_id TEXT PRIMARY KEY, sheet_id TEXT NOT NULL, week TEXT, source_file TEXT, page INTEGER, scan_sha TEXT, data TEXT NOT NULL, created_at TEXT NOT NULL, source TEXT);
DELETE FROM "sqlite_sequence";
CREATE TABLE students(
  name TEXT PRIMARY KEY, paused_since TEXT, in_roster INTEGER NOT NULL DEFAULT 1,
  source TEXT NOT NULL DEFAULT 'cli');
CREATE TABLE uploads(
  id INTEGER PRIMARY KEY AUTOINCREMENT, sha256 TEXT NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL,
  filename TEXT, note_id INTEGER, phone_no INTEGER, created_at REAL NOT NULL);
CREATE TABLE week_changes(
  week TEXT NOT NULL, id TEXT NOT NULL, type TEXT NOT NULL, course TEXT, name TEXT, students TEXT,
  day TEXT, start TEXT, end TEXT, teacher TEXT, units INTEGER, note TEXT,
  source TEXT NOT NULL DEFAULT 'cli', dual TEXT, PRIMARY KEY(week, id));
CREATE TRIGGER ledger_no_update BEFORE UPDATE ON ledger
  BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
CREATE TRIGGER ledger_no_delete BEFORE DELETE ON ledger
  BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
CREATE TRIGGER pair_events_no_update BEFORE UPDATE ON pair_events BEGIN SELECT RAISE(ABORT, 'pair_events is append-only'); END;
CREATE TRIGGER pair_events_no_delete BEFORE DELETE ON pair_events BEGIN SELECT RAISE(ABORT, 'pair_events is append-only'); END;
CREATE TRIGGER phones_no_delete BEFORE DELETE ON phones BEGIN SELECT RAISE(ABORT, 'phones rows are never deleted'); END;
CREATE TRIGGER note_edits_no_update BEFORE UPDATE ON note_edits BEGIN SELECT RAISE(ABORT, 'note_edits is append-only'); END;
CREATE TRIGGER note_edits_no_delete BEFORE DELETE ON note_edits BEGIN SELECT RAISE(ABORT, 'note_edits is append-only'); END;
CREATE TRIGGER note_aliases_no_update BEFORE UPDATE ON note_aliases BEGIN SELECT RAISE(ABORT, 'note_aliases is append-only'); END;
CREATE TRIGGER note_aliases_no_delete BEFORE DELETE ON note_aliases BEGIN SELECT RAISE(ABORT, 'note_aliases is append-only'); END;
CREATE TRIGGER evidence_no_update BEFORE UPDATE ON evidence BEGIN SELECT RAISE(ABORT, 'evidence is append-only'); END;
CREATE TRIGGER evidence_no_delete BEFORE DELETE ON evidence BEGIN SELECT RAISE(ABORT, 'evidence is append-only'); END;
CREATE TRIGGER evidence_names_no_update BEFORE UPDATE ON evidence_names BEGIN SELECT RAISE(ABORT, 'evidence_names is append-only'); END;
CREATE TRIGGER evidence_names_no_delete BEFORE DELETE ON evidence_names BEGIN SELECT RAISE(ABORT, 'evidence_names is append-only'); END;
CREATE TRIGGER evidence_links_no_update BEFORE UPDATE ON evidence_links BEGIN SELECT RAISE(ABORT, 'evidence_links is append-only'); END;
CREATE TRIGGER evidence_links_no_delete BEFORE DELETE ON evidence_links BEGIN SELECT RAISE(ABORT, 'evidence_links is append-only'); END;
CREATE TRIGGER sheet_reviews_no_update BEFORE UPDATE ON sheet_reviews BEGIN SELECT RAISE(ABORT, 'sheet_reviews is append-only'); END;
CREATE TRIGGER sheet_reviews_no_delete BEFORE DELETE ON sheet_reviews BEGIN SELECT RAISE(ABORT, 'sheet_reviews is append-only'); END;
CREATE TRIGGER sheet_review_events_no_update BEFORE UPDATE ON sheet_review_events BEGIN SELECT RAISE(ABORT, 'sheet_review_events is append-only'); END;
CREATE TRIGGER sheet_review_events_no_delete BEFORE DELETE ON sheet_review_events BEGIN SELECT RAISE(ABORT, 'sheet_review_events is append-only'); END;
CREATE TRIGGER sheet_checks_no_update BEFORE UPDATE ON sheet_checks BEGIN SELECT RAISE(ABORT, 'sheet_checks is append-only'); END;
CREATE TRIGGER sheet_checks_no_delete BEFORE DELETE ON sheet_checks BEGIN SELECT RAISE(ABORT, 'sheet_checks is append-only'); END;
CREATE TRIGGER paper_events_no_update BEFORE UPDATE ON paper_events BEGIN SELECT RAISE(ABORT, 'paper_events is append-only'); END;
CREATE TRIGGER paper_events_no_delete BEFORE DELETE ON paper_events BEGIN SELECT RAISE(ABORT, 'paper_events is append-only'); END;
CREATE TRIGGER sheet_review_state_no_delete BEFORE DELETE ON sheet_review_state BEGIN SELECT RAISE(ABORT, 'sheet_review_state rows stay'); END;
CREATE TRIGGER paper_items_no_delete BEFORE DELETE ON paper_items BEGIN SELECT RAISE(ABORT, 'paper_items rows stay'); END;
CREATE TRIGGER media_no_update BEFORE UPDATE ON media BEGIN SELECT RAISE(ABORT, 'media is append-only'); END;
CREATE TRIGGER media_no_delete BEFORE DELETE ON media BEGIN SELECT RAISE(ABORT, 'media is append-only'); END;
CREATE TRIGGER inbox_items_no_update BEFORE UPDATE ON inbox_items BEGIN SELECT RAISE(ABORT, 'inbox_items is append-only'); END;
CREATE TRIGGER inbox_items_no_delete BEFORE DELETE ON inbox_items BEGIN SELECT RAISE(ABORT, 'inbox_items is append-only'); END;
CREATE TRIGGER inbox_events_no_update BEFORE UPDATE ON inbox_events BEGIN SELECT RAISE(ABORT, 'inbox_events is append-only'); END;
CREATE TRIGGER inbox_events_no_delete BEFORE DELETE ON inbox_events BEGIN SELECT RAISE(ABORT, 'inbox_events is append-only'); END;
CREATE TRIGGER archives_no_update BEFORE UPDATE ON archives BEGIN SELECT RAISE(ABORT, 'archives is append-only'); END;
CREATE TRIGGER archives_no_delete BEFORE DELETE ON archives BEGIN SELECT RAISE(ABORT, 'archives is append-only'); END;
CREATE TRIGGER inbox_imports_no_update BEFORE UPDATE ON inbox_imports BEGIN SELECT RAISE(ABORT, 'inbox_imports is append-only'); END;
CREATE TRIGGER inbox_imports_no_delete BEFORE DELETE ON inbox_imports BEGIN SELECT RAISE(ABORT, 'inbox_imports is append-only'); END;
CREATE TRIGGER cards_no_update BEFORE UPDATE ON cards BEGIN SELECT RAISE(ABORT, 'cards is append-only'); END;
CREATE TRIGGER cards_no_delete BEFORE DELETE ON cards BEGIN SELECT RAISE(ABORT, 'cards is append-only'); END;
CREATE TRIGGER mark_events_no_update BEFORE UPDATE ON mark_events BEGIN SELECT RAISE(ABORT, 'mark_events is append-only'); END;
CREATE TRIGGER mark_events_no_delete BEFORE DELETE ON mark_events BEGIN SELECT RAISE(ABORT, 'mark_events is append-only'); END;
CREATE TRIGGER prep_events_no_update BEFORE UPDATE ON prep_events BEGIN SELECT RAISE(ABORT, 'prep_events is append-only'); END;
CREATE TRIGGER prep_events_no_delete BEFORE DELETE ON prep_events BEGIN SELECT RAISE(ABORT, 'prep_events is append-only'); END;
COMMIT;
