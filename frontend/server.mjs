import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PUBLIC_DIR = path.join(__dirname, 'public');
const PORT = Number(process.env.PORT || 3218);
const BACKEND_HOST = process.env.BACKEND_HOST || '127.0.0.1';
const BACKEND_PORT = Number(process.env.BACKEND_PORT || 8792);

const backendAgent = new http.Agent({
  keepAlive: true,
  maxSockets: 32,
  maxFreeSockets: 16,
  keepAliveMsecs: 30_000,
});

const MIME_TYPES = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.mjs': 'application/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.webp': 'image/webp',
  '.ico': 'image/x-icon',
  '.woff2': 'font/woff2',
};

const COMPRESSIBLE_EXTS = new Set(['.html', '.css', '.js', '.mjs', '.json', '.svg']);
const IMMUTABLE_MEDIA_EXTS = new Set(['.jpg', '.jpeg', '.png', '.webp', '.ico', '.woff2']);

// High-speed in-memory static asset cache keyed by file path + mtimeMs + size
const staticCache = new Map();

// Synthetic small banking sample pack for 1-click real end-to-end backend testing
const SYNTHETIC_SAMPLE_PACK = {
  company: '赣州竹海生态新材料有限公司',
  amountWan: 150,
  loanType: '普惠小微流动资金贷款',
  files: [
    {
      filename: 'M03_营业执照_赣州竹海生态新材料有限公司.txt',
      mime: 'text/plain; charset=utf-8',
      typeId: 'M03',
      content: [
        '营业执照（副本）',
        '统一社会信用代码：91360702MA3AE91K58',
        '名称：赣州竹海生态新材料有限公司',
        '类型：有限责任公司（自然人投资或控股）',
        '法定代表人：陈志明',
        '注册资本：壹仟贰佰万元整',
        '成立日期：2019年06月18日',
        '营业期限：2019年06月18日至长期',
        '住所：江西省赣州市章贡区水西产业园金竹大道16号',
        '经营范围：竹基环保复合材料研发、制造及销售；家居制品加工与国内贸易。',
      ].join('\n'),
    },
    {
      filename: 'M05_法定代表人身份证_陈志明.txt',
      mime: 'text/plain; charset=utf-8',
      typeId: 'M05',
      content: [
        '中华人民共和国居民身份证',
        '姓名：陈志明',
        '性别：男  民族：汉',
        '出生：1983年09月12日',
        '住址：江西省赣州市章贡区红旗大道66号2栋502室',
        '公民身份号码：36070219830912041X',
        '签发机关：赣州市公安局章贡分局',
        '有效期限：2020.05.10-2040.05.10',
      ].join('\n'),
    },
    {
      filename: 'M39_2025年度财务报表_赣州竹海生态新材料有限公司.csv',
      mime: 'text/csv; charset=utf-8',
      typeId: 'M39',
      content: [
        '资产负债表,,,',
        '编制单位：赣州竹海生态新材料有限公司,2025年12月31日,单位：元,',
        '资产,期末余额,负债和所有者权益,期末余额',
        '货币资金,3280000.00,短期借款,2500000.00',
        '应收账款,5420000.00,应付账款,3160000.00',
        '存货,4650000.00,其他应付款,640000.00',
        '流动资产合计,13850000.00,流动负债合计,6300000.00',
        '固定资产,8950000.00,长期借款,1500000.00',
        '资产总计,23600000.00,负债合计,7800000.00',
        ',,所有者权益合计,15800000.00',
        '利润表,,,',
        '编制单位：赣州竹海生态新材料有限公司,2025年度,单位：元,',
        '项目,本期金额,上期金额,',
        '一、营业收入,28650000.00,24120000.00,',
        '减：营业成本,21840000.00,18550000.00,',
        '三、营业利润,3180000.00,2560000.00,',
        '四、净利润,2720000.00,2190000.00,',
      ].join('\n'),
    },
    {
      filename: 'M11_建设银行企业结算账户流水_赣州竹海生态新材料有限公司.csv',
      mime: 'text/csv; charset=utf-8',
      typeId: 'M11',
      content: [
        '中国建设银行企业活期账户交易明细,,,,,,',
        '账户名称：赣州竹海生态新材料有限公司,账号：36050181015000001892,币种：人民币,,,,',
        '交易日期,摘要,借方发生额,贷方发生额,账户余额,对方户名,对方账号',
        '2025-10-12,货款结算,0.00,1280000.00,2460000.00,江西森源家居制品有限公司,360012509000551201',
        '2025-10-25,原材料采购,650000.00,0.00,1810000.00,赣南竹业供应链有限公司,360701990210883412',
        '2025-11-08,货款回笼,0.00,1640000.00,3450000.00,广东绿建装饰工程有限公司,440501680012994301',
        '2025-11-20,发放工资,385000.00,0.00,3065000.00,代发工资专户,36050181015000009999',
        '2025-12-15,货款结算,0.00,1150000.00,4215000.00,福建闽竹科技发展有限公司,350501610044882109',
        '2025-12-28,电费及税款,935000.00,0.00,3280000.00,国家金库赣州市中心支库,360700000001234567',
      ].join('\n'),
    },
  ],
};

function proxyToBackend(req, res, overridePath) {
  const targetPath = overridePath || req.url;
  const headers = { ...req.headers };
  // Preserve incoming Host (e.g. localhost:3218) so ddservice same_origin() & /local checks pass cleanly
  headers.host = req.headers.host || `localhost:${PORT}`;
  headers.connection = 'keep-alive';

  const proxyReq = http.request(
    {
      hostname: BACKEND_HOST,
      port: BACKEND_PORT,
      method: req.method,
      path: targetPath,
      headers,
      agent: backendAgent,
    },
    (proxyRes) => {
      res.writeHead(proxyRes.statusCode || 502, proxyRes.headers);
      proxyRes.pipe(res);
    },
  );

  proxyReq.on('error', (err) => {
    if (res.headersSent) {
      res.destroy(err);
      return;
    }
    const payload = JSON.stringify({
      detail: '材料处理后端服务 (127.0.0.1:8792) 暂未就绪，请稍后重试。',
      code: 'BACKEND_UNAVAILABLE',
      reason: err.code || err.message,
    });
    res.writeHead(502, {
      'Content-Type': 'application/json; charset=utf-8',
      'Content-Length': Buffer.byteLength(payload),
      'Cache-Control': 'no-store',
    });
    res.end(payload);
  });

  req.pipe(proxyReq);
}

function getStaticEntry(safePath) {
  const st = fs.statSync(safePath);
  if (!st.isFile()) return null;
  const cached = staticCache.get(safePath);
  if (cached && cached.mtimeMs === st.mtimeMs && cached.size === st.size) {
    return cached;
  }
  const ext = path.extname(safePath).toLowerCase();
  const raw = fs.readFileSync(safePath);
  const etag = `"${st.size.toString(16)}-${Math.trunc(st.mtimeMs).toString(16)}"`;
  const gzip = COMPRESSIBLE_EXTS.has(ext) && raw.length >= 512 ? zlib.gzipSync(raw, { level: 6 }) : null;
  const entry = {
    ext,
    raw,
    gzip,
    etag,
    mtimeMs: st.mtimeMs,
    size: st.size,
    contentType: MIME_TYPES[ext] || 'application/octet-stream',
  };
  staticCache.set(safePath, entry);
  return entry;
}

function serveStaticFile(req, res, targetPath) {
  let entry = null;
  try {
    entry = getStaticEntry(targetPath);
  } catch {
    entry = null;
  }
  if (!entry) return false;

  const isMedia = IMMUTABLE_MEDIA_EXTS.has(entry.ext);
  const cacheControl = isMedia
    ? 'public, max-age=3600'
    : 'no-store, no-cache, must-revalidate';

  if (isMedia && req.headers['if-none-match'] === entry.etag) {
    res.writeHead(304, {
      ETag: entry.etag,
      'Cache-Control': cacheControl,
    });
    res.end();
    return true;
  }

  const acceptsGzip = /\bgzip\b/.test(String(req.headers['accept-encoding'] || ''));
  const body = acceptsGzip && entry.gzip ? entry.gzip : entry.raw;
  const headers = {
    'Content-Type': entry.contentType,
    'Content-Length': body.length,
    ETag: entry.etag,
    'Cache-Control': cacheControl,
    Vary: 'Accept-Encoding',
  };
  if (acceptsGzip && entry.gzip) {
    headers['Content-Encoding'] = 'gzip';
  }
  res.writeHead(200, headers);
  res.end(req.method === 'HEAD' ? undefined : body);
  return true;
}

const server = http.createServer((req, res) => {
  const urlObj = new URL(req.url || '/', `http://${req.headers.host || 'localhost'}`);
  const { pathname } = urlObj;

  // 1. Proxy real v2 / v1 / local session endpoints straight to 127.0.0.1:8792
  if (
    pathname.startsWith('/api/v2') ||
    pathname.startsWith('/api/v1') ||
    pathname === '/local' ||
    pathname.startsWith('/local/')
  ) {
    return proxyToBackend(req, res);
  }

  if (pathname === '/api/health') {
    return proxyToBackend(req, res, '/health');
  }

  // 2. Synthetic sample files endpoint for 1-click real upload & extraction test
  if (pathname === '/api/workbench-samples' && req.method === 'GET') {
    const body = Buffer.from(JSON.stringify(SYNTHETIC_SAMPLE_PACK), 'utf-8');
    res.writeHead(200, {
      'Content-Type': 'application/json; charset=utf-8',
      'Content-Length': body.length,
      'Cache-Control': 'no-cache',
    });
    return res.end(body);
  }

  // 3. Static files + SPA fallback to index.html for / and /workbench
  const relPath =
    pathname === '/' || pathname === '/workbench' || pathname === '/workbench/'
      ? 'index.html'
      : decodeURIComponent(pathname).replace(/^\/+/, '');

  const safePath = path.normalize(path.join(PUBLIC_DIR, relPath));
  if (!safePath.startsWith(PUBLIC_DIR)) {
    res.writeHead(403, { 'Content-Type': 'text/plain; charset=utf-8' });
    return res.end('Forbidden');
  }

  if (serveStaticFile(req, res, safePath)) return;

  // SPA fallback only for extensionless navigation routes
  if (!path.extname(relPath)) {
    const indexFile = path.join(PUBLIC_DIR, 'index.html');
    if (serveStaticFile(req, res, indexFile)) return;
  }

  res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
  res.end('Not Found');
});

server.keepAliveTimeout = 65_000;
server.headersTimeout = 66_000;

// Listen dual-stack (:: + 127.0.0.1) so both IPv6 localhost [::1] and IPv4 127.0.0.1 hit this server
server.listen(PORT, () => {
  console.log(
    `GANZHOU_DD_WORKBENCH_READY http://localhost:${PORT}/workbench (dual-stack) -> backend http://${BACKEND_HOST}:${BACKEND_PORT}`,
  );
});
