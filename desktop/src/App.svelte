<script lang="ts">
  import Chat from './Chat.svelte';
  import Mascot from './Mascot.svelte';
  import Settings from './Settings.svelte';
  import SuCode from './SuCode.svelte';
  import { errorText, localApi, type ModelCatalog, type ServiceStatus } from './api';
  import { readPreference, savePreference } from './preferences';

  const pages = ['Home', 'SuChat', 'SuCode', 'MCP', 'Settings'] as const;
  const modelKey = 'suto.chat.model';
  const codeModelKey = 'suto.sucode.model';
  const sidebarKey = 'suto.desktop.sidebar-open';
  const sendOnEnter = readPreference('suto.preview.enter-to-send') !== 'false';

  let page = $state<(typeof pages)[number]>('Home');
  let model = $state(readPreference(modelKey) ?? '');
  let codeModel = $state(readPreference(codeModelKey) ?? '');
  let sidebarOpen = $state(readPreference(sidebarKey) !== 'false');
  let catalog = $state<ModelCatalog | null>(null);
  let status = $state<ServiceStatus | null>(null);
  let localCatalog = $state<ModelCatalog | null>(null);
  let localError = $state('');
  let refreshing = $state(false);
  let settingsError = $state('');
  let modelError = $state('');
  let loadingModels = $state(false);
  let catalogAttempt = 0;
  let starting = $state(false);
  let chatRevision = $state(0);
  let startAttempt = 0;

  $effect(() => savePreference(modelKey, model));
  $effect(() => savePreference(codeModelKey, codeModel));
  $effect(() => savePreference(sidebarKey, String(sidebarOpen)));

  function applyCatalog(data: ModelCatalog) {
    catalog = data;
    modelError = data.error ?? '';
    if (data.provider === 'ollama' && !data.error) {
      const defaultModel = data.models.includes(data.default_model) ? data.default_model : data.models[0] ?? '';
      if (!data.models.includes(model)) model = defaultModel;
    }
  }

  async function loadModels(force = false) {
    if (loadingModels && !force) return;
    loadingModels = true;
    const attempt = ++catalogAttempt;
    try {
      const data = await localApi<ModelCatalog>('models');
      if (attempt === catalogAttempt) applyCatalog(data);
    } catch (error) {
      if (attempt === catalogAttempt) modelError = errorText(error);
    } finally {
      if (attempt === catalogAttempt) loadingModels = false;
    }
  }

  async function refreshLocalModels() {
    if (refreshing || starting) return;
    refreshing = true;
    localError = '';
    const attempt = startAttempt;
    try {
      const data = await localApi<ModelCatalog>('local_models');
      if (attempt === startAttempt) localCatalog = data;
    } catch (error) {
      if (attempt === startAttempt) localError = errorText(error);
    } finally {
      refreshing = false;
    }
  }

  async function startServices() {
    if (starting) return;
    startAttempt += 1;
    starting = true;
    settingsError = '';
    localError = '';
    try {
      status = await localApi<ServiceStatus>('start_services');
      localCatalog = status.local_catalog;
      await loadModels(true);
    } catch (error) {
      settingsError = errorText(error);
    } finally {
      starting = false;
    }
  }

  async function setApiKey(body: { api_key: string; model: string } | Record<string, never>) {
    const data = await localApi<ModelCatalog>('set_api_key', { body });
    catalogAttempt += 1;
    loadingModels = false;
    chatRevision += 1;
    applyCatalog(data);
  }

  function navigate(target: typeof page) {
    page = target;
    if (target === 'SuChat' || target === 'Settings') void loadModels();
    if (target === 'Settings') void refreshLocalModels();
  }
</script>

<header class="topbar">
  <button class="sidebar-toggle" type="button" aria-controls="desktop-sidebar" aria-expanded={sidebarOpen}
    aria-label={sidebarOpen ? 'Hide sidebar' : 'Show sidebar'} onclick={() => (sidebarOpen = !sidebarOpen)}>
    <span aria-hidden="true"></span>
  </button>
  <button class="brand" onclick={() => navigate('Home')} aria-label="Suto Home">Suto</button>
</header>

<aside class="sidebar" id="desktop-sidebar" hidden={!sidebarOpen}>
  <nav aria-label="Main navigation">
    {#each pages as item (item)}
      <button class="nav-item" aria-current={page === item ? 'page' : undefined} onclick={() => navigate(item)}>
        {item}
      </button>
    {/each}
  </nav>
</aside>

<main class={{ 'chat-page': page === 'SuChat' || page === 'SuCode', 'sidebar-collapsed': !sidebarOpen }}>
  <div hidden={page !== 'SuChat'}>
    {#key chatRevision}
      <Chat
        bind:model {catalog} {modelError} {sendOnEnter}
        searchError={status?.search_error ?? null} openSettings={() => navigate('Settings')}
      />
    {/key}
  </div>
  <div hidden={page !== 'SuCode'}>
    <SuCode bind:model={codeModel} active={page === 'SuCode'} openSettings={() => navigate('Settings')} />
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
    <Settings {catalog} {localCatalog} {localError} {loadingModels} {refreshing} {status} {starting} {setApiKey}
      error={settingsError} refresh={refreshLocalModels} start={startServices} />
  {/if}
</main>
