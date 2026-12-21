import assert from "node:assert/strict";
import test from "node:test";
import { createStyleAdapter } from "../style-adapter.mjs";

test("passthrough when STYLE_ADAPTER_URL is empty", async () => {
  const adapter = createStyleAdapter({ STYLE_ADAPTER_URL: "" });
  assert.equal(adapter.enabled, false);
  assert.deepEqual(await adapter.health(), { configured: false, ok: null });
  const res = await adapter.rewrite({
    content: "  明天下午两点见  ",
    scene: "私聊-同事",
    context: [{ role: "对方", text: "明天几点" }],
  });
  assert.deepEqual(res.messages, ["明天下午两点见"]);
  assert.equal(res.usedAdapter, false);
});

test("rejects non-http STYLE_ADAPTER_URL", () => {
  assert.throws(() => createStyleAdapter({ STYLE_ADAPTER_URL: "file:///etc/passwd" }));
});

test("calls /rewrite with Bearer auth and trims/caps messages", async () => {
  const seen = [];
  const fakeFetch = async (url, init) => {
    seen.push({ url, init });
    if (url.endsWith("/health")) {
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    }
    return new Response(
      JSON.stringify({
        messages: ["  第一句  ", "", "第二句", "3", "4", "5", "6", "7", "8", "9"],
      }),
      { status: 200 }
    );
  };

  const adapter = createStyleAdapter(
    {
      STYLE_ADAPTER_URL: "http://127.0.0.1:18735/",
      STYLE_ADAPTER_API_KEY: "test-key",
      STYLE_ADAPTER_TEMPERATURE: "0.2",
    },
    fakeFetch
  );
  assert.equal(adapter.enabled, true);
  assert.deepEqual(await adapter.health(), { configured: true, ok: true });

  const res = await adapter.rewrite({
    content: "确认收到",
    scene: "工作群",
    context: [{ role: "张三", text: "发你了" }],
  });
  assert.equal(res.usedAdapter, true);
  assert.equal(res.messages.length, 8);
  assert.equal(res.messages[0], "第一句");
  assert.equal(res.messages[1], "第二句");

  assert.equal(seen[1].url, "http://127.0.0.1:18735/rewrite");
  assert.equal(seen[1].init.headers.Authorization, "Bearer test-key");
  const body = JSON.parse(seen[1].init.body);
  assert.equal(body.content, "确认收到");
  assert.equal(body.scene, "工作群");
  assert.equal(body.temperature, 0.2);
  assert.equal(body.num_candidates, 1);
});

test("surfaces HTTP errors and empty messages", async () => {
  const errAdapter = createStyleAdapter(
    { STYLE_ADAPTER_URL: "http://127.0.0.1:18735" },
    async () => new Response("boom", { status: 502 })
  );
  await assert.rejects(
    () => errAdapter.rewrite({ content: "hi", scene: "私聊-同事", context: [] }),
    /HTTP 502/
  );

  const emptyAdapter = createStyleAdapter(
    { STYLE_ADAPTER_URL: "http://127.0.0.1:18735" },
    async () => new Response(JSON.stringify({ messages: ["   "] }), { status: 200 })
  );
  await assert.rejects(
    () => emptyAdapter.rewrite({ content: "hi", scene: "私聊-同事", context: [] }),
    /未返回有效回复内容/
  );
});
