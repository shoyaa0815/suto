<script lang="ts">
  import Chat from './Chat.svelte';
  import Mascot from './Mascot.svelte';
  import Settings from './Settings.svelte';
  import { errorText, localApi, type ModelCatalog, type ServiceStatus } from './api';
  import { readPreference, savePreference } from './preferences';

  const pages = ['Home', 'Chat', 'MCP', 'Settings'] as const;
  const modelKey = 'suto.chat.model';
  const sendOnEnter = readPreference('suto.preview.enter-to-send') !== 'false';

  let page = $state<(typeof pages)[number]>('Home');
  let model = $state(readPreference(modelKey) ?? '');
  let catalog = $state<ModelCatalog | null>(null);
  let status = $state<ServiceStatus | null>(null);
  let settingsError = $state('');
  let modelError = $state('');
  let loadingModels = $state(false);
  let starting = $state(false);
  let startAttempt = 0;

  $effect(() => savePreference(modelKey, model));

  function applyCatalog(data: ModelCatalog) {
    catalog = data;
    modelError = data.error ?? '';
    if (data.provider === 'ollama' && !data.error && !data.models.includes(model)) {
      model = data.models.includes(data.default_model) ? data.default_model : data.models[0] ?? '';
    }
  }

  async function loadModels() {
    if (loadingModels || starting) return;
    loadingModels = true;
    const attempt = startAttempt;
    try {
      const data = await localApi<ModelCatalog>('models');
      if (attempt === startAttempt) applyCatalog(data);
    } catch (error) {
      if (attempt === startAttempt) modelError = errorText(error);
    } finally {
      loadingModels = false;
    }
  }

  async function startServices() {
    if (starting) return;
    startAttempt += 1;
    starting = true;
    settingsError = '';
    try {
      status = await localApi<ServiceStatus>('start_services');
      applyCatalog(status.catalog);
    } catch (error) {
      settingsError = errorText(error);
    } finally {
      starting = false;
    }
  }

  function navigate(target: typeof page) {
    page = target;
    if (target === 'Chat' && !catalog) void loadModels();
  }
</script>

<header class="topbar">
  <button class="brand" onclick={() => navigate('Home')} aria-label="Suto Home">Suto</button>
</header>

<aside class="sidebar">
  <nav aria-label="Main navigation">
    {#each pages as item (item)}
      <button class="nav-item" aria-current={page === item ? 'page' : undefined} onclick={() => navigate(item)}>
        {item}
      </button>
    {/each}
  </nav>
</aside>

<main class={{ 'chat-page': page === 'Chat' }}>
  <div hidden={page !== 'Chat'}>
    <Chat
      bind:model {catalog} {modelError} {sendOnEnter}
      searchError={status?.search_error ?? null} openSettings={() => navigate('Settings')}
    />
  </div>

  {#if page === 'Home'}
    <Mascot />
  {:else if page === 'MCP'}
    <div class="page-heading"><h1>MCP</h1></div>
    <section class="preview" aria-label="MCP preview">
      <h2>Servers</h2>
      <p>Server connections are unavailable in this preview.</p>
    </section>
  {:else if page === 'Settings'}
    <Settings {status} {starting} error={settingsError} start={startServices} />
  {/if}
</main>
