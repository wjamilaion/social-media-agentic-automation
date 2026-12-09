// Shared helpers for the dashboard, settings and sign-in pages.
const $ = id => document.getElementById(id);
const esc = s => (s ?? "").toString().replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

class ApiError extends Error { constructor(status, msg){ super(msg); this.status = status; } }

// JSON API call. A 401 sends the browser to sign in; other errors throw with the server's message.
async function api(path, opts = {}){
  const r = await fetch(path, {headers: {"Content-Type": "application/json"}, credentials: "same-origin", ...opts});
  let body = null;
  try { body = await r.json(); } catch(e) {}
  if (r.status === 401 && !path.startsWith("/api/auth/login")){
    location.href = "/login?next=" + encodeURIComponent(location.pathname + location.hash);
    throw new ApiError(401, "Sign in required");
  }
  if (!r.ok){
    const d = body?.detail;
    throw new ApiError(r.status, Array.isArray(d) ? d.map(x => x.msg).join("; ") : (d || `Request failed (${r.status})`));
  }
  return body;
}
const post = (path, data, method = "POST") => api(path, {method, body: JSON.stringify(data ?? {})});

async function signOut(){ await api("/api/auth/logout", {method: "POST"}); location.href = "/login"; }

function lsGet(k){ try { return localStorage.getItem(k); } catch(e) { return null; } }
function lsSet(k, v){ try { localStorage.setItem(k, v); } catch(e) {} }

function toast(msg, bad = false){
  let t = $("toast");
  if (!t){ t = document.createElement("div"); t.id = "toast"; document.body.appendChild(t); }
  t.textContent = msg; t.className = bad ? "show bad" : "show";
  clearTimeout(t._h); t._h = setTimeout(() => t.className = "", 3500);
}
