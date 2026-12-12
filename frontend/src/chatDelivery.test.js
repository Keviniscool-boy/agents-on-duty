import test from "node:test";
import assert from "node:assert/strict";
import { readChatStream } from "./chatDelivery.js";

function stream(chunks) {
  return new ReadableStream({ start(controller) {
    for (const chunk of chunks) controller.enqueue(chunk);
    controller.close();
  } });
}
const encode = (text) => new TextEncoder().encode(text);

test("reassembles fragmented UTF-8 and CRLF frames, ending only on final", async () => {
  const bytes = encode('data: {"event":"status","message":"正在处理"}\r\n\r\ndata: {"event":"final","response":"已保存"}\r\n\r\n');
  const statuses = [];
  const data = await readChatStream(stream(Array.from(bytes, (byte) => new Uint8Array([byte]))), (s) => statuses.push(s));
  assert.equal(data.response, "已保存");
  assert.deepEqual(statuses, ["正在处理"]);
});

test("closed stream with status only remains retryable", async () => {
  await assert.rejects(readChatStream(stream([encode('data: {"event":"status","message":"处理中"}\n\n')]), () => {}), /尚未确认/);
});

test("truncated final frame is not accepted as success", async () => {
  await assert.rejects(readChatStream(stream([encode('data: {"event":"final","response":"answer"}')]), () => {}), /尚未确认/);
});

test("server errors and incomplete final payloads are failures", async () => {
  await assert.rejects(readChatStream(stream([encode('data: {"event":"error","message":"保存失败"}\n\n')]), () => {}), /保存失败/);
  await assert.rejects(readChatStream(stream([encode('data: {"event":"final"}\n\n')]), () => {}), /回复不完整/);
});
