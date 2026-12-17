/**
 * Tinsel Connect Phase 1 Relay (Cloudflare Workers + Durable Objects).
 *
 * One Durable Object (RelayRoom) per laptop hub room:
 *  - Laptop hub connects outbound:   wss://<relay>/ws/hub?room=<roomId>&secret=<hubSecret>
 *  - Phone / browser visits:         https://<relay>/r/<roomId>/...
 *  - Phone live WebSocket:           wss://<relay>/r/<roomId>/ws/client
 *
 * Zero cloud database of user data: the relay only forwards HTTP requests and
 * WebSocket frames down the laptop's outbound WebSocket tunnel. All auth tokens,
 * conversations, memories, and files stay strictly on the user's laptop.
 */

import { DurableObject } from "cloudflare:workers";

export interface Env {
  RELAY_ROOM: DurableObjectNamespace<RelayRoom>;
}

const ROOM_ID_RE = /^[a-zA-Z0-9_-]{8,48}$/;
const HTTP_TIMEOUT_MS = 60_000;

interface PendingHttp {
  resolve: (resp: Response) => void;
  timer: ReturnType<typeof setTimeout>;
}

export class RelayRoom extends DurableObject<Env> {
  private hubWs: WebSocket | null = null;
  private clients = new Map<string, WebSocket>();
  private pending = new Map<string, PendingHttp>();

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    ctx.blockConcurrencyWhile(async () => {
      this.ctx.storage.sql.exec(`
        CREATE TABLE IF NOT EXISTS room_meta (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL
        )
      `);
    });
  }

  private getSecret(): string | null {
    const rows = this.ctx.storage.sql
      .exec<{ value: string }>("SELECT value FROM room_meta WHERE key = 'secret'")
      .toArray();
    return rows.length ? rows[0].value : null;
  }

  private setSecret(secret: string): void {
    this.ctx.storage.sql.exec(
      "INSERT INTO room_meta(key, value) VALUES ('secret', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
      secret,
    );
  }

  async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url);

    // 1. Laptop hub outbound tunnel connection
    if (url.pathname === "/ws/hub") {
      if (request.headers.get("Upgrade")?.toLowerCase() !== "websocket") {
        return new Response("Expected WebSocket", { status: 426 });
      }
      const secret = url.searchParams.get("secret") || "";
      if (secret.length < 24) {
        return new Response("Missing or weak hub secret", { status: 401 });
      }
      const existing = this.getSecret();
      if (!existing) {
        this.setSecret(secret);
      } else if (existing !== secret) {
        return new Response("Invalid hub secret for this room", { status: 403 });
      }

      const pair = new WebSocketPair();
      const [client, server] = Object.values(pair);
      server.accept();

      if (this.hubWs) {
        try {
          this.hubWs.close(4409, "Replaced by new hub connection");
        } catch {
          // ignore
        }
      }
      this.hubWs = server;

      server.addEventListener("message", (ev) => {
        if (typeof ev.data === "string") {
          this.onHubMessage(ev.data);
        }
      });
      server.addEventListener("close", () => {
        if (this.hubWs === server) {
          this.hubWs = null;
          this.failAllPending("Laptop hub disconnected");
          for (const ws of this.clients.values()) {
            try {
              ws.close(1012, "Laptop hub offline");
            } catch {
              // ignore
            }
          }
          this.clients.clear();
        }
      });
      server.addEventListener("error", () => {
        if (this.hubWs === server) {
          this.hubWs = null;
        }
      });

      return new Response(null, { status: 101, webSocket: client });
    }

    // 2. Phone / browser client requests (prefix /r/<roomId> already stripped by Worker)
    if (!this.hubWs) {
      return new Response(OFFLINE_HTML, {
        status: 503,
        headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" },
      });
    }

    // 2a. Client WebSocket (/ws/client)
    if (url.pathname === "/ws/client" && request.headers.get("Upgrade")?.toLowerCase() === "websocket") {
      const pair = new WebSocketPair();
      const [client, server] = Object.values(pair);
      server.accept();
      const cid = crypto.randomUUID().slice(0, 12);
      this.clients.set(cid, server);
      this.sendHub({ type: "ws_open", cid, path: url.pathname + url.search });

      server.addEventListener("message", (ev) => {
        if (typeof ev.data === "string") {
          this.sendHub({ type: "ws_msg", cid, data: ev.data });
        }
      });
      server.addEventListener("close", () => {
        this.clients.delete(cid);
        this.sendHub({ type: "ws_close", cid });
      });
      return new Response(null, { status: 101, webSocket: client });
    }

    // 2b. HTTP request tunneled to local laptop hub
    const reqId = crypto.randomUUID().slice(0, 12);
    const headers: Record<string, string> = {};
    for (const [k, v] of request.headers.entries()) {
      const low = k.toLowerCase();
      if (low === "authorization" || low === "content-type" || low === "accept" || low === "x-forwarded-proto" || low === "x-forwarded-host") {
        headers[low] = v;
      }
    }
    headers["x-tinsel-relay"] = "1";

    let bodyB64 = "";
    if (request.method !== "GET" && request.method !== "HEAD") {
      const buf = await request.arrayBuffer();
      if (buf.byteLength > 15 * 1024 * 1024) {
        return new Response("Payload too large", { status: 413 });
      }
      bodyB64 = arrayBufferToBase64(buf);
    }

    const respPromise = new Promise<Response>((resolve) => {
      const timer = setTimeout(() => {
        this.pending.delete(reqId);
        resolve(new Response("Laptop hub timed out", { status: 504 }));
      }, HTTP_TIMEOUT_MS);
      this.pending.set(reqId, { resolve, timer });
    });

    this.sendHub({
      type: "http_req",
      id: reqId,
      method: request.method,
      path: url.pathname + url.search,
      headers,
      body_b64: bodyB64,
    });

    return respPromise;
  }

  private sendHub(frame: Record<string, unknown>): void {
    if (!this.hubWs) return;
    try {
      this.hubWs.send(JSON.stringify(frame));
    } catch {
      this.hubWs = null;
    }
  }

  private onHubMessage(raw: string): void {
    let msg: Record<string, unknown>;
    try {
      msg = JSON.parse(raw);
    } catch {
      return;
    }
    const kind = msg.type;
    if (kind === "ping") {
      this.sendHub({ type: "pong" });
      return;
    }
    if (kind === "http_resp") {
      const id = String(msg.id || "");
      const slot = this.pending.get(id);
      if (!slot) return;
      clearTimeout(slot.timer);
      this.pending.delete(id);
      const status = Number(msg.status || 200);
      const hdrs = new Headers();
      const rawHdrs = (msg.headers || {}) as Record<string, string>;
      for (const [k, v] of Object.entries(rawHdrs)) {
        hdrs.set(k, v);
      }
      const bytes = msg.body_b64 ? base64ToUint8Array(String(msg.body_b64)) : new Uint8Array();
      slot.resolve(new Response(bytes, { status, headers: hdrs }));
      return;
    }
    if (kind === "ws_msg") {
      const ws = this.clients.get(String(msg.cid || ""));
      if (ws && typeof msg.data === "string") {
        try {
          ws.send(msg.data);
        } catch {
          this.clients.delete(String(msg.cid || ""));
        }
      }
      return;
    }
    if (kind === "ws_close") {
      const cid = String(msg.cid || "");
      const ws = this.clients.get(cid);
      if (ws) {
        this.clients.delete(cid);
        try {
          ws.close(Number(msg.code || 1000));
        } catch {
          // ignore
        }
      }
    }
  }

  private failAllPending(reason: string): void {
    for (const [id, slot] of this.pending.entries()) {
      clearTimeout(slot.timer);
      slot.resolve(new Response(reason, { status: 503 }));
      this.pending.delete(id);
    }
  }
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);

    if (url.pathname === "/health") {
      return Response.json({ ok: true, service: "tinsel-connect-relay" });
    }

    // Laptop hub connects to /ws/hub?room=<roomId>&secret=<secret>
    if (url.pathname === "/ws/hub") {
      const room = url.searchParams.get("room") || "";
      if (!ROOM_ID_RE.test(room)) {
        return new Response("Invalid room ID", { status: 400 });
      }
      const stub = env.RELAY_ROOM.getByName(room);
      return stub.fetch(request);
    }

    // Phone / browser connects to /r/<roomId>/...
    const match = url.pathname.match(/^\/r\/([a-zA-Z0-9_-]{8,48})(\/.*)?$/);
    if (match) {
      const room = match[1];
      const innerPath = match[2] || "/";
      if (!match[2]) {
        return Response.redirect(`${url.origin}/r/${room}/${url.search}`, 302);
      }
      const innerUrl = new URL(request.url);
      innerUrl.pathname = innerPath;
      const fwdHeaders = new Headers(request.headers);
      fwdHeaders.set("x-forwarded-proto", url.protocol.replace(":", ""));
      fwdHeaders.set("x-forwarded-host", `${url.host}/r/${room}`);
      const fwd = new Request(innerUrl.toString(), {
        method: request.method,
        headers: fwdHeaders,
        body: request.method === "GET" || request.method === "HEAD" ? undefined : request.body,
      });
      const stub = env.RELAY_ROOM.getByName(room);
      return stub.fetch(fwd);
    }

    return new Response("Tinsel Connect Relay — open your device's pairing link or QR code.", {
      status: 200,
      headers: { "Content-Type": "text/plain; charset=utf-8" },
    });
  },
};

function arrayBufferToBase64(buf: ArrayBuffer): string {
  const bytes = new Uint8Array(buf);
  let bin = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    bin += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(bin);
}

function base64ToUint8Array(b64: string): Uint8Array {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) {
    out[i] = bin.charCodeAt(i);
  }
  return out;
}

const OFFLINE_HTML = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tinsel Connect — Computer Offline</title>
<style>
  body{margin:0;min-height:100dvh;display:grid;place-items:center;background:#09090b;color:#f4f4f5;font-family:-apple-system,BlinkMacSystemFont,Inter,sans-serif;padding:24px}
  .card{max-width:380px;width:100%;background:#18181b;border:1px solid #27272a;border-radius:14px;padding:24px;text-align:center}
  h1{font-size:18px;margin:0 0 8px;font-weight:600}
  p{font-size:14px;color:#a1a1aa;margin:0 0 20px;line-height:1.5}
  button{background:#f4f4f5;color:#09090b;border:0;border-radius:8px;padding:10px 18px;font-weight:600;font-size:14px;cursor:pointer}
</style>
</head>
<body>
  <div class="card">
    <h1>Computer is offline</h1>
    <p>Make sure Tinsel Connect is running on your computer and connected to the internet, then try again.</p>
    <button onclick="location.reload()">Retry</button>
  </div>
</body>
</html>`;
