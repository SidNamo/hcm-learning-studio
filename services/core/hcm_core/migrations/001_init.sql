CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL, updated_by TEXT);
CREATE TABLE api_keys(id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN('admin','user','readonly')), hash TEXT NOT NULL UNIQUE,
  prefix TEXT NOT NULL, created_at TEXT NOT NULL, revoked_at TEXT, last_used_at TEXT);
CREATE TABLE audit(seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT, detail TEXT);
CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit BEGIN SELECT RAISE(ABORT,'audit 는 추가만 할 수 있습니다'); END;
CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit BEGIN SELECT RAISE(ABORT,'audit 는 추가만 할 수 있습니다'); END;
CREATE TABLE leases(name TEXT PRIMARY KEY, owner TEXT NOT NULL, until REAL NOT NULL);

CREATE TABLE modules(id TEXT PRIMARY KEY, type TEXT NOT NULL, version TEXT NOT NULL, manifest TEXT NOT NULL, url TEXT NOT NULL, status TEXT NOT NULL,
  options TEXT, health TEXT, health_at TEXT, contract TEXT, created_at TEXT NOT NULL, activated_at TEXT, previous_active TEXT);

CREATE TABLE specialists(id TEXT PRIMARY KEY, name TEXT NOT NULL, goal TEXT NOT NULL, category TEXT, subcategory TEXT, exclusions TEXT NOT NULL DEFAULT '[]',
  engine TEXT NOT NULL, teachers TEXT NOT NULL DEFAULT '{}', exec_engines TEXT NOT NULL DEFAULT '[]', device TEXT NOT NULL DEFAULT 'auto',
  budget TEXT NOT NULL DEFAULT '{}', schedule TEXT NOT NULL DEFAULT '{}', sharing TEXT NOT NULL DEFAULT 'none' CHECK(sharing IN('none','verified','common')),
  status TEXT NOT NULL DEFAULT 'active', status_reason TEXT, quota_bytes INTEGER, revision INTEGER NOT NULL DEFAULT 0, state_hash TEXT NOT NULL DEFAULT '0', infer_hash TEXT NOT NULL DEFAULT '0',
  config_rev INTEGER NOT NULL DEFAULT 1, last_served REAL NOT NULL DEFAULT 0, cycles INTEGER NOT NULL DEFAULT 0, active_seconds REAL NOT NULL DEFAULT 0, meta TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, created_by TEXT);
CREATE TABLE config_history(specialist_id TEXT NOT NULL, config_rev INTEGER NOT NULL, ts TEXT NOT NULL, actor TEXT, config TEXT NOT NULL, PRIMARY KEY(specialist_id, config_rev));

CREATE TABLE records(specialist_id TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN('candidate','verified','rejected','deprecated')),
  scope TEXT NOT NULL DEFAULT 'public', body TEXT NOT NULL, evidence TEXT NOT NULL DEFAULT '[]', source TEXT NOT NULL DEFAULT '{}', hash TEXT NOT NULL,
  created_rev INTEGER NOT NULL, updated_rev INTEGER NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(specialist_id, id)) WITHOUT ROWID;
CREATE INDEX records_kind ON records(specialist_id, kind, status);
CREATE VIEW facts AS SELECT specialist_id, id, json_extract(body,'$.args[0]') AS subject, json_extract(body,'$.pred') AS predicate, json_extract(body,'$.args[1]') AS object, scope,
  json_extract(body,'$.valid_from') AS valid_from, json_extract(body,'$.valid_to') AS valid_to, status, source, evidence FROM records WHERE kind='fact';
CREATE TABLE dependencies(specialist_id TEXT NOT NULL, record_id TEXT NOT NULL, dep_type TEXT NOT NULL, dep TEXT NOT NULL, PRIMARY KEY(specialist_id, record_id, dep_type, dep)) WITHOUT ROWID;
CREATE INDEX dependencies_rev ON dependencies(specialist_id, dep_type, dep);
CREATE TABLE journal(specialist_id TEXT NOT NULL, revision INTEGER NOT NULL, parent INTEGER NOT NULL, ts TEXT NOT NULL, changes TEXT NOT NULL, state_hash TEXT NOT NULL, infer_hash TEXT NOT NULL,
  engine TEXT, schema_version TEXT, curriculum_rev INTEGER, job_id TEXT, actor TEXT, reason TEXT, idempotency_key TEXT, PRIMARY KEY(specialist_id, revision)) WITHOUT ROWID;
CREATE UNIQUE INDEX journal_idem ON journal(specialist_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX journal_ts ON journal(specialist_id, ts);
CREATE TABLE checkpoints(id TEXT PRIMARY KEY, specialist_id TEXT NOT NULL, revision INTEGER NOT NULL, ts TEXT NOT NULL, name TEXT, reason TEXT NOT NULL, protected INTEGER NOT NULL DEFAULT 0,
  blob TEXT NOT NULL, state_hash TEXT NOT NULL, infer_hash TEXT NOT NULL, records INTEGER NOT NULL, bytes INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX checkpoints_sp ON checkpoints(specialist_id, revision);
CREATE TABLE tombstones(specialist_id TEXT NOT NULL, record_id TEXT NOT NULL, ts TEXT NOT NULL, actor TEXT, reason TEXT, PRIMARY KEY(specialist_id, record_id));
CREATE TABLE blobs(sha256 TEXT PRIMARY KEY, bytes INTEGER NOT NULL, created_at TEXT NOT NULL, mime TEXT);
CREATE TABLE blob_refs(sha256 TEXT NOT NULL, owner_type TEXT NOT NULL, owner_id TEXT NOT NULL, specialist_id TEXT, PRIMARY KEY(sha256, owner_type, owner_id));
CREATE INDEX blob_refs_owner ON blob_refs(owner_type, owner_id);
CREATE TABLE lineage(child TEXT NOT NULL, parent TEXT NOT NULL, parent_revision INTEGER, kind TEXT NOT NULL, ts TEXT NOT NULL, detail TEXT, PRIMARY KEY(child, parent, kind));

CREATE TABLE datasets(id TEXT PRIMARY KEY, name TEXT NOT NULL, sha256 TEXT NOT NULL, status TEXT NOT NULL, body_blob TEXT NOT NULL, facts INTEGER NOT NULL, closed TEXT NOT NULL, source TEXT,
  approved_by TEXT, approved_at TEXT, created_at TEXT NOT NULL);

CREATE TABLE evaluations(id TEXT PRIMARY KEY, specialist_id TEXT NOT NULL, revision INTEGER NOT NULL, ts TEXT NOT NULL, family TEXT NOT NULL, split TEXT NOT NULL, seed INTEGER NOT NULL, n INTEGER NOT NULL,
  correct INTEGER NOT NULL, wrong INTEGER NOT NULL, abstain INTEGER NOT NULL, duration_ms REAL, p50_ms REAL, p95_ms REAL, engine TEXT, dataset_rev TEXT, fingerprint TEXT, job_id TEXT, phase TEXT, llm_calls INTEGER NOT NULL DEFAULT 0);
CREATE INDEX evaluations_sp ON evaluations(specialist_id, family, ts);

CREATE TABLE jobs(id TEXT PRIMARY KEY, type TEXT NOT NULL, runner TEXT NOT NULL, specialist_id TEXT, status TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}', checkpoint TEXT NOT NULL DEFAULT '{}', result TEXT, error TEXT,
  priority INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, next_run_at REAL NOT NULL DEFAULT 0, lease_owner TEXT, lease_until REAL, cancel_requested INTEGER NOT NULL DEFAULT 0,
  idempotency_key TEXT UNIQUE, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, updated_at TEXT NOT NULL, active_seconds REAL NOT NULL DEFAULT 0, steps TEXT NOT NULL DEFAULT '[]', actor TEXT);
CREATE INDEX jobs_state ON jobs(status, runner, next_run_at);
CREATE INDEX jobs_sp ON jobs(specialist_id, created_at);
CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, specialist_id TEXT, job_id TEXT, type TEXT NOT NULL, message TEXT, data TEXT);
CREATE INDEX events_sp ON events(specialist_id, seq);
CREATE INDEX events_job ON events(job_id, seq);

CREATE TABLE gaps(specialist_id TEXT NOT NULL, gap TEXT NOT NULL, reason TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 1, last_text TEXT, last_at TEXT NOT NULL, resolved_at TEXT, PRIMARY KEY(specialist_id, gap));
CREATE TABLE objective_stats(specialist_id TEXT NOT NULL, objective TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, fails INTEGER NOT NULL DEFAULT 0, consecutive_fails INTEGER NOT NULL DEFAULT 0, duplicates INTEGER NOT NULL DEFAULT 0,
  candidates INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0, cooldown_until REAL NOT NULL DEFAULT 0, last_at TEXT, PRIMARY KEY(specialist_id, objective));

CREATE TABLE sessions(id TEXT PRIMARY KEY, owner TEXT NOT NULL, title TEXT NOT NULL, mode TEXT NOT NULL, llm_model TEXT NOT NULL, specialist_id TEXT NOT NULL, checkpoint_id TEXT, options TEXT NOT NULL DEFAULT '{}',
  learn_consent INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE messages(id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE, seq INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'done', meta TEXT NOT NULL DEFAULT '{}', ts TEXT NOT NULL);
CREATE INDEX messages_session ON messages(session_id, seq);
CREATE TABLE inferences(id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, specialist_id TEXT, revision INTEGER, mode TEXT NOT NULL, route TEXT NOT NULL, status TEXT NOT NULL, reason TEXT, llm_calls INTEGER NOT NULL, tokens INTEGER NOT NULL, latency_ms REAL NOT NULL, llm_model TEXT);
CREATE INDEX inferences_ts ON inferences(ts);

CREATE TABLE llm_models(id TEXT PRIMARY KEY, status TEXT NOT NULL, evidence_url TEXT, checked_on TEXT, checked_by TEXT, evidence_source TEXT, roles TEXT NOT NULL DEFAULT '[]', revision TEXT NOT NULL DEFAULT 'unknown', owned_by TEXT,
  in_catalog INTEGER NOT NULL DEFAULT 0, catalog_at TEXT, health TEXT, health_at TEXT, consecutive_503 INTEGER NOT NULL DEFAULT 0, consecutive_other INTEGER NOT NULL DEFAULT 0, circuit_until REAL NOT NULL DEFAULT 0, next_retry_at REAL);
CREATE TABLE llm_calls(id TEXT PRIMARY KEY, request_id TEXT NOT NULL, ts TEXT NOT NULL, day TEXT NOT NULL, lane TEXT NOT NULL, role TEXT NOT NULL, model TEXT NOT NULL, specialist_id TEXT, job_id TEXT, session_id TEXT, status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, n503 INTEGER NOT NULL DEFAULT 0, n429 INTEGER NOT NULL DEFAULT 0, prompt_tokens INTEGER NOT NULL DEFAULT 0, completion_tokens INTEGER NOT NULL DEFAULT 0, tokens_estimated INTEGER NOT NULL DEFAULT 0,
  latency_ms REAL, log TEXT NOT NULL DEFAULT '[]', error TEXT);
CREATE INDEX llm_calls_day ON llm_calls(day);
CREATE INDEX llm_calls_req ON llm_calls(request_id);

CREATE TABLE engines(id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, url TEXT, transport TEXT NOT NULL, spec TEXT NOT NULL, status TEXT NOT NULL, reason TEXT, version TEXT, probe TEXT, probed_at TEXT, enabled INTEGER NOT NULL DEFAULT 1, builtin INTEGER NOT NULL DEFAULT 0);
CREATE TABLE artifacts(id TEXT PRIMARY KEY, sha256 TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL, bytes INTEGER NOT NULL, owner TEXT, specialist_id TEXT, job_id TEXT, engine TEXT, provenance TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, expires_at TEXT);
CREATE TABLE approvals(id TEXT PRIMARY KEY, type TEXT NOT NULL, target TEXT, title TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL, created_by TEXT, decided_at TEXT, decided_by TEXT, note TEXT, result TEXT);
CREATE TABLE metrics(ts TEXT NOT NULL, specialist_id TEXT NOT NULL DEFAULT '', name TEXT NOT NULL, value REAL, kind TEXT NOT NULL DEFAULT 'measured', res TEXT NOT NULL DEFAULT 'raw', PRIMARY KEY(name, specialist_id, res, ts)) WITHOUT ROWID;
CREATE TABLE compute_runs(id TEXT PRIMARY KEY, ts TEXT NOT NULL, task TEXT NOT NULL, device TEXT NOT NULL, status TEXT NOT NULL, latency_ms REAL, memory_bytes INTEGER, accuracy REAL, detail TEXT);
