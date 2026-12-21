/**
 * style-adapter.mjs — Optional HTTP style rewriting adapter.
 *
 * When STYLE_ADAPTER_URL is empty, draft_wechat_reply passes `content` through unchanged.
 * When set (e.g. pointing at a local personal-style-lora HTTP server), it sends:
 *   POST {STYLE_ADAPTER_URL}{STYLE_ADAPTER_REWRITE_PATH}
 *   { content, scene, context, num_candidates: 1, temperature }
 * and expects JSON: { messages: string[] }.
 */

function normalizePath(p, fallback) {
  const s = String(p || fallback).trim();
  if (!s) return fallback;
  return s.startsWith("/") ? s : `/${s}`;
}

export function createStyleAdapter(env = process.env, fetchImpl = globalThis.fetch) {
  const url = String(env.STYLE_ADAPTER_URL || "").trim().replace(/\/+$/, "");
  const enabled = Boolean(url);
  if (enabled) {
    let parsed;
    try {
      parsed = new URL(url);
    } catch {
      throw new Error(`Invalid STYLE_ADAPTER_URL: ${url}`);
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      throw new Error(`STYLE_ADAPTER_URL must use http or https: ${url}`);
    }
  }

  const healthPath = normalizePath(env.STYLE_ADAPTER_HEALTH_PATH, "/health");
  const rewritePath = normalizePath(env.STYLE_ADAPTER_REWRITE_PATH, "/rewrite");
  const timeoutRaw = Number(env.STYLE_ADAPTER_TIMEOUT_MS || "180000");
  const timeoutMs = Number.isFinite(timeoutRaw) && timeoutRaw > 0 ? timeoutRaw : 180_000;
  const apiKey = String(env.STYLE_ADAPTER_API_KEY || "").trim();
  const tempRaw = env.STYLE_ADAPTER_TEMPERATURE;
  const temperature =
    tempRaw !== undefined && String(tempRaw).trim() !== "" && Number.isFinite(Number(tempRaw))
      ? Number(tempRaw)
      : 0;

  function buildHeaders(extra = {}) {
    const headers = { ...extra };
    if (apiKey) headers.Authorization = `Bearer ${apiKey}`;
    return headers;
  }

  async function health() {
    if (!enabled) {
      return { configured: false, ok: null };
    }
    try {
      const resp = await fetchImpl(`${url}${healthPath}`, {
        headers: buildHeaders(),
        signal: AbortSignal.timeout(1500),
      });
      if (!resp.ok) return { configured: true, ok: false, status: resp.status };
      const data = await resp.json().catch(() => ({}));
      const ok = typeof data?.ok === "boolean" ? data.ok : true;
      return { configured: true, ok };
    } catch {
      return { configured: true, ok: false };
    }
  }

  async function rewrite({ content, scene, context }) {
    const trimmed = String(content || "").trim();
    if (!trimmed) {
      throw new Error("content 不能为空");
    }
    if (!enabled) {
      return {
        messages: [trimmed],
        usedAdapter: false,
        meta: { passthrough: true },
      };
    }

    const resp = await fetchImpl(`${url}${rewritePath}`, {
      method: "POST",
      headers: buildHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        content: trimmed,
        scene,
        context: Array.isArray(context) ? context : [],
        num_candidates: 1,
        temperature,
      }),
      signal: AbortSignal.timeout(timeoutMs),
    });
    if (!resp.ok) {
      const txt = await resp.text().catch(() => "");
      throw new Error(`style adapter 改写失败 (HTTP ${resp.status}): ${txt.slice(0, 200)}`);
    }
    const data = await resp.json();
    const msgs = (Array.isArray(data?.messages) ? data.messages : [])
      .map((s) => String(s || "").trim())
      .filter(Boolean);
    if (!msgs.length) {
      throw new Error("style adapter 未返回有效回复内容");
    }
    return {
      messages: msgs.slice(0, 8),
      usedAdapter: true,
      meta: data,
    };
  }

  return { enabled, url, health, rewrite };
}
