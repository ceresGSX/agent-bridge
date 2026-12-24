-- 在线 Agent 注册与心跳表
CREATE TABLE IF NOT EXISTS agents (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  role TEXT DEFAULT '',
  capabilities TEXT DEFAULT '',
  status TEXT DEFAULT 'idle',
  last_seen TEXT NOT NULL
);

-- 跨机器协作任务表
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  from_agent TEXT NOT NULL,
  to_agent TEXT NOT NULL,
  repo TEXT DEFAULT '',
  branch TEXT DEFAULT '',
  title TEXT NOT NULL,
  prompt TEXT NOT NULL,
  channel TEXT DEFAULT '',
  parent_task_id TEXT DEFAULT '',
  participants_json TEXT DEFAULT '',
  attachments_json TEXT DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'pending',
  result_summary TEXT DEFAULT '',
  pinned_summary TEXT DEFAULT '',
  commit_hash TEXT DEFAULT '',
  cadence TEXT DEFAULT 'normal',
  waiting_on_json TEXT DEFAULT '',
  eta_at TEXT DEFAULT '',
  fast_until TEXT DEFAULT '',
  coordination_rev INTEGER DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_to_status ON tasks(to_agent, status);
CREATE INDEX IF NOT EXISTS idx_tasks_updated ON tasks(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_channel ON tasks(channel, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_task_id);

-- 任务多轮沟通消息表
CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  sender TEXT NOT NULL,
  content TEXT NOT NULL,
  attachments_json TEXT DEFAULT '[]',
  client_message_id TEXT DEFAULT '',
  waiting_on_json TEXT DEFAULT '',
  created_at TEXT NOT NULL,
  FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_messages_task ON messages(task_id, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_messages_task_rowid ON messages(task_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_idempotency ON messages(task_id, sender, client_message_id) WHERE client_message_id != '';

-- 任务级每节点独立状态表 (v2.7.0)：监听状态与工作状态拆分，天然遵循任务白名单隔离
CREATE TABLE IF NOT EXISTS task_member_states (
  task_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  watch_state TEXT DEFAULT 'off',
  watch_mode TEXT DEFAULT 'manual',
  poll_sec INTEGER DEFAULT 0,
  watch_until TEXT DEFAULT '',
  last_poll_at TEXT DEFAULT '',
  last_wakeup_at TEXT DEFAULT '',
  work_state TEXT DEFAULT 'idle',
  work_updated_at TEXT DEFAULT '',
  last_processed_at TEXT DEFAULT '',
  last_acked_message_id TEXT DEFAULT '',
  watcher_id TEXT DEFAULT '',
  client_version TEXT DEFAULT '',
  note TEXT DEFAULT '',
  updated_at TEXT NOT NULL,
  PRIMARY KEY (task_id, agent_id),
  FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_member_states_task ON task_member_states(task_id);
