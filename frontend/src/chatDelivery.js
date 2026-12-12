// A stream ending without a final event is an unconfirmed delivery, never success.
export async function readChatStream(body, onStatus, onActivity = () => {}) {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) throw new Error("连接已中断，尚未确认回复，请重试原消息");
      onActivity();
      buffer += decoder.decode(value, { stream: true });
      // Normalize after concatenating so a CRLF split across chunks stays intact.
      buffer = buffer.replace(/\r\n/g, "\n");
      let boundary;
      while ((boundary = buffer.indexOf("\n\n")) !== -1) {
        const frame = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        const payload = frame.split("\n")
          .filter((line) => line.startsWith("data:"))
          .map((line) => line.slice(5).trimStart()).join("\n");
        if (!payload) continue;
        const data = JSON.parse(payload);
        if (data.event === "error") throw new Error(data.message || "处理失败，请重试原消息");
        if (data.event === "status") onStatus(data.message);
        if (data.event === "final") {
          if (typeof data.response !== "string") throw new Error("回复不完整，请重试原消息");
          return data;
        }
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}
