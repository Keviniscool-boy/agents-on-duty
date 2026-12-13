// 服务器行号标识消息，内容相同的两次发言不能合并。
export function mergeTicketMessages(current, incoming) {
  const byId = new Map(current.map((message) => [message.id, message]));
  incoming.forEach((message) => byId.set(message.id, message));
  return [...byId.values()].sort((a, b) => a.id - b.id);
}

export function confirmsPendingReply(pending, message, role, username) {
  return !!pending?.message_id && pending.message_id === message.message_id
    && message.sender_role === role && message.sender_name === username && message.content === pending.content;
}

export async function readTicketPage(request, controller = new AbortController(), timeoutMs = 15000) {
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs);
  try { return await request(controller.signal); }
  catch (error) {
    if (timedOut) throw new DOMException("读取工单超时，请重试更新", "TimeoutError");
    throw error;
  } finally { clearTimeout(timer); }
}

// after=0 能补齐空对话首次轮询前到达的全部消息；每页推进后才继续。
export async function catchUpTicketMessages(readPage, after, onPage) {
  while (true) {
    const page = await readPage(after);
    onPage(page);
    if (!page.has_more) return;
    if (!Number.isSafeInteger(page.next_cursor) || page.next_cursor <= after) {
      throw new Error("消息游标没有前进，请刷新对话");
    }
    after = page.next_cursor;
  }
}
