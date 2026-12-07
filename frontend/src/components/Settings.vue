<script setup>
import { onActivated, ref } from "vue";
import { ownerFetch, ownerOriginIsSecure, renewOwnerSession } from "../lib/ownerSession";

const emit = defineEmits(["credentials-changed"]);

const authToken = ref("");
const secureOwnerOrigin = ownerOriginIsSecure();
const ct0 = ref("");
const configured = ref(false);
const managedInApp = ref(false);
const hasSavedCredentials = ref(false);
const loading = ref(true);
const statusKnown = ref(false);
const sessionSetupComplete = ref(false);
const saving = ref(false);
const clearing = ref(false);
const error = ref("");
const notice = ref("");
let statusRequestVersion = 0;
const assigningHistory = ref(false);

async function loadStatus() {
  const requestVersion = ++statusRequestVersion;
  loading.value = true;
  error.value = "";
  statusKnown.value = false;
  sessionSetupComplete.value = false;
  const [sessionResult, statusResult] = await Promise.allSettled([
    renewOwnerSession(),
    fetch("/api/settings/twitter-auth", { signal: AbortSignal.timeout(10_000) }).then(async response => {
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(body.detail || "Unable to read X connection status.");
      if (typeof body.configured !== "boolean" || typeof body.managed_in_app !== "boolean" || typeof body.saved_in_app !== "boolean") throw new Error("X connection status response was invalid.");
      return body;
    }),
  ]);
  if (requestVersion === statusRequestVersion) {
    if (statusResult.status === "fulfilled") {
      const body = statusResult.value;
      configured.value = body.configured === true;
      managedInApp.value = body.managed_in_app === true;
      hasSavedCredentials.value = body.saved_in_app === true;
      statusKnown.value = true;
      if (body.ok === false) error.value = body.detail || "Saved credentials could not be read.";
    } else {
      error.value = statusResult.reason?.message || "Unable to read X connection status.";
    }
    if (sessionResult.status === "rejected") {
      if (!error.value) error.value = sessionResult.reason?.message || "Unable to verify the local app session.";
    }
  }
  if (requestVersion === statusRequestVersion) {
    sessionSetupComplete.value = sessionResult.status === "fulfilled";
    loading.value = false;
  }
}

async function saveCredentials() {
  if (!authToken.value.trim() || !ct0.value.trim() || saving.value || clearing.value || assigningHistory.value || !sessionSetupComplete.value) return;
  saving.value = true;
  error.value = "";
  notice.value = "";
  try {
    await renewOwnerSession();
    const response = await fetch("/api/settings/twitter-auth", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auth_token: authToken.value.trim(), ct0: ct0.value.trim() }),
      signal: AbortSignal.timeout(15_000),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok || body.ok !== true) throw Object.assign(new Error(body.detail || "Unable to save X credentials."), { status: response.status });
    statusRequestVersion += 1;
    loading.value = false;
    sessionSetupComplete.value = true;
    configured.value = body.configured === true;
    managedInApp.value = body.managed_in_app === true;
    hasSavedCredentials.value = body.saved_in_app === true;
    statusKnown.value = true;
    authToken.value = "";
    ct0.value = "";
    notice.value = "Credentials saved on this computer. Refresh the feed to reconnect.";
    emit("credentials-changed");
  } catch (failure) {
    if (failure.status === 403) sessionSetupComplete.value = false;
    error.value = failure.message || "Unable to save X credentials.";
  } finally {
    saving.value = false;
  }
}

async function clearCredentials() {
  if (saving.value || clearing.value || assigningHistory.value || !sessionSetupComplete.value) return;
  clearing.value = true;
  error.value = "";
  notice.value = "";
  try {
    await renewOwnerSession();
    const response = await fetch("/api/settings/twitter-auth", { method: "DELETE", signal: AbortSignal.timeout(15_000) });
    const body = await response.json().catch(() => ({}));
    if (!response.ok || body.ok !== true) throw Object.assign(new Error(body.detail || "Unable to remove saved credentials."), { status: response.status });
    statusRequestVersion += 1;
    loading.value = false;
    sessionSetupComplete.value = true;
    configured.value = body.configured === true;
    managedInApp.value = body.managed_in_app === true;
    hasSavedCredentials.value = body.saved_in_app === true;
    statusKnown.value = true;
    notice.value = configured.value
      ? "App-saved credentials removed. The backend environment still provides X credentials."
      : "App-saved credentials removed.";
    emit("credentials-changed");
  } catch (failure) {
    if (failure.status === 403) sessionSetupComplete.value = false;
    error.value = failure.message || "Unable to remove saved credentials.";
  } finally {
    clearing.value = false;
  }
}

async function assignPreviousActivity() {
  if (!secureOwnerOrigin || assigningHistory.value || saving.value || clearing.value || !sessionSetupComplete.value) return;
  assigningHistory.value = true;
  error.value = "";
  notice.value = "";
  try {
    await renewOwnerSession();
    const accountResponse = await ownerFetch("/api/settings/twitter-account", { signal: AbortSignal.timeout(15_000) });
    const account = await accountResponse.json().catch(() => ({}));
    if (!accountResponse.ok || !account.account_id) throw new Error(account.detail || "Unable to verify the active X account.");
    if (!window.confirm(`Associate unassigned activity with X account ${account.account_id}? Continue only if this is the account that created those likes and bookmarks.`)) return;
    const response = await ownerFetch("/api/growth/history/assign-current-account", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ account_id: account.account_id }), signal: AbortSignal.timeout(15_000),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok || body.ok !== true) throw new Error(body.detail || "Unable to associate previous activity.");
    notice.value = `Associated ${body.assigned} previous activity record${body.assigned === 1 ? "" : "s"} with the current X account.`;
  } catch (failure) {
    if (failure.status === 403) sessionSetupComplete.value = false;
    error.value = failure.message || "Unable to associate previous activity.";
  } finally {
    assigningHistory.value = false;
  }
}

onActivated(loadStatus);
</script>

<template>
  <main class="settings-view" aria-labelledby="settings-title">
    <header class="settings-heading">
      <div>
        <p class="settings-eyebrow">Connection</p>
        <h2 id="settings-title">X account</h2>
        <p class="settings-description">Connect the Twitter CLI with your X session cookies. OpenCLI publishes posts and replies using the X account signed in to Chrome.</p>
      </div>
      <span v-if="!loading" class="settings-status" :class="configured ? 'is-connected' : 'is-disconnected'">
        <span aria-hidden="true"></span>{{ !statusKnown ? "Status unavailable" : configured ? "Credentials available" : "Not connected" }}
      </span>
    </header>

    <section class="settings-card" aria-labelledby="x-credentials-title">
      <div class="settings-card-heading">
        <div>
          <h3 id="x-credentials-title">Session cookies</h3>
          <p v-if="managedInApp" class="settings-help">Credentials are saved by this app on this computer.</p>
          <p v-else-if="configured" class="settings-help">Credentials are currently provided by the backend environment.</p>
          <p v-else class="settings-help">Enter both cookie values from your signed-in x.com browser session.</p>
        </div>
        <button v-if="hasSavedCredentials" class="button button-quiet settings-remove" type="button" :disabled="saving || clearing || assigningHistory || !sessionSetupComplete" @click="clearCredentials">
          {{ clearing ? "Removing…" : "Remove saved credentials" }}
        </button>
      </div>

      <form class="settings-form" @submit.prevent="saveCredentials">
        <label class="settings-label" for="x-auth-token">auth_token</label>
        <input id="x-auth-token" v-model="authToken" type="password" autocomplete="new-password" autocapitalize="off" spellcheck="false" placeholder="Paste the auth_token cookie" :disabled="saving || clearing || !secureOwnerOrigin" required />
        <label class="settings-label" for="x-ct0">ct0</label>
        <input id="x-ct0" v-model="ct0" type="password" autocomplete="new-password" autocapitalize="off" spellcheck="false" placeholder="Paste the ct0 cookie" :disabled="saving || clearing || !secureOwnerOrigin" required />
        <p v-if="!secureOwnerOrigin" class="settings-message is-error" role="alert">Saving credentials requires HTTPS for network access. Use localhost or configure HTTPS for LAN access.</p>
        <button class="button" type="button" :disabled="!sessionSetupComplete || !secureOwnerOrigin || assigningHistory || saving || clearing" @click="assignPreviousActivity">{{ assigningHistory ? "Associating…" : "Associate previous activity with this X account" }}</button>
        <p class="settings-help settings-security-note">These values grant access to your X account. They’re stored in a file readable only by your computer user and are never returned to the page.</p>
        <p v-if="error" class="settings-message is-error" role="alert">{{ error }}</p>
        <button v-if="!loading && (!sessionSetupComplete || !statusKnown)" class="button settings-retry" type="button" @click="loadStatus">Retry local session</button>
        <p v-if="notice" class="settings-message is-success" role="status">{{ notice }}</p>
        <footer class="settings-actions">
          <button class="button button-primary" type="submit" :disabled="saving || clearing || assigningHistory || !secureOwnerOrigin || !sessionSetupComplete || !authToken.trim() || !ct0.trim()">
            {{ saving ? "Saving…" : "Save credentials" }}
          </button>
        </footer>
      </form>
    </section>
  </main>
</template>
