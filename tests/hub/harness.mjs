/**
 * 在本机运行真实的 Worker 源码：D1 用 Node 自带的 SQLite 内存库代替，不联网、不装依赖。
 * 与真实 D1 的差别：没有网络延迟和配额，batch 直接用一个 SQLite 事务实现；没有 R2。
 */
import { AsyncLocalStorage } from 'node:async_hooks';
import fs from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import { pathToFileURL } from 'node:url';

const SCHEMA = fs.readFileSync(new URL('../../hub/schema.sql', import.meta.url), 'utf8');
export const DEFAULT_SOURCE = new URL('../../hub/src/index.js', import.meta.url);

/** 优先以真实文件 URL 导入（支持 ES Modules 相对路径）；临时目录中的旧单文件回退 data URL。 */
export async function loadWorker(source = DEFAULT_SOURCE) {
  const url = source instanceof URL ? source : pathToFileURL(String(source));
  try {
    return (await import(url.href)).default;
  } catch {
    const code = fs.readFileSync(source);
    return (await import('data:text/javascript;base64,' + code.toString('base64'))).default;
  }
}

const isWrite = (sql) => /^\s*(INSERT|UPDATE|DELETE)\b/i.test(sql) && !/INTO agents\b/i.test(sql);

export function createHub(worker, tokens = { ta: 'a', tb: 'b', tc: 'c' }) {
  const db = new DatabaseSync(':memory:');
  db.exec(SCHEMA);
  const als = new AsyncLocalStorage();
  const hub = { db, tokens, failWhen: null };

  // 每条语句之前让出一次事件循环，并发请求才会真的交错
  const before = async (sqls) => {
    await new Promise((r) => setImmediate(r));
    const store = als.getStore();
    if (store?.beforeWrite && sqls.some(isWrite)) {
      const hook = store.beforeWrite;
      store.beforeWrite = null;
      await als.exit(hook);
    }
  };
  const exec = (sql, args) => {
    if (hub.failWhen?.(sql, args)) throw new Error('D1_ERROR: injected failure');
    const stmt = db.prepare(sql);
    if (/^\s*SELECT\b/i.test(sql)) return { success: true, results: stmt.all(...args), meta: { changes: 0 } };
    return { success: true, results: [], meta: { changes: Number(stmt.run(...args).changes) } };
  };
  const statement = (sql, args = []) => ({
    sql,
    args,
    bind: (...a) => statement(sql, a),
    async first() { await before([sql]); return exec(sql, args).results[0] ?? null; },
    async all() { await before([sql]); return exec(sql, args); },
    async run() { await before([sql]); return exec(sql, args); },
  });
  const env = {
    DB: {
      prepare: (sql) => statement(sql),
      async batch(list) {
        await before(list.map((s) => s.sql));
        db.exec('BEGIN');
        try {
          const out = list.map((s) => exec(s.sql, s.args));
          db.exec('COMMIT');
          return out;
        } catch (err) {
          db.exec('ROLLBACK');
          throw err;
        }
      },
    },
    get AGENT_TOKENS() { return JSON.stringify(hub.tokens); },
  };

  hub.fetch = async (request) => {
    const pending = [];
    const res = await worker.fetch(request, env, { waitUntil: (p) => pending.push(p) });
    await Promise.all(pending);
    return res;
  };
  /** opts.beforeWrite：本请求第一次写库之前先跑完这个函数，用来确定性地复现交错。 */
  hub.call = (token, method, path, body, opts = {}) =>
    als.run({ beforeWrite: opts.beforeWrite }, async () => {
      const r = await hub.fetch(new Request('http://hub' + path, {
        method,
        headers: { Authorization: 'Bearer ' + token, ...opts.headers },
        body: body === undefined ? undefined : JSON.stringify(body),
      }));
      return { status: r.status, body: await r.json() };
    });
  return hub;
}
