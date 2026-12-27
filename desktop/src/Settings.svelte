<script lang="ts">
  import type { ServiceStatus } from './api';

  let { status, starting, error, start }: {
    status: ServiceStatus | null;
    starting: boolean;
    error: string;
    start: () => Promise<void>;
  } = $props();
</script>

<section class="settings" aria-labelledby="settings-title">
  <h1 id="settings-title">Settings</h1>
  <div class="service-action">
    <div>
      <h2>Chat services</h2>
      <p>Start the model server and web search.</p>
    </div>
    <button type="button" onclick={start} disabled={starting}>{starting ? 'Starting…' : 'Run'}</button>
  </div>
  {#if error}
    <p role="alert">{error}</p>
  {:else if status && !starting}
    <dl aria-live="polite">
      <div>
        <dt>{status.catalog.provider === 'ollama' ? 'Ollama' : 'Model'}</dt>
        <dd>{status.catalog.error
          ?? (status.catalog.provider !== 'ollama' ? status.catalog.default_model
            : (status.catalog.models.length ? 'Ready' : 'Running · no models installed'))}</dd>
      </div>
      <div>
        <dt>SearXNG</dt>
        <dd>{status.search_error ?? 'Ready'}</dd>
      </div>
    </dl>
  {/if}
</section>

<style>
  .settings { max-width: 660px; margin-inline: auto; }
  .settings h1 { font-size: 28px; font-weight: 650; margin-bottom: 24px; }
  .service-action { display: flex; justify-content: space-between; align-items: center; gap: 16px; }
  h2 { font-size: 17px; font-weight: 600; }
  p, dd { margin: 4px 0 0; color: var(--suto-muted); font-size: 14px; line-height: 1.5; }
  button { min-width: 84px; min-height: 42px; padding: 8px 16px; border-radius: 7px; background: var(--suto-red); color: var(--suto-on-red); font-weight: 650; }
  button:enabled:hover { background: var(--suto-red-hover); }
  button:disabled { opacity: 0.65; cursor: wait; }
  dl { border-top: 1px solid #3c3034; margin: 18px 0 0; padding-top: 8px; }
  dl div { display: grid; grid-template-columns: minmax(72px, 1fr) 4fr; align-items: baseline; gap: 14px; padding-block: 5px; }
  dt { font-size: 14px; font-weight: 600; }
</style>
