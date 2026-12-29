<script lang="ts">
  import { errorText, type ModelCatalog, type ServiceStatus } from './api';

  let { catalog, localCatalog, localError, loadingModels, refreshing, status, starting, error, refresh, start, setApiKey }: {
    catalog: ModelCatalog | null;
    localCatalog: ModelCatalog | null;
    localError: string;
    loadingModels: boolean;
    refreshing: boolean;
    status: ServiceStatus | null;
    starting: boolean;
    error: string;
    refresh: () => Promise<void>;
    start: () => Promise<void>;
    setApiKey: (body: { api_key: string; model: string } | Record<string, never>) => Promise<void>;
  } = $props();

  let apiKey = $state('');
  let apiModel = $state<string | null>(null);
  let editingKey = $state(false);
  let keyAction = $state<'apply' | 'remove' | null>(null);
  let keyError = $state('');
  let keyNotice = $state('');
  let modelId = $derived((apiModel ?? catalog?.api_model ?? '').trim());
  let ollamaError = $derived(localError || localCatalog?.error);
  let searchError = $derived(status?.search_error);
  let ollamaReady = $derived(Boolean(localCatalog && !ollamaError));
  let searchReady = $derived(Boolean(status && !searchError));

  function toggleKeyForm() {
    editingKey = !editingKey;
    apiKey = '';
    apiModel = editingKey ? catalog?.default_model ?? null : null;
    keyError = '';
    keyNotice = '';
  }

  async function updateKey(clear = false) {
    if (keyAction) return;
    keyNotice = '';
    if (!clear && (!apiKey.trim() || !modelId)) {
      keyError = 'Enter an API key and a model ID.';
      return;
    }
    keyAction = clear ? 'remove' : 'apply';
    keyError = '';
    try {
      await setApiKey(clear ? {} : { api_key: apiKey.trim(), model: modelId });
      apiKey = '';
      apiModel = null;
      editingKey = false;
      if (clear) keyNotice = 'API key removed.';
    } catch (error) {
      keyError = errorText(error);
    } finally {
      keyAction = null;
    }
  }
</script>

<section class="settings" aria-labelledby="settings-title">
  <h1 id="settings-title">Settings</h1>

  <section aria-labelledby="services-title">
    <div class="section-heading">
      <div>
        <h2 id="services-title">Local services</h2>
        <p>Run Ollama for local models and enable web search.</p>
      </div>
      <button class="primary" type="button" onclick={start} disabled={starting}>
        {starting ? 'Starting…' : error || (status && (ollamaError || searchError)) ? 'Retry services' : 'Start services'}
      </button>
    </div>
    {#if error}
      <p class="error" role="alert">{error}</p>
    {/if}
    <dl aria-live="polite">
      <div>
        <dt>Ollama</dt>
        <dd>
          <span class={['service-status', { ready: ollamaReady && !starting && !refreshing }]}>
            {starting ? 'Starting…' : refreshing ? 'Checking…'
              : ollamaError ? 'Unavailable' : ollamaReady ? 'Ready' : 'Not checked yet'}
          </span>
          {#if !starting && !refreshing && ollamaError}<p>{ollamaError}</p>{/if}
        </dd>
      </div>
      <div>
        <dt>Web search</dt>
        <dd>
          <span class={['service-status', { ready: searchReady && !starting }]}>
            {starting ? 'Starting…' : searchError ? 'Unavailable' : searchReady ? 'Ready' : 'Not checked yet'}
          </span>
          {#if !starting && searchError}<p>{searchError}</p>{/if}
        </dd>
      </div>
    </dl>
    <section class="local-models" aria-labelledby="local-models-title">
      <div class="section-heading">
        <h3 id="local-models-title">Installed models</h3>
        <button type="button" onclick={refresh} disabled={refreshing || starting}>
          {refreshing ? 'Refreshing…' : 'Refresh models'}
        </button>
      </div>
      <div aria-live="polite">
        {#if localCatalog?.models.length && ollamaReady}
          <ul class="models" aria-label="Installed Ollama models">
            {#each localCatalog.models as model (model)}
              <li><code>{model}</code></li>
            {/each}
          </ul>
        {:else if starting || refreshing}
          <p>Checking for installed models…</p>
        {:else if ollamaReady}
          <p>Install a model in Ollama, then select Refresh models.</p>
        {:else}
          <p>Connect to Ollama to see installed models.</p>
        {/if}
      </div>
    </section>
  </section>

  <section aria-labelledby="api-title">
    <h2 id="api-title">SuChat API key</h2>
    {#if catalog?.api_host}
      <p>Connect to <strong>{catalog.api_host}</strong> for this session. Applying or removing a key opens a new chat.</p>
      <div aria-live="polite">
        {#if catalog.api_key_active}
          <p><span class="service-status ready">Key active for this session</span> · <code>{catalog.default_model}</code></p>
        {:else if keyNotice}
          <p>{keyNotice}</p>
        {/if}
      </div>
      {#if catalog.api_key_active}
        <div class="actions key-actions">
          {#if catalog.api_allowed}
            <button type="button" disabled={Boolean(keyAction)} onclick={toggleKeyForm}
              aria-expanded={editingKey}>{editingKey ? 'Cancel change' : 'Change key'}</button>
          {/if}
          <button type="button" disabled={Boolean(keyAction)} onclick={() => updateKey(true)}>
            {keyAction === 'remove' ? 'Removing…' : 'Remove key'}
          </button>
        </div>
      {/if}
      {#if !catalog.api_allowed}
        <p>Set an HTTPS provider URL in <code>config.yaml</code> and restart Suto to use an API key.</p>
      {:else if !catalog.api_key_active || editingKey}
        <form onsubmit={(event) => { event.preventDefault(); void updateKey(); }} autocomplete="off">
          <div class="fields">
            <label>
              API key
              <input type="password" bind:value={apiKey} placeholder="Paste API key" autocomplete="off"
                spellcheck="false" maxlength="4096" required disabled={Boolean(keyAction)} />
            </label>
            <label>
              Model ID
              <input value={apiModel ?? catalog.api_model ?? ''} oninput={(event) => (apiModel = event.currentTarget.value)}
                placeholder="Enter the provider’s model ID" maxlength="256" required disabled={Boolean(keyAction)} />
            </label>
          </div>
          <div class="actions">
            <button class="primary" type="submit" disabled={Boolean(keyAction)}>
              {keyAction === 'apply' ? 'Applying…' : 'Use API key'}
            </button>
          </div>
        </form>
      {/if}
    {:else if loadingModels}
      <p>Loading provider settings…</p>
    {:else}
      <p>Open Suto Desktop through <code>main.py</code> to configure an API key.</p>
    {/if}
    {#if keyError}
      <p class="error" role="alert">{keyError}</p>
    {/if}
  </section>

  <p class="runtime-config">Edit <code>config.yaml</code> and restart Suto to change runtime defaults.</p>
</section>

<style>
  .settings { display: grid; gap: 28px; max-width: 660px; margin-inline: auto; }
  .settings > section { min-width: 0; }
  h1 { font-size: 28px; font-weight: 650; }
  h2 { font-size: 19px; font-weight: 600; }
  h3 { margin: 0; font-size: 15px; font-weight: 600; }
  .section-heading { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; }
  p, dd { margin: 4px 0 0; color: var(--suto-muted); font-size: 14px; line-height: 1.5; overflow-wrap: anywhere; }
  .error { color: var(--suto-focus); }
  button { min-height: 36px; padding: 7px 12px; border-radius: 7px; background: #383033; font-size: 14px; font-weight: 600; }
  button:enabled:hover { background: #493d41; }
  .primary { background: var(--suto-red); color: var(--suto-on-red); }
  .primary:enabled:hover { background: var(--suto-red-hover); }
  button:disabled { opacity: 0.55; cursor: default; }
  dl { display: grid; gap: 10px; margin: 16px 0 0; }
  dl div { display: grid; grid-template-columns: 92px minmax(0, 1fr); align-items: baseline; gap: 10px; }
  dt { font-size: 14px; font-weight: 600; }
  dd { margin-top: 0; }
  .service-status { color: #e3e3e3; font-weight: 600; }
  .ready { color: #a8d5ae; }
  .local-models { margin-top: 18px; }
  .models { display: grid; gap: 6px; padding: 0; margin: 10px 0 0; list-style: none; }
  .models li { overflow-wrap: anywhere; }
  form, .fields { display: grid; gap: 10px; margin-top: 10px; }
  .fields { grid-template-columns: repeat(auto-fit, minmax(min(100%, 220px), 1fr)); margin-top: 0; }
  label { display: grid; gap: 5px; min-width: 0; font-size: 14px; }
  input { width: 100%; min-height: 36px; border: 1px solid #54454a; border-radius: 7px; background: #121212; color: inherit; padding: 7px 9px; font: inherit; }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; }
  .key-actions { margin-top: 10px; }
  .runtime-config { margin: 0; }
</style>
