// 只按服务端稳定编号去重；内容相同的两次发言仍是不同消息。
export function prependHistoryPage(current, older) {
  const identities = (message) => [message.history_id, message.message_id ? `turn:${message.message_id}` : null].filter(Boolean);
  const seen = new Set(current.flatMap(identities));
  const prefix = older.filter((message) => {
    const ids = identities(message);
    if (ids.some((id) => seen.has(id))) return false;
    ids.forEach((id) => seen.add(id));
    return true;
  });
  return [...prefix, ...current];
}
