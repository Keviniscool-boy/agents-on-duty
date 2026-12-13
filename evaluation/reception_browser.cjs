// Run only against isolated acceptance accounts; see docs/reception-reliability.md.
const { chromium } = require(process.env.RECEPTION_PLAYWRIGHT_MODULE || './browser/node_modules/playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { randomUUID } = require('node:crypto');
const root = process.env.RECEPTION_URL || 'http://localhost:19080';
const output = process.env.RECEPTION_OUTPUT || path.join(__dirname, 'results', 'reception');
const password = process.env.RECEPTION_TEST_PASSWORD || 'Only-reception-test-123!';

(async () => {
  fs.mkdirSync(output, { recursive: true });
  for (const name of ['browser.json', 'failure.json']) fs.rmSync(path.join(output, name), { force: true });
  const browser = await chromium.launch({
    executablePath: process.env.RECEPTION_BROWSER_PATH || (process.platform === 'win32' ? 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe' : undefined),
    headless: true,
  });
  const customer = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const staff = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const page = await customer.newPage(), desk = await staff.newPage();
  const checks = [], errors = [];
  const run = randomUUID();
  let ticketId, sessionId;
  page.on('pageerror', error => errors.push(error.message));
  desk.on('pageerror', error => errors.push(error.message));
  function check(name, value = true) { assert.ok(value, name); checks.push(name); console.log('PASS', name); }
  async function login(target, username) {
    await target.goto(root);
    await target.getByLabel('用户名', { exact: true }).fill(username);
    await target.getByLabel('密码', { exact: true }).fill(password);
    await target.getByRole('button', { name: '登录', exact: true }).click();
    await target.getByRole('button', { name: '订单售后', exact: true }).waitFor();
  }
  const rows = () => page.locator('.inline-human-service .message-row');
  async function staffReply(content) {
    const response = await staff.request.post(`${root}/api/workbench/tickets/${ticketId}/messages`, {
      data: { content, message_id: randomUUID() },
    });
    assert.equal(response.status(), 200);
    return (await response.json()).message;
  }
  async function refreshThread(text) {
    // DOM inspection does not scroll the message into view and hide a scroll bug.
    await page.getByRole('button', { name: '刷新对话', exact: true }).evaluate(button => button.click());
    await page.waitForFunction(text => [...document.querySelectorAll('.inline-human-service .bubble')].some(e => e.textContent === text), text);
  }
  async function scrollBottom() {
    await page.locator('.messages').evaluate(box => { box.scrollTop = box.scrollHeight; });
  }
  async function bottomGap() {
    return page.locator('.messages').evaluate(box => box.scrollHeight - box.clientHeight - box.scrollTop);
  }
  try {
    await Promise.all([login(page, 'reception_customer'), login(desk, 'reception_staff')]);
    await page.locator('.composer textarea').fill('转人工');
    await page.locator('.send-button').click();
    await page.getByRole('heading', { name: '人工服务', exact: true }).waitFor();
    ticketId = (await page.locator('.chat-heading').innerText()).match(/TK-[A-Z0-9]+/)[0];
    sessionId = await page.evaluate(() => Object.keys(sessionStorage).filter(k => k.startsWith('smart-cs-session:')).map(k => sessionStorage.getItem(k))[0]);
    assert.equal((await staff.request.post(`${root}/api/workbench/tickets/${ticketId}/claim`)).status(), 200);
    for (let i = 0; i < 65; i++) await staffReply(`历史消息 ${run} ${i}：${'订单处理说明。'.repeat(24)}`);
    await page.reload();
    await rows().nth(29).waitFor();
    await scrollBottom();
    const newest = `底部新回复 ${run}：${'请核对订单信息。'.repeat(40)}`;
    await staffReply(newest);
    await refreshThread(newest);
    check('new human reply follows the bottom of the actual chat scroll container', await bottomGap() < 8);

    await page.locator('.messages').evaluate(box => { box.scrollTop = Math.max(0, box.scrollHeight / 2 - box.clientHeight); });
    const beforeTop = await page.locator('.messages').evaluate(box => box.scrollTop);
    const readingReply = `阅读旧消息时到达 ${run}`;
    await staffReply(readingReply);
    await refreshThread(readingReply);
    check('new reply does not pull a reader away from older messages', Math.abs((await page.locator('.messages').evaluate(box => box.scrollTop)) - beforeTop) < 3);

    const anchor = rows().first();
    await anchor.evaluate(e => e.scrollIntoView({ block: 'start' }));
    const anchorText = await anchor.locator('.bubble').innerText();
    const beforeY = (await anchor.boundingBox()).y;
    await page.getByRole('button', { name: '加载更早对话', exact: true }).evaluate(button => button.click());
    await page.waitForFunction(() => document.querySelectorAll('.inline-human-service .message-row').length > 32);
    const afterY = (await rows().filter({ hasText: anchorText }).boundingBox()).y;
    check('prepending older human messages preserves the visible reading anchor', Math.abs(afterY - beforeY) < 4);

    const customerMessages = `${root}/api/tickets/${ticketId}/messages`;
    const customerPages = `${customerMessages}/page*`;
    // Save the actual write, then drop only its delivery confirmation. Hold reads
    // until the operator chooses the original-message retry.
    const customerIds = [];
    let dropCustomerConfirmation = true;
    const customerWrite = async route => {
      customerIds.push(route.request().postDataJSON().message_id);
      if (dropCustomerConfirmation) {
        dropCustomerConfirmation = false;
        await route.fetch();
        await route.abort('connectionreset');
      } else await route.continue();
    };
    await page.route(customerPages, route => route.abort('internetdisconnected'));
    await page.route(customerMessages, customerWrite);
    const customerReply = `客户重试 ${run}`;
    await page.locator('.inline-human-service form textarea').fill(customerReply);
    await page.getByRole('button', { name: '发送回复', exact: true }).click();
    await page.getByRole('button', { name: '重试此回复', exact: true }).waitFor();
    await page.getByRole('button', { name: '重试此回复', exact: true }).click();
    await page.waitForFunction(text => [...document.querySelectorAll('.inline-human-service .bubble')].some(e => e.textContent === text), customerReply);
    const savedCustomer = await (await customer.request.get(`${customerMessages}/page?after=0&limit=100`)).json();
    check('customer retries a lost write confirmation with the same id and exactly one saved message', customerIds.length === 2 && customerIds[0] === customerIds[1] && savedCustomer.messages.filter(m => m.content === customerReply).length === 1);
    await page.unroute(customerMessages, customerWrite);
    await page.unroute(customerPages);

    const beforeCommitIds = [];
    const dropBeforeCommit = async route => {
      beforeCommitIds.push(route.request().postDataJSON().message_id);
      if (beforeCommitIds.length === 1) await route.abort('internetdisconnected');
      else await route.continue();
    };
    await page.route(customerMessages, dropBeforeCommit);
    const beforeCommitReply = `发送前断网 ${run}`;
    await page.locator('.inline-human-service form textarea').fill(beforeCommitReply);
    await page.getByRole('button', { name: '发送回复', exact: true }).click();
    await page.getByRole('button', { name: '重试此回复', exact: true }).click();
    await page.waitForFunction(text => [...document.querySelectorAll('.inline-human-service .bubble')].some(e => e.textContent === text), beforeCommitReply);
    const afterRetry = await (await customer.request.get(`${customerMessages}/page?after=0&limit=100`)).json();
    check('a write that never reached the server retains its original retry and is saved once on recovery', beforeCommitIds.length === 2 && beforeCommitIds[0] === beforeCommitIds[1] && afterRetry.messages.filter(m => m.content === beforeCommitReply).length === 1);
    await page.unroute(customerMessages, dropBeforeCommit);

    await desk.getByRole('button', { name: '客服工作台', exact: true }).click();
    await desk.getByRole('button', { name: /^人工工单/ }).click();
    await desk.locator('article').filter({ hasText: ticketId }).locator('button').click();
    await desk.getByLabel('回复客户', { exact: true }).waitFor();
    const staffMessages = `${root}/api/workbench/tickets/${ticketId}/messages`;
    const staffPages = `${staffMessages}/page*`;
    const staffIds = [];
    let dropStaffConfirmation = true;
    const staffWrite = async route => {
      staffIds.push(route.request().postDataJSON().message_id);
      if (dropStaffConfirmation) {
        dropStaffConfirmation = false;
        await route.fetch();
        await route.abort('connectionreset');
      } else await route.continue();
    };
    await desk.route(staffPages, route => route.abort('internetdisconnected'));
    await desk.route(staffMessages, staffWrite);
    const staffRetry = `客服重试 ${run}`;
    await desk.getByLabel('回复客户', { exact: true }).fill(staffRetry);
    await desk.getByRole('button', { name: '发送回复', exact: true }).click();
    await desk.getByRole('button', { name: '重试此回复', exact: true }).click();
    await desk.locator('.ticket-msg').filter({ hasText: staffRetry }).waitFor();
    const savedStaff = await (await staff.request.get(`${staffMessages}/page?after=0&limit=100`)).json();
    check('staff retries a lost write confirmation with the same id and exactly one saved message', staffIds.length === 2 && staffIds[0] === staffIds[1] && savedStaff.messages.filter(m => m.content === staffRetry).length === 1);
    await desk.unroute(staffMessages, staffWrite);
    await desk.unroute(staffPages);

    const draft = `断网时保留的草稿 ${run}`;
    await page.locator('.inline-human-service form textarea').fill(draft);
    const countBeforeOffline = await rows().count();
    await customer.setOffline(true);
    await page.getByRole('button', { name: '刷新对话', exact: true }).evaluate(button => button.click());
    await page.getByRole('alert').filter({ hasText: '记录保留' }).waitFor();
    check('offline reads preserve the loaded human conversation and unsent draft', await rows().count() === countBeforeOffline && await page.locator('.inline-human-service form textarea').inputValue() === draft);
    const offlineReply = `断网期间客服回复 ${run}`;
    await staffReply(offlineReply);
    await customer.setOffline(false);
    await refreshThread(offlineReply);
    check('reconnecting catches up missed staff replies without losing the draft', await page.locator('.inline-human-service form textarea').inputValue() === draft);

    const handoffPath = `${root}/api/sessions/${sessionId}/handoff`;
    await page.route(handoffPath, route => route.abort('connectionreset'));
    await page.reload();
    await page.getByRole('button', { name: '重试人工状态', exact: true }).waitFor();
    check('failed human state lookup after reload blocks accidental new AI messages', await page.locator('.composer textarea').isDisabled());
    await page.unroute(handoffPath);
    await page.getByRole('button', { name: '重试人工状态', exact: true }).click();
    await rows().filter({ hasText: offlineReply }).waitFor();
    check('retrying the state lookup restores the original human thread', (await page.locator('.chat-heading').innerText()).includes(ticketId));

    await page.getByTitle('新建会话', { exact: true }).click();
    await page.locator('.composer textarea').fill('你好');
    await page.locator('.send-button').click();
    await page.locator('.composer textarea:not([disabled])').waitFor();
    const historyPath = `${root}/api/history/${sessionId}/messages`;
    await page.route(historyPath, route => route.abort('connectionreset'));
    await page.locator('.session-list .session-item').filter({ hasText: ticketId }).click();
    await page.getByRole('heading', { name: '人工服务', exact: true }).waitFor();
    await page.getByRole('alert').waitFor();
    check('a failed history switch never mixes the previous AI conversation into another human ticket', await page.locator('.messages > .message-row.user .bubble').filter({ hasText: '你好' }).count() === 0);
    await page.unroute(historyPath);
    await page.getByRole('button', { name: '重试当前会话', exact: true }).click();
    await rows().filter({ hasText: offlineReply }).waitFor();
    check('retrying a failed history switch restores the correct original messages and ticket', (await page.locator('.messages > .message-row.user .bubble').first().innerText()) === '转人工');
    check('no uncaught page errors', errors.length === 0);
    await page.screenshot({ path: path.join(output, 'conversation.png'), fullPage: true });
    fs.writeFileSync(path.join(output, 'browser.json'), JSON.stringify({ checks, errors, ticketId, sessionId }, null, 2));
  } catch (error) {
    await page.screenshot({ path: path.join(output, 'failure.png'), fullPage: true }).catch(() => {});
    fs.writeFileSync(path.join(output, 'failure.json'), JSON.stringify({ checks, errors, ticketId, sessionId, error: error.stack }, null, 2));
    throw error;
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
