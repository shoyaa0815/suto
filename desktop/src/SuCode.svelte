<script lang="ts">
  import { untrack } from 'svelte';
  import Chat from './Chat.svelte';
  import { chooseWorkspaceDirectory, errorText, localApi, type ModelCatalog } from './api';

  let { model = $bindable(), active, openSettings }: {
    model: string;
    active: boolean;
    openSettings: () => void;
  } = $props();

  let directory = $state<string | null>(null);
  let choosing = $state(false);
  let directoryError = $state('');
  let catalog = $state<ModelCatalog | null>(null);
  let modelError = $state('');
  let loadingModels = $state(false);

  $effect(() => {
    if (active) untrack(() => void refreshModels());
  });

  async function refreshModels() {
    if (loadingModels) return;
    loadingModels = true;
    modelError = '';
    try {
      catalog = await localApi<ModelCatalog>('sucode_models');
      modelError = catalog.error ?? '';
      if (!catalog.models.includes(model)) {
        model = catalog.models.includes(catalog.default_model) ? catalog.default_model : catalog.models[0] ?? '';
      }
    } catch (error) {
      catalog = null;
      modelError = errorText(error);
    } finally {
      loadingModels = false;
    }
  }

  async function chooseDirectory() {
    if (choosing) return;
    choosing = true;
    directoryError = '';
    try {
      const selected = await chooseWorkspaceDirectory(directory);
      if (selected !== null) directory = selected;
    } catch (error) {
      directoryError = errorText(error);
    } finally {
      choosing = false;
    }
  }

  async function clearDirectory() {
    choosing = true;
    directoryError = '';
    try {
      await localApi('clear_code_workspace');
      directory = null;
    } catch (error) {
      directoryError = errorText(error);
    } finally {
      choosing = false;
    }
  }
</script>

<Chat bind:model {catalog} {modelError} {openSettings} searchError={null} sendOnEnter
  code={{ directory, checking: choosing, loadingModels, refreshModels }}>
  {#snippet workspace()}
    <div class="workspace-context">
      <div class="workspace-row">
        <button class="folder-button" type="button" disabled={choosing} onclick={chooseDirectory}
          aria-label={directory ? 'Change project folder' : 'Choose project folder'}>
          <span class="folder-icon" aria-hidden="true"></span>
          {choosing ? 'Opening…' : directory ? 'Change folder' : 'Choose folder'}
        </button>
        {#if directory}
          <code class="workspace-path" title={directory} dir="auto">{directory}</code>
          <button class="clear-folder" type="button" aria-label="Remove project folder" disabled={choosing}
            onclick={clearDirectory}>×</button>
        {/if}
      </div>
      {#if directoryError}<p class="workspace-error" role="alert">{directoryError}</p>{/if}
    </div>
  {/snippet}
</Chat>

<style>
  .workspace-context { padding: 10px 12px 0; }
  .workspace-row { display: flex; align-items: center; min-width: 0; gap: 9px; }
  .folder-button, .clear-folder { min-height: 32px; border-radius: 7px; font-size: 13px; }
  .folder-button { display: inline-flex; flex: none; align-items: center; gap: 8px; padding-inline: 9px; background: var(--composer-button); }
  .folder-button:enabled:hover, .clear-folder:enabled:hover { background: var(--composer-button-hover); }
  .folder-button:disabled, .clear-folder:disabled { opacity: 0.55; cursor: default; }
  .folder-icon { position: relative; width: 14px; height: 10px; margin-top: 2px; border: 1px solid currentColor; border-radius: 2px; }
  .folder-icon::before { position: absolute; left: -1px; top: -4px; width: 6px; height: 3px; border: 1px solid currentColor; border-bottom: 0; border-radius: 2px 2px 0 0; content: ''; }
  .workspace-path { min-width: 0; overflow: hidden; color: var(--suto-muted); font-size: 12px; text-overflow: ellipsis; white-space: nowrap; }
  .clear-folder { flex: none; width: 32px; margin-inline-start: auto; background: transparent; color: var(--suto-muted); font-size: 18px; }
  .workspace-error { margin: 8px 0 0; color: var(--suto-focus); font-size: 13px; overflow-wrap: anywhere; }
</style>
