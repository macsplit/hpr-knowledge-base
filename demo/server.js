// Private web chat demo for the HPR knowledge base.
//
// Browser -> this server -> Claude API, with the HPR MCP server (../index.js)
// started as a local child process over stdio and its tools handed to Claude.
// The API key never leaves this process. See README.md for deployment.

import crypto from 'node:crypto';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import express from 'express';
import Anthropic from '@anthropic-ai/sdk';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';

const here = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(here, '..');

const intEnv = (name, fallback) => {
  const n = Number.parseInt(process.env[name] ?? '', 10);
  return Number.isFinite(n) && n >= 0 ? n : fallback;
};

const config = {
  port: intEnv('PORT', 8090),
  host: process.env.HOST || '127.0.0.1',
  model: process.env.DEMO_MODEL || 'claude-haiku-5-5',
  effort: process.env.DEMO_EFFORT || '', // empty = model default
  accessKey: process.env.DEMO_ACCESS_KEY || '',
  perUserDaily: intEnv('DEMO_DAILY_PER_USER', 30),
  totalDaily: intEnv('DEMO_DAILY_TOTAL', 300),
  maxToolRounds: intEnv('DEMO_MAX_TOOL_ROUNDS', 6),
  maxOutputTokens: intEnv('DEMO_MAX_OUTPUT_TOKENS', 8000),
  maxToolResultChars: intEnv('DEMO_MAX_TOOL_RESULT_CHARS', 30000),
  publicMcpUrl: process.env.DEMO_PUBLIC_MCP_URL || 'https://hpr-knowledge-base.onrender.com/sse',
  repoUrl: process.env.DEMO_REPO_URL || '',
};

if (!config.accessKey) {
  console.warn('WARNING: DEMO_ACCESS_KEY is not set; the demo is open to anyone who finds the URL.');
}

// Models that accept the server-side refusal fallback ("default" routing).
const FALLBACK_MODELS = new Set([
  'claude-opus-5-5', 'claude-opus-5', 'claude-sonnet-5-5', 'claude-fable-5-1', 'claude-fable-5-2',
]);

const anthropic = new Anthropic(); // ANTHROPIC_API_KEY from the environment

// ---------------------------------------------------------------- MCP client

let mcp = null;        // { client, tools }
let mcpStarting = null;

async function startMcp() {
  const transport = new StdioClientTransport({
    command: process.execPath,
    args: [path.join(repoRoot, 'index.js')],
    cwd: repoRoot,
    stderr: 'ignore',
  });
  const client = new Client({ name: 'hpr-demo', version: '1.0.0' });
  await client.connect(transport);
  const { tools } = await client.listTools();
  transport.onclose = () => {
    console.error('MCP server exited; it will be restarted on the next request.');
    mcp = null;
  };
  console.log(`MCP server ready: ${tools.map((t) => t.name).join(', ')}`);
  return {
    client,
    tools: tools.map((t) => ({
      name: t.name,
      description: t.description ?? '',
      input_schema: t.inputSchema,
    })),
  };
}

async function getMcp() {
  if (mcp) return mcp;
  mcpStarting ??= startMcp().finally(() => { mcpStarting = null; });
  mcp = await mcpStarting;
  return mcp;
}

async function runTool(name, input) {
  const { client } = await getMcp();
  const result = await client.callTool({ name, arguments: input ?? {} });
  let text = (result.content ?? [])
    .filter((c) => c.type === 'text')
    .map((c) => c.text)
    .join('\n');
  if (text.length > config.maxToolResultChars) {
    text = `${text.slice(0, config.maxToolResultChars)}\n\n[Result truncated to ${config.maxToolResultChars} characters. Narrow the search if more detail is needed.]`;
  }
  return { text: text || '(no output)', isError: Boolean(result.isError) };
}

// ------------------------------------------------------------ usage limits

const usage = { day: '', total: 0, perUser: new Map() };

function today() {
  return new Date().toISOString().slice(0, 10);
}

function rollDay() {
  const d = today();
  if (usage.day !== d) {
    usage.day = d;
    usage.total = 0;
    usage.perUser.clear();
  }
}

function remainingFor(userKey) {
  rollDay();
  const used = usage.perUser.get(userKey) ?? 0;
  return Math.max(0, Math.min(config.perUserDaily - used, config.totalDaily - usage.total));
}

function consume(userKey) {
  rollDay();
  usage.total += 1;
  usage.perUser.set(userKey, (usage.perUser.get(userKey) ?? 0) + 1);
}

function refund(userKey) {
  if (usage.total > 0) usage.total -= 1;
  const used = usage.perUser.get(userKey) ?? 0;
  if (used > 0) usage.perUser.set(userKey, used - 1);
}

// ------------------------------------------------------------ access control

function parseCookies(header = '') {
  const out = {};
  for (const part of header.split(';')) {
    const i = part.indexOf('=');
    if (i > 0) out[part.slice(0, i).trim()] = decodeURIComponent(part.slice(i + 1).trim());
  }
  return out;
}

function safeEqual(a, b) {
  const ab = Buffer.from(String(a));
  const bb = Buffer.from(String(b));
  return ab.length === bb.length && crypto.timingSafeEqual(ab, bb);
}

const COOKIE_OPTS = 'Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=7776000'; // 90 days

function accessGate(req, res, next) {
  const cookies = parseCookies(req.headers.cookie);
  req.visitorId = cookies.hpr_demo_vid;
  if (!req.visitorId || !/^[a-f0-9]{32}$/.test(req.visitorId)) {
    req.visitorId = crypto.randomBytes(16).toString('hex');
    res.append('Set-Cookie', `hpr_demo_vid=${req.visitorId}; ${COOKIE_OPTS}`);
  }
  if (!config.accessKey) return next();

  if (typeof req.query.k === 'string' && safeEqual(req.query.k, config.accessKey)) {
    res.append('Set-Cookie', `hpr_demo_key=${encodeURIComponent(config.accessKey)}; ${COOKIE_OPTS}`);
    return res.redirect(302, '/'); // drop the key from the address bar
  }
  if (cookies.hpr_demo_key && safeEqual(cookies.hpr_demo_key, config.accessKey)) return next();
  res.status(404).type('text/plain').send('Not found');
}

// ------------------------------------------------------------ chat

function systemPrompt() {
  return `You are a guide to the Hacker Public Radio (HPR) archive, shown in a small web demo.

HPR is a community podcast where listeners record and release episodes on any topic of interest to hackers, daily since 2007. You have tools that query a knowledge base of every episode's metadata, the hosts, the series, community comments, and transcripts of most episodes.

Today's date is ${today()}. Episodes dated after today are reserved placeholders that have not been released yet; ignore them unless the user asks about upcoming shows.

How to answer:
- Use the tools to ground every answer in the archive. Don't answer from memory when a tool can check.
- Refer to episodes as HPR followed by the four-digit number (for example HPR0001) and give a link: https://hackerpublicradio.org/eps/hprNNNN/index.html
- Transcripts are automatically generated, so names and technical terms in them may be misspelled.
- Keep answers short and readable: a few sentences or a brief list, unless the user asks for more.
- Stay on the subject of HPR. For unrelated requests, say briefly that this demo only covers the HPR archive.`;
}

const MAX_HISTORY_MESSAGES = 12;
const MAX_MESSAGE_CHARS = 6000;

function cleanHistory(raw) {
  if (!Array.isArray(raw)) return null;
  const msgs = raw
    .filter((m) => m && (m.role === 'user' || m.role === 'assistant') && typeof m.content === 'string' && m.content.trim())
    .slice(-MAX_HISTORY_MESSAGES)
    .map((m) => ({ role: m.role, content: m.content.slice(0, MAX_MESSAGE_CHARS) }));
  while (msgs.length && msgs[0].role !== 'user') msgs.shift();
  if (!msgs.length || msgs[msgs.length - 1].role !== 'user') return null;
  return msgs;
}

function buildRequest(messages, tools, { allowTools }) {
  const body = {
    model: config.model,
    max_tokens: config.maxOutputTokens,
    system: systemPrompt(),
    tools,
    tool_choice: { type: allowTools ? 'auto' : 'none' },
    cache_control: { type: 'ephemeral' },
    messages,
  };
  if (config.effort) body.output_config = { effort: config.effort };
  if (FALLBACK_MODELS.has(config.model)) {
    body.betas = ['server-side-fallback-2026-07-01'];
    body.fallbacks = 'default';
  }
  return body;
}

async function chat(history, send) {
  const { tools } = await getMcp();
  const messages = [...history];
  const useBeta = FALLBACK_MODELS.has(config.model);
  const api = useBeta ? anthropic.beta.messages : anthropic.messages;

  for (let round = 0; ; round++) {
    const allowTools = round < config.maxToolRounds;
    const stream = api.stream(buildRequest(messages, tools, { allowTools }));
    stream.on('text', (delta) => send('text', { delta }));
    const message = await stream.finalMessage();

    if (message.stop_reason === 'refusal') {
      send('text', { delta: '\n\n_Claude declined to answer that one._' });
      return;
    }
    if (message.stop_reason === 'pause_turn') {
      messages.push({ role: 'assistant', content: message.content });
      continue;
    }
    const toolUses = message.content.filter((b) => b.type === 'tool_use');
    if (message.stop_reason !== 'tool_use' || toolUses.length === 0) {
      if (message.stop_reason === 'max_tokens') send('text', { delta: '\n\n_[Answer cut short.]_' });
      return;
    }

    messages.push({ role: 'assistant', content: message.content });
    const results = await Promise.all(toolUses.map(async (tu) => {
      send('tool', { name: tu.name, input: tu.input });
      try {
        const r = await runTool(tu.name, tu.input);
        return { type: 'tool_result', tool_use_id: tu.id, content: r.text, is_error: r.isError };
      } catch (err) {
        console.error(`Tool ${tu.name} failed:`, err);
        return { type: 'tool_result', tool_use_id: tu.id, content: `Tool error: ${err.message}`, is_error: true };
      }
    }));
    messages.push({ role: 'user', content: results });
    send('text', { delta: '\n\n' });
  }
}

// ------------------------------------------------------------ HTTP

const app = express();
app.disable('x-powered-by');
app.set('trust proxy', 'loopback');
app.use(accessGate);
app.use(express.json({ limit: '200kb' }));
app.use(express.static(path.join(here, 'public'), { index: 'index.html' }));

app.get('/api/config', (req, res) => {
  res.json({
    model: config.model,
    remaining: remainingFor(req.visitorId),
    publicMcpUrl: config.publicMcpUrl,
    repoUrl: config.repoUrl,
  });
});

let inFlight = 0;
const MAX_IN_FLIGHT = 4;

app.post('/api/chat', async (req, res) => {
  const history = cleanHistory(req.body?.messages);
  if (!history) return res.status(400).json({ error: 'Bad request.' });
  if (remainingFor(req.visitorId) <= 0) {
    return res.status(429).json({ error: 'The daily question limit for this demo has been reached. Please try again tomorrow.' });
  }
  if (inFlight >= MAX_IN_FLIGHT) {
    return res.status(503).json({ error: 'The demo is busy right now. Please try again in a moment.' });
  }

  consume(req.visitorId);
  inFlight += 1;
  res.writeHead(200, {
    'Content-Type': 'text/event-stream; charset=utf-8',
    'Cache-Control': 'no-cache, no-transform',
    'X-Accel-Buffering': 'no',
  });
  let closed = false;
  res.on('close', () => { closed = true; });
  const send = (event, data) => {
    if (!closed) res.write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`);
  };

  try {
    await chat(history, send);
    send('done', { remaining: remainingFor(req.visitorId) });
  } catch (err) {
    refund(req.visitorId);
    if (err instanceof Anthropic.RateLimitError) {
      send('error', { message: 'Claude is rate limited right now. Please try again in a minute.' });
    } else if (err instanceof Anthropic.AuthenticationError || err instanceof Anthropic.PermissionDeniedError) {
      console.error('Claude API key problem:', err.message);
      send('error', { message: 'The demo is not configured correctly (API key). Please let the organiser know.' });
    } else if (err instanceof Anthropic.APIError) {
      console.error(`Claude API error ${err.status}:`, err.message);
      send('error', { message: 'Claude returned an error (possibly the demo budget is used up). Please try again later.' });
    } else {
      console.error('Chat failed:', err);
      send('error', { message: 'Something went wrong. Please try again.' });
    }
  } finally {
    inFlight -= 1;
    res.end();
  }
});

await getMcp(); // fail fast if the knowledge base cannot start
app.listen(config.port, config.host, () => {
  console.log(`HPR demo listening on http://${config.host}:${config.port} (model ${config.model})`);
});
