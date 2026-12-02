import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdir, writeFile } from 'node:fs/promises';
import { once } from 'node:events';
import { setTimeout as pause } from 'node:timers/promises';

const { FEVER_LAB_URL: base, FEVER_LAB_READER: reader, FEVER_LAB_PROFILE: profile, FEVER_LAB_OUTPUT: output,
  FEVER_LAB_DEBUG_PORT: port, FEVER_LAB_USER: user, FEVER_LAB_PASSWORD: password } = process.env;
const titles = { same: 'Shared Article', read: 'Desktop Read Article', control: 'Unchanged Article', online: 'Online Control Article' };
const result = { complete: false, checkpoints: {} };
const refreshButton = 'nav button[title^="Refresh"], nav button[aria-label^="Refresh"], nav button:has([data-icon-name="Refresh"])';

async function until(description, check, ms = 16000) {
  const deadline = Date.now() + ms;
  let lastError;
  while (Date.now() < deadline) {
    try { const value = await check(); if (value) return value; } catch (error) { lastError = error; }
    await pause(220);
  }
  throw new Error(`${description}${lastError ? `: ${lastError.message}` : ''}`);
}

async function lab(path) {
  const response = await fetch(base + path, { signal: AbortSignal.timeout(7000) });
  if (!response.ok) throw new Error(`${path.split('?')[0]} returned ${response.status}`);
  return response.json();
}

async function renderer() {
  const reply = await fetch(`http://127.0.0.1:${port}/json/list`, { signal: AbortSignal.timeout(2500) });
  const target = (await reply.json()).find(page => page.type === 'page' && page.url.startsWith('file:') && page.url.includes('app.asar'));
  if (!target) return null;
  const socket = new WebSocket(target.webSocketDebuggerUrl);
  await once(socket, 'open');
  let id = 0;
  const callbacks = new Map();
  socket.addEventListener('message', ({ data }) => {
    const message = JSON.parse(data);
    const callback = callbacks.get(message.id);
    if (!callback) return;
    callbacks.delete(message.id);
    if (message.error) callback.reject(new Error(message.error.message));
    else callback.resolve(message.result);
  });
  const send = (method, params = {}) => new Promise((resolve, reject) => {
    callbacks.set(++id, { resolve, reject });
    socket.send(JSON.stringify({ id, method, params }));
  });
  const evaluate = async expression => {
    const payload = await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
    if (payload.exceptionDetails) throw new Error(payload.exceptionDetails.text);
    return payload.result.value;
  };
  return { send, evaluate, close: () => socket.close() };
}

function startReader() {
  return spawn(reader, [`--user-data-dir=${profile}`, `--remote-debugging-port=${port}`, '--remote-debugging-address=127.0.0.1',
    '--lang=en-US', '--disable-gpu', '--no-sandbox', '--disable-background-networking'], { stdio: 'ignore' });
}

async function stopReader(child) {
  if (!child || child.exitCode !== null || child.signalCode !== null) return;
  const exited = once(child, 'exit');
  child.kill('SIGTERM');
  await Promise.race([exited, pause(4500)]);
  if (child.exitCode === null && child.signalCode === null) throw new Error('Reader did not stop cleanly');
}

async function clickText(page, text, selector = 'button') {
  return page.evaluate(`(() => {
    const node = [...document.querySelectorAll(${JSON.stringify(selector)})]
      .find(el => el.getClientRects().length && !el.disabled && [el.innerText, el.textContent, el.title,
        el.getAttribute('aria-label'), el.getAttribute('data-content')].some(value =>
        value?.trim().split(/\\s+/).join(' ').replace(/ xx$/, '') === ${JSON.stringify(text)}));
    if (!node) return false;
    node.click(); return true;
  })()`);
}

async function clickSelector(page, selector) {
  return page.evaluate(`(() => {const el = document.querySelector(${JSON.stringify(selector)}); if (!el || el.disabled) return false; el.click(); return true;})()`);
}

async function seedClient(page) {
  await until('Blank Fluent library', () => page.evaluate('document.body.innerText.includes("No articles")'));
  result.initial_client_empty = true;
  await until('Open Settings', () => clickSelector(page, 'button[title="Settings"]'));
  await until('Service tab', async () => (await clickSelector(page, 'button[data-content^="Service "], button:has([data-icon-name="CloudImportExport"])')) ||
    (await clickText(page, 'Service', 'button, [role="tab"]')), 5000);
  await until('Service dropdown', () => clickSelector(page, '[role="combobox"]'));
  await until('Fever option', () => clickText(page, 'Fever API', '[role="option"], button, span'));
  for (const [name, value] of Object.entries({ endpoint: base + '/fever', username: user, password })) {
    await until(`${name} field`, () => page.evaluate(`(() => {const el=document.querySelector('input[name="${name}"]');if(!el)return false;el.focus();return true;})()`));
    await page.send('Input.insertText', { text: value });
  }
  await until('Confirm Fever settings', () => clickText(page, 'Confirm'));
  await until('Fever sync reaches backend', async () => (await lab('/events')).some(row => row.query_fields.includes('items')));
  await until('Exit settings', () => clickSelector(page, 'button[title="Exit settings"]'));
}

async function readerRows(page) {
  return page.evaluate(`Object.fromEntries(Object.entries(${JSON.stringify(titles)}).map(([key, title]) => {
    const heading = [...document.querySelectorAll('.title')].find(node => node.getClientRects().length && node.textContent.trim() === title);
    let card = heading?.parentElement;
    for (let i = 0; card && !card.querySelector('.info') && i < 5; i++) card = card.parentElement;
    const info = card?.querySelector('.info');
    return [key, info ? {read:!info.querySelector('.read-indicator'), star:!!info.querySelector('.starred-indicator')} : null];
  }))`);
}

async function act(page, key, label) {
  await until(`${key} card focus`, () => page.evaluate(`(() => {
    const h=[...document.querySelectorAll('.title')].find(e=>e.getClientRects().length && e.textContent.trim()===${JSON.stringify(titles[key])});
    const card=h?.closest('[data-iid]');
    if(!card)return false;
    card.scrollIntoView({block:'nearest'});
    card.focus({preventScroll:true});
    if(document.activeElement!==card){card.tabIndex=0;card.focus({preventScroll:true});}
    return document.activeElement===card;
  })()`));
  const ch = label === 'Star' ? 'S' : 'M';
  const keys = { key: ch.toLowerCase(), code: 'Key' + ch, windowsVirtualKeyCode: ch.charCodeAt(0) };
  await page.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', ...keys });
  await page.send('Input.dispatchKeyEvent', { type: 'keyUp', ...keys });
}

async function checkpoint(page, name) {
  const client = await until('Four visible article rows', async () => {
    const rows = await readerRows(page);
    return Object.values(rows).length === 4 && Object.values(rows).every(Boolean) ? rows : null;
  });
  const server = await lab('/observe');
  result.checkpoints[name] = { utc: new Date().toISOString(), client, server };
  return result.checkpoints[name];
}

function expect(predicate, reason) {
  if (!predicate) throw new Error(reason);
}

function checked(state, read, star) {
  return state?.read === read && state?.star === star;
}

await mkdir(profile, { recursive: true });
result.article_actions = 'Focused native card keyboard shortcuts S/M, without opening articles';
let child;
let page;
try {
  child = startReader();
  page = await until('Fluent Renderer', renderer);
  try {
    await seedClient(page);
    result.connection_setup = 'Native settings form';
  } catch (error) {
    if (error.message !== 'Service tab' || !result.initial_client_empty) throw error;
    result.connection_setup = 'Native preference bridge, then app restart and native Refresh';
    result.service_tab_labels = await page.evaluate(`Array.from(document.querySelectorAll('[role="tab"]')).slice(0,10)
      .map(el => ({content:el.getAttribute('data-content'), visible:!!el.getClientRects().length,
                  label:el.getAttribute('aria-label')}))`);
    const configs = { type: 1, endpoint: base + '/fever', username: user, fetchLimit: 250,
      apiKey: createHash('md5').update(`${user}:${password}`).digest('hex') };
    await page.evaluate(`window.settings.setServiceConfigs(${JSON.stringify(configs)})`);
    await until('Native preferences saved', () => page.evaluate('window.settings.getServiceConfigs()?.type === 1'));
    page.close(); page = null;
    await stopReader(child);
    child = startReader();
    page = await until('Fluent Renderer after configuring Fever', renderer);
    await until('Fluent startup fetches through the stored Fever configuration', async () =>
      (await lab('/events')).some(event => event.online && event.query_fields.includes('items')));
  }
  const initial = await checkpoint(page, 'initial');
  expect(['client','server'].every(side => Object.values(initial[side]).every(item => checked(item,false,false))), 'Baseline articles must be unread and unstarred in both views');
  await act(page, 'online', 'Star');
  await act(page, 'online', 'Mark as read');
  await until('Both online mutations arrive', async () => checked((await lab('/observe')).online,true,true));
  const online = await checkpoint(page, 'online_control');
  expect(checked(online.client.online,true,true) && checked(online.server.online,true,true), 'Online control did not match');
  await lab('/network?offline');
  await act(page, 'same', 'Star');
  await act(page, 'read', 'Mark as read');
  await until('Both native offline writes hit disconnected transport', async () => {
    const writes = (await lab('/events')).filter(event => !event.online);
    return writes.some(event => event.item_alias === 'read' && event.write === 'read') &&
      writes.some(event => event.item_alias === 'same' && event.write === 'saved');
  });
  await lab('/remote?item=same&as=read');
  await lab('/remote?item=read&as=saved');
  const off = await checkpoint(page, 'offline_disjoint_mutations');
  expect(checked(off.server.same,true,false) && checked(off.server.read,false,true), 'The two disconnected client edits must not reach the server');
  const reconnect = await lab('/network?online');
  await checkpoint(page, 'restored_before_refresh');
  await until('Click native refresh', () => clickSelector(page, refreshButton));
  await until('Refresh obtains remote state sets', async () => {
    const queries = (await lab('/events')).slice(reconnect.events)
      .filter(event => event.online && event.upstream_http === 200 && event.upstream_auth === 1)
      .flatMap(event => event.query_fields);
    return queries.includes('unread_item_ids') && queries.includes('saved_item_ids');
  });
  result.refresh_observation_wait_ms = 2000;
  await pause(result.refresh_observation_wait_ms);
  await checkpoint(page, 'after_refresh');
  page.close(); page = null;
  await stopReader(child);
  child = startReader();
  page = await until('Fluent Renderer after restart', renderer);
  const restarted = await checkpoint(page, 'after_restart');
  expect(['client','server'].every(side => checked(restarted[side].control,false,false) && checked(restarted[side].online,true,true)), 'Control articles changed unexpectedly');
  result.transport = await lab('/events');
  result.complete = true;
} catch (error) {
  result.error = error.message.split(password).join('[redacted]');
  try {
    result.visible_ui_at_failure = page && await page.evaluate(`({
      settingsVisible: !!document.querySelector('.settings-container'),
      navigationButtons: Array.from(document.querySelectorAll('nav button')).filter(el=>el.getClientRects().length)
        .slice(0,15).map(el=>({title:el.title, disabled:el.disabled, icon:el.querySelector('[data-icon-name]')?.getAttribute('data-icon-name')})),
      visibleFixtureTitles: Array.from(document.querySelectorAll('.title')).filter(el=>el.getClientRects().length &&
        ${JSON.stringify(Object.values(titles))}.includes(el.textContent.trim())).map(el=>el.textContent.trim())
    })`);
  } catch { /* The native process may have exited already. */ }
  process.exitCode = 1;
} finally {
  page?.close();
  try { await stopReader(child); } catch { result.complete = false; process.exitCode = 1; }
  result.process_closed = Boolean(child && (child.exitCode !== null || child.signalCode !== null));
  await writeFile(output, JSON.stringify(result, null, 2) + '\n');
}
