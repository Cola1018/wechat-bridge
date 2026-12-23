#!/usr/bin/env node
/**
 * wechat-reply-mcp/server.mjs
 *
 * Local Streamable HTTP MCP server (default 127.0.0.1:18736/mcp) mounted via Nia Teams Routine Local MCP (`wx_listen`).
 * - Runs under the same Node binary that holds macOS Accessibility, Screen Recording, and Input Monitoring TCC grants.
 * - `draft_wechat_reply(content)`: binds `_meta.boundContext.chatId`, reads last 5 turns + contact metadata from
 *   wechat-bridge's plain DB, optionally calls `STYLE_ADAPTER_URL/rewrite`, and returns a TaskBar confirm card.
 * - `draft_sns_reply(content)` / `draft_sns_like(feedTid?)` / `draft_sns_comment(content, feedTid?)`:
 *   returns TaskBar confirm cards for Moments replies, likes, and comments.
 * - `execute_*`: verifies human confirmation via RS256 `nia/confirmationToken` or Routine Local MCP
 *   `_meta["nia/confirmation"]`, enforces WECHAT_REPLY_ALLOWED_USER_ID + boundContext match + durable single-use
 *   ledger, and executes locked-screen Mac WeChat automation with Apple Vision OCR verification (fail-closed).
 */
import { createServer } from "node:http";
import { randomBytes, randomUUID, timingSafeEqual } from "node:crypto";
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/streamableHttp.js";
import { createWorkloadOidcVerifier, WorkloadOidcError } from "@nia-teams/mcp-sdk/auth";
import {
  createMcpConfirmCard,
  cardToolResult,
  cardActionSuccess,
  cardActionError,
} from "@nia-teams/mcp-sdk/cards";
import { z } from "zod";

import { createStyleAdapter } from "./style-adapter.mjs";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const SERVER_NAME = process.env.WECHAT_REPLY_SERVER_NAME || "wechat-reply";
const HOST = process.env.WECHAT_REPLY_HOST || "127.0.0.1";
const PORT = Number(process.env.WECHAT_REPLY_PORT || "18736");
const ALLOWED_USER_ID = (process.env.WECHAT_REPLY_ALLOWED_USER_ID || "").trim().toLowerCase();
if (!ALLOWED_USER_ID || !/^[a-z0-9_-]{1,128}$/.test(ALLOWED_USER_ID)) {
  throw new Error(
    "Missing or invalid WECHAT_REPLY_ALLOWED_USER_ID (set the owner's Nia Teams userId)"
  );
}
const OWNER_NAME = (process.env.WECHAT_REPLY_OWNER_NAME || "用户").trim() || "用户";
const SYSTEM_PYTHON = process.env.WECHAT_REPLY_PYTHON || "/usr/bin/python3";
const PARENT_BRIDGE_DIR = path.resolve(__dirname, "..");
const WECHAT_BRIDGE_DIR = process.env.WECHAT_BRIDGE_DIR
  ? path.resolve(process.env.WECHAT_BRIDGE_DIR)
  : fs.existsSync(path.join(PARENT_BRIDGE_DIR, "wxconf.py"))
    ? PARENT_BRIDGE_DIR
    : path.join(os.homedir(), "wechat-bridge");

const styleAdapter = createStyleAdapter(process.env);

const WX_CONTEXT_SCRIPT = path.join(__dirname, "wx_context.py");
const MAC_SEND_SCRIPT = path.join(__dirname, "mac_wechat_send.py");
const SNS_TARGET_SCRIPT = path.join(__dirname, "sns_target.py");
const MAC_SNS_SCRIPT = path.join(__dirname, "mac_wechat_sns_reply.py");
const SNS_FEED_SCRIPT = path.join(__dirname, "sns_feed_target.py");
const MAC_SNS_INTERACT_SCRIPT = path.join(__dirname, "mac_wechat_sns_interact.py");
const WX_GUI_SCRIPT = path.join(WECHAT_BRIDGE_DIR, "wechat-db", "wx_gui.py");

const STATE_DIR = process.env.WECHAT_REPLY_STATE_DIR
  ? path.resolve(process.env.WECHAT_REPLY_STATE_DIR)
  : path.join(os.homedir(), ".cache", "wechat-reply-mcp");
const LEDGER_PATH = path.join(STATE_DIR, "ledger.json");
const AUDIT_PATH = path.join(STATE_DIR, "audit.jsonl");
const SECRET_PATH = process.env.WECHAT_REPLY_SECRET_FILE
  ? path.resolve(process.env.WECHAT_REPLY_SECRET_FILE)
  : path.join(os.homedir(), ".nia", "push", "wechat-reply-secret");

const ID_RE = /^[A-Za-z0-9_@.\-]{1,128}$/;

fs.mkdirSync(STATE_DIR, { recursive: true, mode: 0o700 });

function loadOrCreateLocalSecret() {
  fs.mkdirSync(path.dirname(SECRET_PATH), { recursive: true });
  if (fs.existsSync(SECRET_PATH)) {
    const val = fs.readFileSync(SECRET_PATH, "utf8").trim();
    if (val.length >= 32) return val;
  }
  const secret = randomBytes(32).toString("hex");
  fs.writeFileSync(SECRET_PATH, secret + "\n", { mode: 0o600 });
  fs.chmodSync(SECRET_PATH, 0o600);
  return secret;
}

const LOCAL_SECRET = loadOrCreateLocalSecret();

function verifyLocalSecret(headerValue) {
  if (typeof headerValue !== "string") return false;
  const a = Buffer.from(headerValue.trim(), "utf8");
  const b = Buffer.from(LOCAL_SECRET, "utf8");
  if (a.length !== b.length) return false;
  return timingSafeEqual(a, b);
}

const OIDC_ISSUER = (process.env.NIA_OIDC_ISSUER || "https://nia-teams.com").trim().replace(/\/+$/, "");
const JWKS_URL = (process.env.NIA_JWKS_URL || `${OIDC_ISSUER}/oauth2/jwks`).trim();

const auth = createWorkloadOidcVerifier({
  issuer: OIDC_ISSUER,
  jwksUrl: JWKS_URL,
});

// ---- Durable ledger (drafts + consumed JTIs) ----

function loadLedger() {
  try {
    if (fs.existsSync(LEDGER_PATH)) {
      const data = JSON.parse(fs.readFileSync(LEDGER_PATH, "utf8"));
      return {
        drafts: data.drafts && typeof data.drafts === "object" ? data.drafts : {},
        consumedJtis: data.consumedJtis && typeof data.consumedJtis === "object" ? data.consumedJtis : {},
      };
    }
  } catch {
    // ignore corrupt ledger fallback
  }
  return { drafts: {}, consumedJtis: {} };
}

function saveLedger(ledger) {
  const cutoff = Date.now() - 24 * 3600 * 1000;
  for (const [k, v] of Object.entries(ledger.drafts)) {
    if (!v || (v.createdAt && v.createdAt < cutoff)) delete ledger.drafts[k];
  }
  for (const [k, ts] of Object.entries(ledger.consumedJtis)) {
    if (typeof ts !== "number" || ts < cutoff) delete ledger.consumedJtis[k];
  }
  const tmp = LEDGER_PATH + ".tmp." + process.pid;
  fs.writeFileSync(tmp, JSON.stringify(ledger, null, 2), { mode: 0o600 });
  fs.renameSync(tmp, LEDGER_PATH);
}

function appendAudit(entry) {
  try {
    const line = JSON.stringify({ ts: new Date().toISOString(), ...entry }) + "\n";
    fs.appendFileSync(AUDIT_PATH, line, { mode: 0o600 });
  } catch {
    // best effort audit
  }
}

// ---- Topic / chatId extraction ----

function unhexTopic(s) {
  return String(s || "")
    .replace(/-u([0-9a-f]{4})/gi, (_, hex) => String.fromCharCode(parseInt(hex, 16)))
    .replace(/-([0-9a-f]{2})/gi, (_, hex) => String.fromCharCode(parseInt(hex, 16)));
}

function resolveChatId(meta) {
  const m = meta && typeof meta === "object" ? meta : {};
  let cid = String(m?.boundContext?.chatId || "").trim();
  if (!cid) {
    const tk = String(m?.niaTopicKey || m?.topicKey || "").trim();
    if (tk.startsWith("wx:")) {
      cid = unhexTopic(tk.slice(3)).trim();
    }
  }
  if (!cid || !ID_RE.test(cid)) {
    throw new Error("当前会话未绑定微信 chatId（本工具仅在微信同步群 wx:* 中可用）");
  }
  return cid;
}

// ---- Subprocess helpers ----

function runPythonJson(pythonBin, scriptPath, args = [], stdinObj = null, timeoutMs = 60_000) {
  return new Promise((resolve, reject) => {
    const child = spawn(pythonBin, ["-u", scriptPath, ...args], {
      stdio: ["pipe", "pipe", "pipe"],
      env: {
        ...process.env,
        WECHAT_BRIDGE_DIR,
        WECHAT_REPLY_OWNER_NAME: OWNER_NAME,
        WECHAT_REPLY_SECRET_FILE: SECRET_PATH,
        WECHAT_REPLY_STATE_DIR: STATE_DIR,
      },
    });
    let stdout = "";
    let stderr = "";
    const timer = setTimeout(() => {
      child.kill("SIGKILL");
      reject(new Error(`Subprocess timed out (${path.basename(scriptPath)})`));
    }, timeoutMs);

    child.stdout.on("data", (d) => (stdout += d.toString("utf8")));
    child.stderr.on("data", (d) => (stderr += d.toString("utf8")));
    child.on("error", (err) => {
      clearTimeout(timer);
      reject(err);
    });
    child.on("close", (code) => {
      clearTimeout(timer);
      const trimmed = stdout.trim();
      if (trimmed) {
        try {
          const parsed = JSON.parse(trimmed.split("\n").pop());
          resolve({ code, data: parsed, stderr: stderr.trim() });
          return;
        } catch {
          // fall through
        }
      }
      reject(new Error(`${path.basename(scriptPath)} exited ${code}: ${(stderr || trimmed).slice(0, 300)}`));
    });
    if (stdinObj !== null) {
      child.stdin.write(JSON.stringify(stdinObj));
    }
    child.stdin.end();
  });
}

// ---- Serialized GUI send queue ----

let sendQueue = Promise.resolve();

function enqueueGuiSend(fn) {
  const run = sendQueue.then(fn, fn);
  sendQueue = run.then(
    () => undefined,
    () => undefined
  );
  return run;
}

// ---- Shared confirmation verification ----

async function verifyHumanConfirmation({ meta, toolName, args, expectedCardId, rejectEvent }) {
  let human;
  let authMode = "none";
  if (typeof meta["nia/confirmationToken"] === "string" && meta["nia/confirmationToken"].trim()) {
    try {
      human = await auth.verifyHumanActionContext(meta, {
        server: SERVER_NAME,
        tool: toolName,
        arguments: args,
        expectedCardId,
      });
      authMode = "oidc_rs256";
    } catch (err) {
      const msg = err instanceof WorkloadOidcError ? err.message : "确认令牌校验失败";
      appendAudit({
        event: rejectEvent,
        reason: "invalid_confirmation_token",
        detail: msg,
        draftId: args.draftId,
        chatId: args.chatId,
        metaKeys: Object.keys(meta),
      });
      return { error: cardActionError(`未通过人工点卡验签，已拒绝（${msg}）`, { errorKind: "auth_forbidden" }) };
    }
  } else {
    const conf = meta["nia/confirmation"];
    if (
      !conf ||
      typeof conf !== "object" ||
      Array.isArray(conf) ||
      conf.humanConfirmed !== true ||
      String(conf.cardId || "") !== expectedCardId ||
      typeof conf.confirmedBy !== "string" ||
      !conf.confirmedBy.trim()
    ) {
      appendAudit({
        event: rejectEvent,
        reason: "missing_or_invalid_routine_confirmation",
        draftId: args.draftId,
        chatId: args.chatId,
        metaKeys: Object.keys(meta),
      });
      return {
        error: cardActionError("未通过人工点卡确认，已拒绝（仅允许通过 TaskBar 确认卡触发）", {
          errorKind: "auth_forbidden",
        }),
      };
    }
    human = {
      confirmedBy: conf.confirmedBy.trim(),
      confirmedByName: typeof conf.confirmedByName === "string" ? conf.confirmedByName : "",
      cardId: conf.cardId,
      jti: `routine_card:${conf.cardId}`,
    };
    authMode = "routine_ws_confirmation";
  }

  if (String(human.confirmedBy || "").toLowerCase() !== ALLOWED_USER_ID) {
    appendAudit({
      event: rejectEvent,
      reason: "unauthorized_user",
      authMode,
      confirmedBy: human.confirmedBy,
      draftId: args.draftId,
    });
    return { error: cardActionError(`仅允许${OWNER_NAME}本人确认`, { errorKind: "auth_forbidden" }) };
  }

  const metaBoundChatId = String(meta?.boundContext?.chatId || "").trim();
  if (metaBoundChatId && metaBoundChatId !== args.chatId) {
    appendAudit({
      event: rejectEvent,
      reason: "bound_context_mismatch",
      authMode,
      metaBoundChatId,
      draftId: args.draftId,
      chatId: args.chatId,
    });
    return {
      error: cardActionError("当前群聊绑定会话与草稿目标不一致，已拒绝", {
        errorKind: "auth_forbidden",
      }),
    };
  }

  return { human, authMode };
}

// ---- MCP Server Factory (stateless per request for clean Streamable HTTP) ----

function createWechatReplyMcpServer() {
  const server = new McpServer(
    { name: SERVER_NAME, version: "1.0.0" },
    {
      instructions: `${OWNER_NAME}微信同步群唯一发消息与互动工具：拟微信回复时一律调用 draft_wechat_reply(content) 传入要表达的内容，弹出 TaskBar 确认卡，由${OWNER_NAME}本人点击「发送微信」后经 Mac 锁屏发出。回复朋友圈评论用 draft_sns_reply(content)；给这个人的朋友圈动态点赞用 draft_sns_like()，评论用 draft_sns_comment(content)，都出卡由${OWNER_NAME}点卡后执行。禁止手写纯文本回复绕过点卡，严禁直接调用 execute_wechat_send / execute_sns_reply / execute_sns_interact 或任何脚本/GUI 绕过点卡操作微信。`,
    }
  );

  const draftDesc = styleAdapter.enabled
    ? `在微信同步群（wx:*）中为当前会话生成微信回复草稿，并弹出 TaskBar 发送确认卡（不会直接发消息，必须等${OWNER_NAME}本人点卡确认且电脑锁屏时才发出）。会自动读取当前绑定的微信会话、最近 5 条聊天记录与场景，经已配置的 styleAdapter（POST /rewrite）改写后出卡。`
    : `在微信同步群（wx:*）中为当前会话生成微信回复确认卡（不会直接发消息，必须等${OWNER_NAME}本人点卡确认且电脑锁屏时才发出）。未配置 STYLE_ADAPTER_URL，直接使用传入的 content 原话出卡。`;

  server.registerTool(
    "draft_wechat_reply",
    {
      title: "生成微信回复并弹出发送确认卡",
      description: draftDesc,
      inputSchema: {
        content: z
          .string()
          .min(1, "content 不能为空")
          .max(1500, "content 不超过 1500 字")
          .describe("要发送的消息原文，或在启用 styleAdapter 时传入核心意思与要点。"),
      },
      annotations: {
        readOnlyHint: true,
        destructiveHint: false,
        idempotentHint: false,
        openWorldHint: false,
      },
    },
    async (args, extra) => {
      let chatId;
      try {
        chatId = resolveChatId(extra?._meta);
      } catch (err) {
        return { isError: true, content: [{ type: "text", text: err.message }] };
      }

      const ctxRun = await runPythonJson(SYSTEM_PYTHON, WX_CONTEXT_SCRIPT, [chatId, "5"], null, 20_000);
      if (ctxRun.code !== 0 || ctxRun.data?.error) {
        return {
          isError: true,
          content: [{ type: "text", text: `读取本地微信上下文失败：${ctxRun.data?.error || ctxRun.stderr}` }],
        };
      }
      const ctx = ctxRun.data;
      if (!ctx.searchQueries?.length) {
        return {
          isError: true,
          content: [{ type: "text", text: `本地联系人库中找不到会话 ${chatId} 的可定位名称，无法生成发送卡。` }],
        };
      }

      const rewritten = await styleAdapter.rewrite({
        content: args.content.trim(),
        scene: ctx.scene,
        context: ctx.context,
      });
      const messages = rewritten.messages;

      const draftId = `wxsend_${randomUUID().replace(/-/g, "").slice(0, 16)}`;
      const cardId = `wechat-send:${draftId}`;
      const ledger = loadLedger();
      ledger.drafts[draftId] = {
        draftId,
        cardId,
        chatId: ctx.chatId,
        displayName: ctx.displayName,
        isGroup: Boolean(ctx.isGroup),
        scene: ctx.scene,
        searchQueries: ctx.searchQueries,
        verifyNames: ctx.verifyNames,
        memberHints: ctx.memberHints || [],
        messages,
        styleUsed: rewritten.usedAdapter,
        status: "pending",
        createdAt: Date.now(),
      };
      saveLedger(ledger);
      appendAudit({
        event: "draft_created",
        draftId,
        chatId: ctx.chatId,
        displayName: ctx.displayName,
        scene: ctx.scene,
        styleUsed: rewritten.usedAdapter,
        messageCount: messages.length,
        contextTurns: (ctx.context || []).length,
      });

      const formattedLines =
        messages.length === 1
          ? messages[0]
          : messages.map((m, i) => `${i + 1}. ${m}`).join("\n");

      const cardDescription =
        messages.length === 1
          ? `发送内容：\n${formattedLines}`
          : `将依次发送 ${messages.length} 条消息：\n${formattedLines}`;

      const cardArgs = {
        draftId,
        chatId: ctx.chatId,
        displayName: ctx.displayName,
        messages,
      };

      const envelope = createMcpConfirmCard({
        cardId,
        title: `发送微信 · ${ctx.displayName}`,
        subtitle: `${ctx.isGroup ? "群聊" : "私聊"} · ${ctx.scene} · 共 ${messages.length} 条`,
        description: cardDescription,
        defaultExpanded: true,
        actionLabel: "发送微信",
        server: SERVER_NAME,
        toolName: "execute_wechat_send",
        arguments: cardArgs,
      });

      const sourceNote = rewritten.usedAdapter
        ? `经 styleAdapter 改写，参考最近 ${(ctx.context || []).length} 条上下文`
        : "原话出卡";
      const summary = [
        `已为微信${ctx.isGroup ? "群聊" : "私聊"}「${ctx.displayName}」弹出发送确认卡（场景：${ctx.scene}，${sourceNote}）：`,
        formattedLines,
        `请在下方任务栏点击「发送微信」确认发出（需电脑处于锁屏状态）。`,
      ].join("\n\n");

      return cardToolResult(summary, envelope);
    }
  );

  server.registerTool(
    "execute_wechat_send",
    {
      title: "执行微信发送（仅限 TaskBar 点卡确认回调）",
      description: `内部执行工具：仅在${OWNER_NAME}本人点击 TaskBar「发送微信」确认卡、携带平台确认上下文时执行 Mac 微信发送。AI 不可直接调用。`,
      inputSchema: {
        draftId: z.string().min(1).max(64),
        chatId: z.string().min(1).max(128),
        displayName: z.string().min(1).max(200),
        messages: z.array(z.string().min(1).max(1500)).min(1).max(8),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async (args, extra) => {
      const expectedCardId = `wechat-send:${args.draftId}`;
      const meta = extra?._meta && typeof extra._meta === "object" ? extra._meta : {};
      const verified = await verifyHumanConfirmation({
        meta,
        toolName: "execute_wechat_send",
        args,
        expectedCardId,
        rejectEvent: "send_rejected",
      });
      if (verified.error) return verified.error;
      const { human, authMode } = verified;

      const ledger = loadLedger();
      if (ledger.consumedJtis[human.jti]) {
        appendAudit({ event: "send_rejected", reason: "replayed_confirmation", authMode, draftId: args.draftId });
        return cardActionError("该确认卡已使用，已阻止重复发送");
      }
      const draft = ledger.drafts[args.draftId];
      if (!draft) {
        appendAudit({ event: "send_rejected", reason: "draft_not_found", authMode, draftId: args.draftId });
        return cardActionError("发送草稿已过期或不存在，请重新生成");
      }
      if (
        draft.chatId !== args.chatId ||
        JSON.stringify(draft.messages) !== JSON.stringify(args.messages)
      ) {
        appendAudit({ event: "send_rejected", reason: "payload_mismatch", authMode, draftId: args.draftId });
        return cardActionError("发送内容与草稿记录不一致，已拒绝发送");
      }
      if (draft.status === "sent") return cardActionError("该条消息已发送成功，已阻止重复发送");
      if (draft.status === "sending") return cardActionError("该条消息正在发送中，请勿重复点击");

      draft.status = "sending";
      draft.authMode = authMode;
      draft.confirmedBy = human.confirmedBy;
      draft.confirmedAt = Date.now();
      ledger.consumedJtis[human.jti] = Date.now();
      saveLedger(ledger);

      try {
        const result = await enqueueGuiSend(() =>
          runPythonJson(
            SYSTEM_PYTHON,
            MAC_SEND_SCRIPT,
            [],
            {
              authSecret: LOCAL_SECRET,
              chatId: draft.chatId,
              displayName: draft.displayName,
              isGroup: draft.isGroup,
              searchQueries: draft.searchQueries,
              verifyNames: draft.verifyNames,
              memberHints: draft.memberHints || [],
              messages: draft.messages,
              dryRun: false,
            },
            90_000
          )
        );

        const freshLedger = loadLedger();
        const freshDraft = freshLedger.drafts[args.draftId];
        if (result.code === 0 && result.data?.ok) {
          if (freshDraft) {
            freshDraft.status = "sent";
            freshDraft.sentAt = Date.now();
            freshDraft.mode = result.data.mode;
            freshDraft.verifiedHeader = result.data.verifiedHeader;
          }
          saveLedger(freshLedger);
          appendAudit({
            event: "send_succeeded",
            draftId: args.draftId,
            chatId: draft.chatId,
            displayName: draft.displayName,
            sentCount: result.data.sentCount,
            mode: result.data.mode,
            verifiedHeader: result.data.verifiedHeader,
            confirmedBy: human.confirmedBy,
          });
          const modeLabel = result.data.mode === "locked" ? "锁屏通道" : "桌面通道";
          return cardActionSuccess({
            statusLabel: "已发送",
            text: `已通过${modeLabel}向「${draft.displayName}」发送 ${result.data.sentCount} 条微信消息（窗口核验：${result.data.verifiedHeader}）。`,
            result: {
              chatId: draft.chatId,
              displayName: draft.displayName,
              sentCount: result.data.sentCount,
              mode: result.data.mode,
              verifiedHeader: result.data.verifiedHeader,
            },
          });
        }
        const errMsg = result.data?.error || result.stderr || "Mac 微信发送失败";
        if (freshDraft) {
          freshDraft.status = "failed";
          freshDraft.error = errMsg;
        }
        saveLedger(freshLedger);
        appendAudit({
          event: "send_failed",
          draftId: args.draftId,
          chatId: draft.chatId,
          code: result.data?.code || "send_error",
          error: errMsg,
          detail: result.data?.detail || null,
        });
        return cardActionError(errMsg);
      } catch (err) {
        const freshLedger = loadLedger();
        if (freshLedger.drafts[args.draftId]) {
          freshLedger.drafts[args.draftId].status = "failed";
          freshLedger.drafts[args.draftId].error = err.message;
        }
        saveLedger(freshLedger);
        appendAudit({
          event: "send_failed",
          draftId: args.draftId,
          chatId: draft.chatId,
          error: err.message,
        });
        return cardActionError(`发送异常：${err.message}`);
      }
    }
  );

  server.registerTool(
    "draft_sns_reply",
    {
      title: "回复朋友圈评论并弹出发送确认卡",
      description: `在微信同步群（wx:*）里回复这个人最近一条评论你朋友圈（或在朋友圈回复你）的评论：自动从本地朋友圈消息库找到那条评论，弹出 TaskBar 确认卡，${OWNER_NAME}本人点「回复朋友圈」后由 Mac 微信在锁屏下执行。\`content\` 是要发出的原文（不经 styleAdapter 改写）。只回私聊消息时用 draft_wechat_reply。`,
      inputSchema: {
        content: z
          .string()
          .min(1, "content 不能为空")
          .max(500, "朋友圈回复不超过 500 字")
          .describe("要在朋友圈评论下回复的原文，原样发出。"),
      },
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: false, openWorldHint: false },
    },
    async (args, extra) => {
      let chatId;
      try {
        chatId = resolveChatId(extra?._meta);
      } catch (err) {
        return { isError: true, content: [{ type: "text", text: err.message }] };
      }
      if (chatId.endsWith("@chatroom")) {
        return { isError: true, content: [{ type: "text", text: "朋友圈回复只在个人微信群里可用" }] };
      }
      let t;
      try {
        t = (await runPythonJson(SYSTEM_PYTHON, SNS_TARGET_SCRIPT, [chatId], null, 20_000)).data;
      } catch (err) {
        return { isError: true, content: [{ type: "text", text: `读取朋友圈评论失败：${err.message}` }] };
      }
      if (!t || t.error) {
        return { isError: true, content: [{ type: "text", text: `找不到可回复的朋友圈评论：${t?.error || "未知错误"}` }] };
      }
      const message = args.content.trim();
      const draftId = `wxsns_${randomUUID().replace(/-/g, "").slice(0, 16)}`;
      const cardId = `wechat-sns:${draftId}`;
      const ledger = loadLedger();
      ledger.drafts[draftId] = {
        draftId,
        cardId,
        kind: "sns_reply",
        chatId: t.chatId,
        displayName: t.displayName,
        commentText: t.commentText,
        commentTime: t.commentTime,
        feedTid: t.feedTid,
        feedSummary: t.feedSummary,
        message,
        status: "pending",
        createdAt: Date.now(),
      };
      saveLedger(ledger);
      appendAudit({ event: "sns_draft_created", draftId, chatId: t.chatId, feedTid: t.feedTid });

      const cardArgs = { draftId, chatId: t.chatId, displayName: t.displayName, feedTid: t.feedTid, message };
      const feedLabel = t.feedMine ? `你的「${t.feedSummary}」` : `「${t.feedSummary}」`;
      const envelope = createMcpConfirmCard({
        cardId,
        title: `回复朋友圈 · ${t.displayName}`,
        subtitle: `${feedLabel} · ${t.commentTimeLabel}`,
        description: `对方评论：${t.commentText}\n\n你回复：${message}`,
        defaultExpanded: true,
        actionLabel: "回复朋友圈",
        server: SERVER_NAME,
        toolName: "execute_sns_reply",
        arguments: cardArgs,
      });
      const summary = `已生成朋友圈回复确认卡：在${feedLabel}下回复 ${t.displayName}（评论：${t.commentText}）——「${message}」。请点卡上的「回复朋友圈」确认，需电脑处于锁屏状态。`;
      return cardToolResult(summary, envelope);
    }
  );

  server.registerTool(
    "execute_sns_reply",
    {
      title: "执行朋友圈回复（仅限 TaskBar 点卡确认回调）",
      description: `内部执行工具：仅在${OWNER_NAME}本人点击「回复朋友圈」确认卡时执行。AI 不可直接调用。`,
      inputSchema: {
        draftId: z.string().min(1).max(64),
        chatId: z.string().min(1).max(128),
        displayName: z.string().min(1).max(200),
        feedTid: z.string().min(1).max(40),
        message: z.string().min(1).max(500),
      },
      annotations: { readOnlyHint: false, destructiveHint: true, idempotentHint: false, openWorldHint: true },
    },
    async (args, extra) => {
      const expectedCardId = `wechat-sns:${args.draftId}`;
      const meta = extra?._meta && typeof extra._meta === "object" ? extra._meta : {};
      const verified = await verifyHumanConfirmation({
        meta,
        toolName: "execute_sns_reply",
        args,
        expectedCardId,
        rejectEvent: "sns_rejected",
      });
      if (verified.error) return verified.error;
      const { human, authMode } = verified;

      const ledger = loadLedger();
      if (ledger.consumedJtis[human.jti]) {
        return cardActionError("该确认卡已使用，已阻止重复操作");
      }
      const draft = ledger.drafts[args.draftId];
      if (!draft || draft.kind !== "sns_reply") {
        return cardActionError("草稿已过期或不存在，请重新生成");
      }
      if (draft.chatId !== args.chatId || draft.feedTid !== args.feedTid || draft.message !== args.message) {
        appendAudit({ event: "sns_rejected", reason: "payload_mismatch", draftId: args.draftId });
        return cardActionError("卡片内容与草稿记录不一致，已拒绝");
      }
      if (draft.status === "sent") return cardActionError("这条朋友圈回复已发出，已阻止重复操作");
      if (draft.status === "sending") return cardActionError("正在回复中，请勿重复点击");
      draft.status = "sending";
      draft.authMode = authMode;
      draft.confirmedBy = human.confirmedBy;
      draft.confirmedAt = Date.now();
      ledger.consumedJtis[human.jti] = Date.now();
      saveLedger(ledger);

      const finish = (status, patch) => {
        const l = loadLedger();
        if (l.drafts[args.draftId]) Object.assign(l.drafts[args.draftId], { status, ...patch });
        saveLedger(l);
      };
      try {
        const result = await enqueueGuiSend(() =>
          runPythonJson(
            SYSTEM_PYTHON,
            MAC_SNS_SCRIPT,
            [],
            {
              authSecret: LOCAL_SECRET,
              chatId: draft.chatId,
              displayName: draft.displayName,
              commentText: draft.commentText,
              feedTid: draft.feedTid,
              feedSummary: draft.feedSummary,
              message: draft.message,
              dryRun: false,
            },
            240_000
          )
        );
        if (result.code === 0 && result.data?.ok) {
          finish("sent", { sentAt: Date.now(), verified: result.data.verified });
          appendAudit({ event: "sns_succeeded", draftId: args.draftId, chatId: draft.chatId, verified: result.data.verified, confirmedBy: human.confirmedBy });
          return cardActionSuccess({
            statusLabel: "已回复",
            text: `已在朋友圈回复「${draft.displayName}」：${draft.message}（核验：${result.data.verified === "db" ? "本地朋友圈库" : "屏幕"}）。`,
            result: { chatId: draft.chatId, displayName: draft.displayName, verified: result.data.verified },
          });
        }
        const errMsg = result.data?.error || result.stderr || "朋友圈回复失败";
        finish("failed", { error: errMsg });
        appendAudit({ event: "sns_failed", draftId: args.draftId, code: result.data?.code, error: errMsg });
        return cardActionError(errMsg);
      } catch (err) {
        finish("failed", { error: err.message });
        appendAudit({ event: "sns_failed", draftId: args.draftId, error: err.message });
        return cardActionError(`回复异常：${err.message}`);
      }
    }
  );

  async function draftSnsInteract(action, args, extra) {
    let chatId;
    try {
      chatId = resolveChatId(extra?._meta);
    } catch (err) {
      return { isError: true, content: [{ type: "text", text: err.message }] };
    }
    if (chatId.endsWith("@chatroom")) {
      return { isError: true, content: [{ type: "text", text: "朋友圈点赞 / 评论只在个人微信群里可用" }] };
    }
    const tidArg = args.feedTid ? String(args.feedTid).trim() : "";
    let t;
    try {
      t = (await runPythonJson(SYSTEM_PYTHON, SNS_FEED_SCRIPT, tidArg ? [chatId, tidArg] : [chatId], null, 20_000)).data;
    } catch (err) {
      return { isError: true, content: [{ type: "text", text: `读取朋友圈动态失败：${err.message}` }] };
    }
    if (!t || t.error) {
      return { isError: true, content: [{ type: "text", text: `找不到这条朋友圈动态：${t?.error || "未知错误"}` }] };
    }
    const isLinkWithTitle = t.feedSummary?.startsWith("[链接] ") && t.feedSummary.slice("[链接] ".length).trim().length > 0;
    if (!t.feedSummary || (t.feedSummary.startsWith("[") && !isLinkWithTitle)) {
      return { isError: true, content: [{ type: "text", text: "这条动态没有文字，时间线里没法可靠定位，暂不支持" }] };
    }
    if (action === "like" && t.liked) {
      return { content: [{ type: "text", text: `「${t.feedSummary}」已经点过赞了，没出卡。` }] };
    }
    const message = action === "comment" ? String(args.content || "").trim() : "";
    const draftId = `wxsnsi_${randomUUID().replace(/-/g, "").slice(0, 16)}`;
    const cardId = `wechat-snsi:${draftId}`;
    const ledger = loadLedger();
    ledger.drafts[draftId] = {
      draftId, cardId, kind: "sns_interact", action,
      chatId: t.chatId, displayName: t.displayName, feedTid: t.feedTid, feedSummary: t.feedSummary,
      message, status: "pending", createdAt: Date.now(),
    };
    saveLedger(ledger);
    appendAudit({ event: "snsi_draft_created", draftId, action, chatId: t.chatId, feedTid: t.feedTid });
    const cardArgs = { draftId, action, chatId: t.chatId, displayName: t.displayName, feedTid: t.feedTid, message };
    const verb = action === "like" ? "点赞" : "评论";
    const envelope = createMcpConfirmCard({
      cardId,
      title: `朋友圈${verb} · ${t.displayName}`,
      subtitle: `「${t.feedSummary}」 · ${t.createTimeLabel}`,
      description: action === "like" ? `给 ${t.displayName} 的「${t.feedSummary}」点赞` : `评论 ${t.displayName} 的「${t.feedSummary}」：\n\n${message}`,
      defaultExpanded: true,
      actionLabel: action === "like" ? "点赞" : "发评论",
      server: SERVER_NAME,
      toolName: "execute_sns_interact",
      arguments: cardArgs,
    });
    const summary = action === "like"
      ? `已生成朋友圈点赞确认卡：${t.displayName} 的「${t.feedSummary}」（${t.createTimeLabel}）。需电脑处于锁屏状态。`
      : `已生成朋友圈评论确认卡：在 ${t.displayName} 的「${t.feedSummary}」（${t.createTimeLabel}）下评论「${message}」。需电脑处于锁屏状态。`;
    return cardToolResult(summary, envelope);
  }

  server.registerTool(
    "draft_sns_like",
    {
      title: "给这个人的朋友圈动态点赞（出确认卡）",
      description: `在个人微信同步群（wx:*）里给这个人最新一条朋友圈动态点赞（可选 feedTid 指定某条，来自朋友圈推送的「动态ID」）。弹出 TaskBar 确认卡，${OWNER_NAME}本人点「点赞」后锁屏操作 Mac 微信执行。已赞过的不出卡。`,
      inputSchema: {
        feedTid: z.string().regex(/^-?\d{1,20}$/).optional().describe("可选：动态ID（朋友圈推送里的 〔动态ID …〕）；不传取这个人最新一条"),
      },
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: false, openWorldHint: false },
    },
    async (args, extra) => draftSnsInteract("like", args, extra)
  );

  server.registerTool(
    "draft_sns_comment",
    {
      title: "评论这个人的朋友圈动态（出确认卡）",
      description: `在个人微信同步群（wx:*）里评论这个人最新一条朋友圈动态（可选 feedTid 指定某条）。\`content\` 是评论原文，原样发出、不经 styleAdapter。弹出 TaskBar 确认卡，${OWNER_NAME}本人点「发评论」后锁屏操作 Mac 微信执行。回复别人在你朋友圈下的评论用 draft_sns_reply。`,
      inputSchema: {
        content: z.string().min(1, "content 不能为空").max(500, "朋友圈评论不超过 500 字").describe("评论原文，原样发出。"),
        feedTid: z.string().regex(/^-?\d{1,20}$/).optional().describe("可选：动态ID；不传取这个人最新一条"),
      },
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: false, openWorldHint: false },
    },
    async (args, extra) => draftSnsInteract("comment", args, extra)
  );

  server.registerTool(
    "execute_sns_interact",
    {
      title: "执行朋友圈点赞 / 评论（仅限 TaskBar 点卡确认回调）",
      description: `内部执行工具：仅在${OWNER_NAME}本人点击朋友圈点赞 / 评论确认卡时执行。AI 不可直接调用。`,
      inputSchema: {
        draftId: z.string().min(1).max(64),
        action: z.enum(["like", "comment"]),
        chatId: z.string().min(1).max(128),
        displayName: z.string().min(1).max(200),
        feedTid: z.string().min(1).max(40),
        message: z.string().max(500),
      },
      annotations: { readOnlyHint: false, destructiveHint: true, idempotentHint: false, openWorldHint: true },
    },
    async (args, extra) => {
      const expectedCardId = `wechat-snsi:${args.draftId}`;
      const meta = extra?._meta && typeof extra._meta === "object" ? extra._meta : {};
      const verified = await verifyHumanConfirmation({
        meta,
        toolName: "execute_sns_interact",
        args,
        expectedCardId,
        rejectEvent: "snsi_rejected",
      });
      if (verified.error) return verified.error;
      const { human, authMode } = verified;

      const ledger = loadLedger();
      if (ledger.consumedJtis[human.jti]) return cardActionError("该确认卡已使用，已阻止重复操作");
      const draft = ledger.drafts[args.draftId];
      if (!draft || draft.kind !== "sns_interact") return cardActionError("草稿已过期或不存在，请重新生成");
      if (draft.chatId !== args.chatId || draft.feedTid !== args.feedTid || draft.message !== args.message || draft.action !== args.action) {
        appendAudit({ event: "snsi_rejected", reason: "payload_mismatch", draftId: args.draftId });
        return cardActionError("卡片内容与草稿记录不一致，已拒绝");
      }
      if (draft.status === "sent") return cardActionError("这张卡已执行过，已阻止重复操作");
      if (draft.status === "sending") return cardActionError("正在执行中，请勿重复点击");
      draft.status = "sending";
      draft.authMode = authMode;
      draft.confirmedBy = human.confirmedBy;
      draft.confirmedAt = Date.now();
      ledger.consumedJtis[human.jti] = Date.now();
      saveLedger(ledger);
      const finish = (status, patch) => {
        const l = loadLedger();
        if (l.drafts[args.draftId]) Object.assign(l.drafts[args.draftId], { status, ...patch });
        saveLedger(l);
      };
      const verb = draft.action === "like" ? "点赞" : "评论";
      try {
        const result = await enqueueGuiSend(() =>
          runPythonJson(
            SYSTEM_PYTHON,
            MAC_SNS_INTERACT_SCRIPT,
            [],
            {
              authSecret: LOCAL_SECRET,
              action: draft.action,
              chatId: draft.chatId,
              displayName: draft.displayName,
              feedTid: draft.feedTid,
              feedSummary: draft.feedSummary,
              message: draft.message,
              dryRun: false,
            },
            420_000
          )
        );
        if (result.code === 0 && result.data?.ok) {
          finish("sent", { sentAt: Date.now(), verified: result.data.verified, already: !!result.data.already });
          appendAudit({ event: "snsi_succeeded", draftId: args.draftId, action: draft.action, chatId: draft.chatId, verified: result.data.verified, confirmedBy: human.confirmedBy });
          const what = draft.action === "like" ? (result.data.already ? "之前已赞过" : "已点赞") : `已评论：${draft.message}`;
          return cardActionSuccess({
            statusLabel: draft.action === "like" ? "已点赞" : "已评论",
            text: `${draft.displayName} 的「${draft.feedSummary}」${what}（核验：${result.data.verified === "db" ? "本地朋友圈库" : "屏幕"}）。`,
            result: { chatId: draft.chatId, action: draft.action, verified: result.data.verified },
          });
        }
        const errMsg = result.data?.error || result.stderr || `朋友圈${verb}失败`;
        finish("failed", { error: errMsg });
        appendAudit({ event: "snsi_failed", draftId: args.draftId, code: result.data?.code, error: errMsg });
        return cardActionError(errMsg);
      } catch (err) {
        finish("failed", { error: err.message });
        appendAudit({ event: "snsi_failed", draftId: args.draftId, error: err.message });
        return cardActionError(`${verb}异常：${err.message}`);
      }
    }
  );

  return server;
}

// ---- HTTP server (127.0.0.1 only) ----

async function readBody(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > 1_048_576) throw new Error("Request body too large");
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString("utf8");
}

const httpServer = createServer(async (req, res) => {
  try {
    const url = new URL(req.url || "/", `http://${HOST}:${PORT}`);

    if (url.pathname === "/health" && req.method === "GET") {
      const styleAdapterHealth = await styleAdapter.health();
      let luStatus = null;
      try {
        const p = await runPythonJson(SYSTEM_PYTHON, WX_GUI_SCRIPT, ["status"], null, 10_000);
        luStatus = p.data;
      } catch (e) {
        luStatus = { error: e.message };
      }
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(
        JSON.stringify({
          ok: true,
          service: SERVER_NAME,
          pid: process.pid,
          styleAdapter: styleAdapterHealth,
          lockedUse: luStatus,
        })
      );
      return;
    }

    if (url.pathname !== "/mcp") {
      res.writeHead(404, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: "not_found" }));
      return;
    }

    if (!verifyLocalSecret(req.headers["x-local-bridge-secret"])) {
      res.writeHead(401, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: "unauthorized" }));
      return;
    }

    if (req.method === "DELETE") {
      res.writeHead(204).end();
      return;
    }

    if (req.method !== "POST") {
      res.writeHead(405, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: "method_not_allowed" }));
      return;
    }

    const rawBody = await readBody(req);
    const parsedBody = rawBody ? JSON.parse(rawBody) : undefined;

    const server = createWechatReplyMcpServer();
    const transport = new StreamableHTTPServerTransport({
      sessionIdGenerator: undefined,
      enableJsonResponse: true,
    });

    res.on("close", () => {
      transport.close().catch(() => {});
      server.close().catch(() => {});
    });

    await server.connect(transport);
    await transport.handleRequest(req, res, parsedBody);
  } catch (err) {
    console.error("[wechat-reply-mcp] request error:", err?.stack || err);
    if (!res.headersSent) {
      res.writeHead(500, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: err?.message || "internal_error" }));
    }
  }
});

httpServer.listen(PORT, HOST, () => {
  console.log(
    `[wechat-reply-mcp] listening on http://${HOST}:${PORT}/mcp (server=${SERVER_NAME}, styleAdapter=${styleAdapter.enabled ? "enabled" : "passthrough"}, pid=${process.pid})`
  );
});

for (const sig of ["SIGINT", "SIGTERM"]) {
  process.on(sig, () => {
    console.log(`[wechat-reply-mcp] ${sig} received, shutting down...`);
    httpServer.close(() => process.exit(0));
  });
}
