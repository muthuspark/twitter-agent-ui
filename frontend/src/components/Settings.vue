<script setup>
import { onActivated, ref } from "vue";

const authToken = ref("");
const ct0 = ref("");
const configured = ref(false);
const managedInApp = ref(false);
const loading = ref(true);
const saving = ref(false);
const clearing = ref(false);
const error = ref("");
const notice = ref("");

async function loadStatus() {
  loading.value = true;
  error.value = "";
  try {
    const response = await fetch("/api/settings/twitter-auth");
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(body.detail || "Unable to read X connection status.");
    configured.value = body.configured === true;
    managedInApp.value = body.managed_in_app === true;
  } catch (failure) {
    error.value = failure.message || "Unable to read X connection status.";
  } finally {
    loading.value = false;
  }
}

async function saveCredentials() {
  if (!authToken.value.trim() || !ct0.value.trim() || saving.value) return;
  saving.value = true;
  error.value = "";
  notice.value = "";
  try {
    const response = await fetch("/api/settings/twitter-auth", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auth_token: authToken.value.trim(), ct0: ct0.value.trim() }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok || body.ok !== true) throw new Error(body.detail || "Unable to save X credentials.");
    configured.value = body.configured === true;
    managedInApp.value = body.managed_in_app === true;
    authToken.value = "";
    ct0.value = "";
    notice.value = "Credentials saved on this computer. Refresh the feed to reconnect.";
  } catch (failure) {
    error.value = failure.message || "Unable to save X credentials.";
  } finally {
    saving.value = false;
  }
}

async function clearCredentials() {
  if (clearing.value) return;
  clearing.value = true;
  error.value = "";
  notice.value = "";
  try {
    const response = await fetch("/api/settings/twitter-auth", { method: "DELETE" });
    const body = await response.json().catch(() => ({}));
    if (!response.ok || body.ok !== true) throw new Error(body.detail || "Unable to remove saved credentials.");
    configured.value = body.configured === true;
    managedInApp.value = body.managed_in_app === true;
    notice.value = configured.value
      ? "App-saved credentials removed. The backend environment still provides X credentials."
      : "App-saved credentials removed.";
  } catch (failure) {
    error.value = failure.message || "Unable to remove saved credentials.";
  } finally {
    clearing.value = false;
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
        <p class="settings-description">Connect the Twitter CLI with your X session cookies.</p>
      </div>
      <span v-if="!loading" class="settings-status" :class="configured ? 'is-connected' : 'is-disconnected'">
        <span aria-hidden="true"></span>{{ configured ? "Credentials available" : "Not connected" }}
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
        <button v-if="managedInApp" class="button button-quiet settings-remove" type="button" :disabled="clearing" @click="clearCredentials">
          {{ clearing ? "Removing…" : "Remove saved credentials" }}
        </button>
      </div>

      <form class="settings-form" @submit.prevent="saveCredentials">
        <label class="settings-label" for="x-auth-token">auth_token</label>
        <input id="x-auth-token" v-model="authToken" type="password" autocomplete="new-password" autocapitalize="off" spellcheck="false" placeholder="Paste the auth_token cookie" :disabled="saving" required />
        <label class="settings-label" for="x-ct0">ct0</label>
        <input id="x-ct0" v-model="ct0" type="password" autocomplete="new-password" autocapitalize="off" spellcheck="false" placeholder="Paste the ct0 cookie" :disabled="saving" required />
        <p class="settings-help settings-security-note">These values grant access to your X account. They’re stored in a file readable only by your computer user and are never returned to the page.</p>
        <p v-if="error" class="settings-message is-error" role="alert">{{ error }}</p>
        <p v-else-if="notice" class="settings-message is-success" role="status">{{ notice }}</p>
        <footer class="settings-actions">
          <button class="button button-primary" type="submit" :disabled="saving || !authToken.trim() || !ct0.trim()">
            {{ saving ? "Saving…" : "Save credentials" }}
          </button>
        </footer>
      </form>
    </section>
  </main>
</template>
