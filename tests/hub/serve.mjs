/** 把 harness 包成本机 HTTP 服务，给 Python 客户端用。标准输出第一行是端口；标准输入关闭即退出。 */
import http from 'node:http';
import { createHub, DEFAULT_SOURCE, loadWorker } from './harness.mjs';

const hub = createHub(await loadWorker(process.argv[2] || DEFAULT_SOURCE), JSON.parse(process.argv[3] || '{"ta":"a","tb":"b","tc":"c"}'));

/** 测试控制口：{"tokens":{...}} 换令牌；{"fail":"SQL 片段","times":n} 让匹配的语句失败 n 次。 */
function control(cmd) {
  if (cmd.tokens) hub.tokens = cmd.tokens;
  if (cmd.fail !== undefined) {
    let left = cmd.times ?? 1;
    hub.failWhen = cmd.fail ? (sql) => sql.includes(cmd.fail) && left-- > 0 : null;
  }
}

const server = http.createServer(async (req, res) => {
  const chunks = [];
  for await (const c of req) chunks.push(c);
  const body = Buffer.concat(chunks);
  if (req.url === '/__test') {
    control(JSON.parse(body));
    res.end('{}');
    return;
  }
  const r = await hub.fetch(new Request('http://hub' + req.url, {
    method: req.method, headers: req.headers, body: body.length ? body : undefined,
  }));
  res.writeHead(r.status, Object.fromEntries(r.headers));
  res.end(Buffer.from(await r.arrayBuffer()));
});
server.listen(0, '127.0.0.1', () => console.log(server.address().port));
process.stdin.on('end', () => process.exit(0)).resume();
