-- 웹에서 등록하는 AI 공급자. 비밀 필드는 암호문만 둔다. 기존 NVIDIA 모델은 공급자 'nvidia' 아래로 옮긴다.
CREATE TABLE providers(id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, config TEXT NOT NULL DEFAULT '{}', secrets TEXT NOT NULL DEFAULT '{}', hints TEXT NOT NULL DEFAULT '{}',
  allow_local INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'unchecked', reason TEXT, checked_at TEXT, refreshed_at TEXT,
  evidence_url TEXT, evidence_on TEXT, evidence_by TEXT, source TEXT NOT NULL DEFAULT 'web', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, created_by TEXT);
INSERT INTO providers(id,kind,name,config,status,reason,source,created_at,updated_at,created_by)
  SELECT 'nvidia','nvidia','NVIDIA','{"base_url": "https://integrate.api.nvidia.com/v1"}','key_missing','이전 버전에서 옮겨 왔습니다. API 키를 입력하세요','migration',strftime('%Y-%m-%dT%H:%M:%SZ','now'),strftime('%Y-%m-%dT%H:%M:%SZ','now'),'system'
  WHERE EXISTS(SELECT 1 FROM llm_models);

ALTER TABLE llm_models ADD COLUMN provider TEXT NOT NULL DEFAULT 'nvidia';
ALTER TABLE llm_models ADD COLUMN model TEXT NOT NULL DEFAULT '';
UPDATE llm_models SET model=id, id='nvidia::'||id;
CREATE INDEX llm_models_provider ON llm_models(provider, model);
ALTER TABLE llm_calls ADD COLUMN free INTEGER NOT NULL DEFAULT 1;
UPDATE llm_calls SET model='nvidia::'||model;
UPDATE inferences SET llm_model='nvidia::'||llm_model WHERE llm_model IS NOT NULL AND llm_model NOT IN('auto','none','');
UPDATE sessions SET llm_model='nvidia::'||llm_model WHERE llm_model NOT IN('auto','none','');
UPDATE settings SET key='#teacher_stats:nvidia::'||substr(key,16) WHERE substr(key,1,15)='#teacher_stats:';
UPDATE specialists SET teachers=(SELECT json_group_object(r.key, json((SELECT json_group_array(CASE WHEN m.value IN('auto','none') THEN m.value ELSE 'nvidia::'||m.value END) FROM json_each(r.value) m))) FROM json_each(specialists.teachers) r) WHERE teachers<>'{}';
