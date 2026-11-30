/**
 * Cloudflare Worker for one-click HMAC-signed job feedback tracking.
 *
 * Security:
 * - Verifies HMAC-SHA256 signature over `${id}:${status}:${reason}`.
 * - GET serves a lightweight confirmation page that auto-POSTs in real browsers
 *   (`!navigator.webdriver`) so email security prefetch bots cannot mutate Turso.
 * - POST updates `jobs_cache` via Turso HTTP Pipeline API (/v2/pipeline).
 */

const VALID_STATUSES = new Set(["applied", "rejected"]);
const VALID_REASONS = new Set(["", "wrong_stack", "wrong_level", "other"]);

function hexToBytes(hex) {
  if (!/^[0-9a-f]{64}$/i.test(hex)) return null;
  const bytes = new Uint8Array(32);
  for (let i = 0; i < 32; i++) {
    bytes[i] = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  }
  return bytes;
}

async function verifyHmac(payload, sigHex, secret) {
  const sigBytes = hexToBytes(sigHex);
  if (!sigBytes || !secret) return false;

  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    enc.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["verify"]
  );
  return crypto.subtle.verify("HMAC", key, sigBytes, enc.encode(payload));
}

async function updateTursoStatus(env, urlHash, status, reason) {
  let baseUrl = (env.TURSO_URL || "").trim().replace(/\/+$/, "");
  if (baseUrl.startsWith("libsql://")) {
    baseUrl = "https://" + baseUrl.slice("libsql://".length);
  }

  const resp = await fetch(`${baseUrl}/v2/pipeline`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.TURSO_TOKEN}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      requests: [
        {
          type: "execute",
          stmt: {
            sql: `UPDATE jobs_cache
                  SET status = ?,
                      reject_reason = ?,
                      status_updated_at = CURRENT_TIMESTAMP
                  WHERE url_hash = ?`,
            args: [
              { type: "text", value: status },
              reason ? { type: "text", value: reason } : { type: "null", value: null },
              { type: "text", value: urlHash },
            ],
          },
        },
        { type: "close" },
      ],
    }),
  });

  if (!resp.ok) {
    const text = await resp.text();
    throw new Error(`Turso HTTP ${resp.status}: ${text}`);
  }
  const data = await resp.json();
  const first = data?.results?.[0];
  if (first?.type === "error") {
    throw new Error(first.error?.message || "Turso SQL error");
  }
}

function renderConfirmationHtml(id, status, reason, sig) {
  const label = status === "applied" ? "Marked as Applied" : `Rejected (${reason || "other"})`;
  const postUrl = `/track?${new URLSearchParams({ id, status, reason, sig }).toString()}`;
  return `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Job Feedback Tracker</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background:#f8fafc; display:flex; align-items:center; justify-content:center; min-height:100vh; margin:0; }
    .card { background:#fff; border:1px solid #e2e8f0; border-radius:12px; padding:28px; max-width:420px; text-align:center; box-shadow:0 4px 12px rgba(0,0,0,0.04); }
    .btn { background:#0f172a; color:#fff; border:none; border-radius:8px; padding:10px 18px; font-size:14px; font-weight:600; cursor:pointer; margin-top:14px; }
    .status { font-size:15px; color:#334155; margin-top:10px; }
  </style>
</head>
<body>
  <div class="card">
    <h2 style="margin:0;color:#0f172a;">Job Feedback</h2>
    <p id="msg" class="status">Confirming: <strong>${label}</strong>...</p>
    <button id="confirmBtn" class="btn" onclick="submitFeedback()">Confirm Update</button>
  </div>
  <script>
    async function submitFeedback() {
      const msg = document.getElementById("msg");
      const btn = document.getElementById("confirmBtn");
      btn.disabled = true;
      try {
        const res = await fetch(${JSON.stringify(postUrl)}, { method: "POST" });
        const data = await res.json();
        if (res.ok && data.ok) {
          msg.innerHTML = "✅ Saved: <strong>${label}</strong>. You can close this tab.";
          btn.style.display = "none";
        } else {
          msg.textContent = "❌ Error: " + (data.error || "Update failed");
          btn.disabled = false;
        }
      } catch (err) {
        msg.textContent = "❌ Network error. Click Confirm Update to retry.";
        btn.disabled = false;
      }
    }
    if (!navigator.webdriver) {
      submitFeedback();
    }
  </script>
</body>
</html>`;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname !== "/track") {
      return new Response("Not Found", { status: 404 });
    }

    const id = (url.searchParams.get("id") || "").trim();
    const status = (url.searchParams.get("status") || "").trim();
    const reason = (url.searchParams.get("reason") || "").trim();
    const sig = (url.searchParams.get("sig") || "").trim();

    if (!/^[0-9a-f]{64}$/i.test(id) || !VALID_STATUSES.has(status) || !VALID_REASONS.has(reason)) {
      return Response.json({ ok: false, error: "Invalid parameters" }, { status: 400 });
    }

    const valid = await verifyHmac(`${id}:${status}:${reason}`, sig, env.FEEDBACK_SECRET);
    if (!valid) {
      return Response.json({ ok: false, error: "Invalid signature" }, { status: 403 });
    }

    if (request.method === "GET") {
      return new Response(renderConfirmationHtml(id, status, reason, sig), {
        headers: { "Content-Type": "text/html; charset=utf-8" },
      });
    }

    if (request.method === "POST") {
      try {
        await updateTursoStatus(env, id, status, reason);
        return Response.json({ ok: true, id, status, reason });
      } catch (err) {
        return Response.json({ ok: false, error: err.message }, { status: 500 });
      }
    }

    return new Response("Method Not Allowed", { status: 405 });
  },
};
