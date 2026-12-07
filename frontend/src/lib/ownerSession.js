let ownerPassword = "";

export function ownerOriginIsSecure() {
  if (!globalThis.location) return true;
  if (globalThis.location.protocol === "https:") return true;
  const host = globalThis.location?.hostname?.replace(/^\[|\]$/g, "").toLowerCase();
  if (host === "localhost") return true;
  try { return Boolean(host && isLoopback(host)); }
  catch { return false; }
}

function isLoopback(host) {
  if (host === "::1") return true;
  const parts = host.split(".").map(Number);
  return parts.length === 4 && parts[0] === 127 && parts.every(part => Number.isInteger(part) && part >= 0 && part <= 255);
}

function boundedSignal(signal, timeoutMs = 10_000) {
  const timeout = AbortSignal.timeout(timeoutMs);
  return signal ? AbortSignal.any([signal, timeout]) : timeout;
}

export async function establishOwnerSession(password = ownerPassword, options = {}) {
  if (!ownerOriginIsSecure()) throw new Error("Owner sign-in requires HTTPS on a network address. Use localhost or configure HTTPS for LAN access.");
  if (!password) throw new Error("Enter the local owner password to continue.");
  const response = await fetch("/api/settings/twitter-auth/session", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ password }),
    signal: boundedSignal(options.signal),
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok || body.ok !== true) {
    const error = new Error(body.detail || "Unable to verify the local app owner.");
    error.status = response.status;
    throw error;
  }
  ownerPassword = password;
}

export async function renewOwnerSession(options = {}) {
  if (!ownerOriginIsSecure()) throw new Error("Owner sessions require HTTPS on a network address. Use localhost or configure HTTPS for LAN access.");
  const response = await fetch("/api/settings/owner-session", {
    method: "POST",
    signal: boundedSignal(options.signal),
  });
  if (response.ok) return;
  if (response.status === 403 && ownerPassword) {
    try { return await establishOwnerSession(ownerPassword, options); }
    catch (error) {
      if (error.status === 403) globalThis.dispatchEvent?.(new CustomEvent("owner-session-expired", { detail: error }));
      throw error;
    }
  }
  const body = await response.json().catch(() => ({}));
  const error = new Error(body.detail || "The local app session expired. Sign in again.");
  error.status = response.status;
  if (response.status === 403) globalThis.dispatchEvent?.(new CustomEvent("owner-session-expired", { detail: error }));
  throw error;
}

export async function ownerFetch(input, init = {}) {
  let response = await fetch(input, init);
  if (response.status === 403) {
    try {
      await renewOwnerSession({ signal: init.signal });
    } catch (error) {
      throw error;
    }
    response = await fetch(input, init);
    if (response.status === 403) globalThis.dispatchEvent?.(new CustomEvent("owner-session-expired", { detail: { message: "The local app session expired. Sign in again." } }));
  }
  return response;
}
