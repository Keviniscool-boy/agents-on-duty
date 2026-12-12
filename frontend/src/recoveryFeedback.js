function retrySeconds(value) {
  const text = String(value ?? "");
  if (!/^\d+$/.test(text)) return 0;
  const seconds = Number(text);
  return Number.isSafeInteger(seconds) && seconds > 0 ? seconds : 0;
}

function waitMessage(value) {
  const seconds = retrySeconds(value);
  return seconds ? `预计 ${seconds} 秒后可再次尝试。` : "请稍后重试。";
}

export function requestErrorMessage(detail, retryAfter) {
  const message = typeof detail === "string" ? detail : detail?.message || "请求失败，请稍后重试";
  return retrySeconds(retryAfter) ? `${message} ${waitMessage(retryAfter)}请保留原消息重试。` : message;
}

export function resumeNotice(result) {
  if (result?.resumed === true) return "会话已恢复，客户可查看答复。";
  if (result?.pending === true) return `处理结果已保存，会话恢复尚未完成。${waitMessage(result.retry_after)}`;
  return "当前没有待恢复的会话，请刷新申请状态。";
}
