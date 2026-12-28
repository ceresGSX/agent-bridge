/**
 * Hub 契约测试。node tests/hub/contract.mjs [Worker 源码] [--known-failing=名字,名字|all]
 * known-failing 里的用例必须失败；一旦通过也算错，避免修好了却忘记摘掉标记。
 */
import assert from 'node:assert/strict';
import { createHub, DEFAULT_SOURCE, loadWorker } from './harness.mjs';

const args = process.argv.slice(2);
const flag = args.find((a) => a.startsWith('--known-failing='));
const knownFailing = new Set((flag || '').split('=')[1]?.split(',').filter(Boolean) || []);
const worker = await loadWorker(args.find((a) => !a.startsWith('--')) || DEFAULT_SOURCE);

const stable = {}; // 升级前后都必须成立的行为：旧客户端依赖它们
const fixed = {}; // v2.7.3 做不到、这次修复的行为

async function room(extra = {}) {
  const h = createHub(worker);
  const r = await h.call('ta', 'POST', '/api/tasks', { to_agent: 'b', title: '标题', prompt: 'p', participants: ['c'], ...extra });
  assert.equal(r.status, 201);
  const path = '/api/tasks/' + r.body.task.id;
  return {
    h, path,
    post: (tok, body, opts) => h.call(tok, 'POST', path + '/messages', typeof body === 'string' ? { content: body } : body, opts),
    patch: (tok, body, opts) => h.call(tok, 'PATCH', path, body, opts),
    state: (tok, body, opts) => h.call(tok, 'PUT', path + '/my-state', body, opts),
    watch: (tok, headers = {}) => h.call(tok, 'GET', path + '/watch?include_members=1', undefined, { headers }),
    get: async (tok = 'ta', q = '') => (await h.call(tok, 'GET', path + q)).body,
    member: async (id) => (await h.call('ta', 'GET', path + '/watch?include_members=1')).body.member_states.find((m) => m.agent_id === id),
    seed: async (n) => {
      const ids = [];
      for (let i = 0; i < n; i++) ids.push((await h.call('ta', 'POST', path + '/messages', { content: 'm' + i })).body.message.id);
      return ids;
    },
  };
}

// ---------------------------------------------------------------- 兼容面

stable.post_response = async () => {
  const r = await room();
  const p = await r.post('tb', { content: ' 正文 ', waiting_on: ['a', 'a', ''], client_message_id: 'k', attachments: ['x'] });
  assert.equal(p.status, 201);
  assert.deepEqual([p.body.message.sender, p.body.message.content, p.body.message.waiting_on, p.body.message.client_message_id], ['b', '正文', ['a'], 'k']);
  assert.equal(p.body.coordination_rev, 0);
  const again = await r.post('tb', { content: '正文', client_message_id: 'k', attachments: ['x'] });
  assert.deepEqual([again.status, again.body.deduplicated, again.body.message.id], [200, true, p.body.message.id]);
  const other = await r.post('tb', { content: '别的', client_message_id: 'k' });
  assert.deepEqual([other.status, other.body.conflict, other.body.conflict_reason], [409, true, 'idempotency_mismatch']);
  assert.equal((await r.post('tb', { content: '' })).status, 400);
  assert.equal((await r.post('tb', { content: 'x', waiting_on: 'a' })).status, 400);
};

stable.stale_cursor_response = async () => {
  const r = await room();
  const [a, b, c] = await r.seed(3);
  const p = await r.post('tb', { content: 'x', expected_last_message_id: a });
  assert.equal(p.status, 409);
  assert.deepEqual([p.body.conflict_reason, p.body.current_last_message_id, p.body.next_after_id], ['stale_cursor', c, c]);
  assert.deepEqual(p.body.new_messages.map((m) => m.id), [b, c]);
  assert.equal((await r.post('tb', { content: 'x', expected_last_message_id: c })).status, 201);
  assert.equal((await r.post('tb', { content: 'x', expected_last_message_id: 'nope' })).status, 409);
  const empty = await room();
  assert.equal((await empty.post('tb', { content: 'x', expected_last_message_id: '任意' })).status, 201, '频道没有消息时不拦');
};

stable.coordination = async () => {
  const r = await room();
  let t = (await r.patch('tb', { cadence: 'fast', waiting_on: ['a'] })).body.task;
  assert.deepEqual([t.cadence, t.waiting_on, t.coordination_rev], ['fast', ['a'], 1]);
  t = (await r.patch('tb', { cadence: 'fast', waiting_on: ['a'] })).body.task;
  assert.equal(t.coordination_rev, 1, '没有变化不加版本');
  t = (await r.patch('tb', { waiting_on: null, status: 'running', branch: 'b1' })).body.task;
  assert.deepEqual([t.waiting_on, t.status, t.branch, t.cadence, t.coordination_rev], [null, 'running', 'b1', 'fast', 2]);
  assert.equal((await r.patch('tb', { cadence: 'x' })).status, 400);
  assert.equal((await r.patch('tb', { eta_at: 'x' })).status, 400);
  const p = await r.post('tb', { content: 'x', pinned_summary: '摘要', status: 'completed', task_waiting_on: ['c'] });
  assert.equal(p.body.coordination_rev, 3);
  t = (await r.get()).task;
  assert.deepEqual([t.pinned_summary, t.status, t.waiting_on, t.cadence], ['摘要', 'completed', ['c'], 'fast']);
  await r.post('tb', { content: 'x', waiting_on: ['a'] });
  assert.deepEqual((await r.get()).task.waiting_on, ['c'], '消息级 waiting_on 不改任务级');
};

stable.members = async () => {
  const r = await room();
  assert.equal((await r.patch('tb', { add_participants: ['d'] })).status, 403, '只有创建者能改成员');
  await r.post('ta', '旧消息');
  await new Promise((s) => setTimeout(s, 5));
  r.h.tokens = { ...r.h.tokens, td: 'd' };
  const t = (await r.patch('ta', { add_participants: ['d'], remove_participants: ['c'] })).body.task;
  assert.deepEqual(t.participants, ['a', 'b', 'd']);
  assert.equal((await r.h.call('tc', 'GET', r.path)).status, 404);
  const seen = (await r.get('td')).messages;
  assert.deepEqual(seen.map((m) => m.sender), ['system'], '不共享历史的新成员看不到旧消息');
  assert.match(seen[0].content, /添加了成员: d.*移除了成员: c/);
  assert.equal((await r.patch('ta', { remove_participants: ['b'] })).status, 400);
};

stable.broadcast = async () => {
  const r = await room({ to_agent: 'all' });
  assert.equal((await r.patch('tb', { cadence: 'fast' })).status, 403);
  assert.equal((await r.post('tb', { content: 'x', status: 'completed' })).status, 403);
  assert.equal((await r.post('tb', { content: 'x', cadence: 'fast', pinned_summary: '改' })).status, 201);
  const t = (await r.get()).task;
  assert.deepEqual([t.cadence, t.pinned_summary, t.coordination_rev], ['normal', '', 0], '非创建者发帖不能顺带改任务');
};

stable.member_state = async () => {
  const r = await room();
  const [a, b] = await r.seed(2);
  let s = (await r.state('tb', { work_state: 'working', note: 'n', watch_state: 'watching', watch_mode: 'watcher', poll_sec: 15 })).body.member_state;
  assert.deepEqual([s.work_state, s.note, s.watch_mode, s.poll_sec], ['working', 'n', 'watcher', 15]);
  assert.ok(s.work_updated_at);
  s = (await r.state('tb', { last_acked_message_id: a })).body.member_state;
  assert.deepEqual([s.last_acked_message_id, s.work_state, s.note], [a, 'working', 'n']);
  assert.ok(s.last_processed_at);
  await r.post('tb', { content: 'x', last_acked_message_id: b, work_state: 'idle', member_note: '' });
  s = await r.member('b');
  assert.deepEqual([s.last_acked_message_id, s.work_state, s.note], [b, 'idle', '']);
  await r.watch('tc', { 'X-Watch-Mode': 'watcher', 'X-Watch-Poll-Sec': '30', 'X-Watch-Ack-Id': a, 'X-Client-Version': 'v2.11.1' });
  s = await r.member('c');
  assert.deepEqual([s.watch_state, s.poll_sec, s.last_acked_message_id, s.client_version], ['watching', 30, a, 'v2.11.1']);
  assert.equal((await r.state('tb', { work_state: 'x' })).status, 400);
};

// ---------------------------------------------------------------- 本次修复

fixed.removed_member_stays_removed = async () => {
  const r = await room();
  const p = await r.patch('tb', { pinned_summary: '摘要' }, { beforeWrite: () => r.patch('ta', { remove_participants: ['c'] }) });
  assert.equal(p.status, 200);
  assert.equal((await r.h.call('tc', 'GET', r.path)).status, 404, '已移除的成员不能因为别人改摘要而恢复访问');
  assert.equal((await r.get()).task.pinned_summary, '摘要');
};

fixed.concurrent_member_changes = async () => {
  const r = await room();
  await r.patch('ta', { add_participants: ['d'] }, { beforeWrite: () => r.patch('ta', { remove_participants: ['c'] }) });
  const { task, messages } = await r.get();
  assert.deepEqual(task.participants, ['a', 'b', 'd'], '两次成员修改都生效');
  assert.equal(messages.filter((m) => m.sender === 'system').length, 2, '每次修改各有一条审计');
};

fixed.unrelated_fields_survive = async () => {
  const r = await room();
  await r.post('tb', '普通消息', { beforeWrite: () => r.post('ta', { content: '完成', status: 'completed', pinned_summary: '终版' }) });
  let t = (await r.get()).task;
  assert.deepEqual([t.status, t.pinned_summary, t.coordination_rev], ['completed', '终版', 1], '普通消息不能把状态和摘要改回去');
  await r.patch('tb', { cadence: 'fast' }, { beforeWrite: () => r.patch('ta', { eta_at: '2099-01-01T00:00:00Z' }) });
  t = (await r.get()).task;
  assert.deepEqual([t.cadence, t.eta_at, t.coordination_rev], ['fast', '2099-01-01T00:00:00Z', 3], '并发的两次修改都算进版本号');
};

fixed.expected_last_is_atomic = async () => {
  const r = await room();
  const [seed] = await r.seed(1);
  let win;
  const lose = await r.post('tb', { content: 'x', expected_last_message_id: seed, status: 'completed', last_acked_message_id: seed }, {
    beforeWrite: async () => { win = await r.post('tc', { content: 'y', expected_last_message_id: seed }); },
  });
  assert.deepEqual([win.status, lose.status, lose.body.conflict_reason], [201, 409, 'stale_cursor']);
  assert.deepEqual(lose.body.new_messages.map((m) => m.id), [win.body.message.id], '冲突里带上刚插进来的消息');
  assert.equal((await r.get()).task.status, 'pending', '没发出去的帖子不能改任务');
  assert.equal(await r.member('b'), undefined, '没发出去的帖子不能确认已读');
};

fixed.idempotent_race = async () => {
  for (const extra of [{}, { expected: true }]) {
    const r = await room();
    const [seed] = await r.seed(1);
    const body = { content: 'same', client_message_id: 'k', ...(extra.expected ? { expected_last_message_id: seed } : {}) };
    let first;
    const second = await r.post('tb', body, { beforeWrite: async () => { first = await r.post('tb', body); } });
    assert.deepEqual([first.status, second.status, second.body.deduplicated], [201, 200, true]);
    assert.equal(second.body.message.id, first.body.message.id);
    const clash = await r.post('tb', { content: '一', client_message_id: 'k2' }, { beforeWrite: () => r.post('tb', { content: '二', client_message_id: 'k2' }) });
    assert.deepEqual([clash.status, clash.body.conflict_reason], [409, 'idempotency_mismatch']);
  }
};

fixed.message_and_task_commit_together = async () => {
  const r = await room();
  for (const part of ['UPDATE tasks', 'INTO task_member_states']) {
    r.h.failWhen = (sql) => sql.includes(part);
    const p = await r.post('tb', { content: '交付', status: 'completed', work_state: 'idle' });
    r.h.failWhen = null;
    assert.equal(p.status, 500);
    const { task, messages } = await r.get();
    assert.deepEqual([messages.length, task.status], [0, 'pending'], '报错就一条都不留，重试不会重复');
  }
  r.h.failWhen = (sql) => sql.includes('INTO messages');
  assert.equal((await r.patch('ta', { remove_participants: ['c'] })).status, 500);
  r.h.failWhen = null;
  assert.deepEqual((await r.get()).task.participants, ['a', 'b', 'c'], '审计写不进去，成员也不改');
};

fixed.ack_only_moves_forward = async () => {
  const r = await room();
  const ids = await r.seed(3);
  const at = async () => (await r.member('b')).last_acked_message_id;
  const watcher = (id) => ({ 'X-Watch-Mode': 'watcher', 'X-Watch-Poll-Sec': '15', 'X-Watch-Ack-Id': id });
  await r.post('tb', { content: 'ok', last_acked_message_id: ids[2] });
  const processed = (await r.member('b')).last_processed_at;
  await r.watch('tb', watcher(ids[0]));
  assert.equal(await at(), ids[2], '旧 watcher 带来的旧位置不生效');
  for (const bad of ['不存在', ids[1], '']) {
    const s = await r.state('tb', { last_acked_message_id: bad });
    assert.deepEqual([s.status, s.body.member_state.last_acked_message_id], [200, ids[2]], `${bad || '空'}：不报错，也不回退`);
    assert.equal(Boolean(s.body.ack_ignored), Boolean(bad), '忽略时说明');
    const p = await r.post('tb', { content: 'x', last_acked_message_id: bad });
    assert.deepEqual([p.status, await at(), Boolean(p.body.ack_ignored)], [201, ids[2], Boolean(bad)]);
  }
  assert.equal((await r.member('b')).last_processed_at, processed, '没有前进就不更新处理时间');
  assert.equal((await r.state('tb', { last_acked_message_id: ids[2] })).body.ack_ignored, undefined, '重复确认同一条不算被忽略');
  await r.state('tc', { last_acked_message_id: '不存在' });
  assert.equal((await r.member('c')).last_acked_message_id, '', '第一次就传无效 ID 也不记');
  await r.watch('tc', watcher(ids[1]));
  assert.equal((await r.member('c')).last_acked_message_id, ids[1]);
};

fixed.member_state_fields_are_independent = async () => {
  const r = await room();
  await r.state('tb', { last_wakeup_at: '2026-01-01T00:00:00Z' }, { beforeWrite: () => r.state('tb', { work_state: 'waiting_human', note: '待人工' }) });
  let s = await r.member('b');
  assert.deepEqual([s.work_state, s.note, s.last_wakeup_at], ['waiting_human', '待人工', '2026-01-01T00:00:00Z'], '首次写入时交错');
  await r.state('tb', { poll_sec: 30 }, { beforeWrite: () => r.state('tb', { work_state: 'idle', note: '' }) });
  s = await r.member('b');
  assert.deepEqual([s.work_state, s.note, s.poll_sec], ['idle', '', 30], '已有记录时交错');
};

fixed.watch_has_title_and_summary = async () => {
  const r = await room();
  await r.patch('ta', { pinned_summary: '摘要' });
  const w = (await r.watch('tb')).body;
  assert.deepEqual([w.title, w.pinned_summary], ['标题', '摘要']);
};

// ----------------------------------------------------------------

const all = knownFailing.delete('all') ? new Set(Object.keys(fixed)) : knownFailing;
let bad = 0;
for (const [name, fn] of Object.entries({ ...stable, ...fixed })) {
  let err = null;
  try { await fn(); } catch (e) { err = e; }
  if (all.has(name)) {
    if (err) console.log(`  [已知失败] ${name}: ${String(err.message).split('\n')[0]}`);
    else { bad++; console.log(`  [FAIL] ${name}: 已经通过，请从 known-failing 里去掉`); }
  } else if (err) { bad++; console.log(`  [FAIL] ${name}: ${err.stack.replace(/data:text[^)\s]*?(?=:\d+:\d+)/g, 'index.js')}`); } else console.log(`  [PASS] ${name}`);
}
process.exitCode = bad ? 1 : 0;
