<script lang="ts">
  import { tick } from 'svelte';
  import { errorText, localApi, type ModelCatalog, type Run } from './api';
  import { chatToolOptions, readPreference, savePreference, type ChatTool } from './preferences';

  type Message = { id: number; text: string; model: string; role: 'user' | 'assistant' };
  const toolPreference = 'suto.chat.tools';
  const savedTools = readPreference(toolPreference)?.split(',') ?? [];

  let {
    model = $bindable(), catalog, modelError, searchError, sendOnEnter, openSettings,
  }: {
    model: string;
    catalog: ModelCatalog | null;
    modelError: string;
    searchError: string | null;
    sendOnEnter: boolean;
    openSettings: () => void;
  } = $props();
  let draft = $state('');
  let messages = $state<Message[]>([]);
  let pending = $state<{ id: string; model: string } | null>(null);
  let busy = $state(false);
  let error = $state('');
  let selected = $state<ChatTool[]>(chatToolOptions.map(({ name }) => name).filter((name) => savedTools.includes(name)));
  let modelOpen = $state(false);
  let modelPicker = $state<HTMLDivElement>();
  let modelToggle = $state<HTMLButtonElement>();
  let toolMenu: HTMLDetailsElement;
  let toolToggle: HTMLElement;
  let composer: HTMLTextAreaElement;
  let sessionId: string | undefined;
  let nextId = 0;
  let history: HTMLDivElement;

  let activeModel = $derived(catalog?.provider === 'ollama'
    ? (!catalog.error && catalog.models.includes(model) ? model : '')
    : catalog?.default_model ?? '');
  let availableTools = $derived(chatToolOptions.filter(({ name }) =>
    !searchError || (name !== 'search_web' && name !== 'research'),
  ).map(({ name }) => name));
  let messageTools = $derived(selected.filter((name) => availableTools.includes(name)));

  $effect(() => savePreference(toolPreference, selected.join(',')));

  async function toggleModels() {
    modelOpen = !modelOpen;
    if (!modelOpen) return;
    toolMenu.open = false;
    await tick();
    if (modelOpen) modelPicker?.querySelector<HTMLButtonElement>('[aria-pressed="true"]')?.focus();
  }

  function chooseModel(name: string) {
    model = name;
    modelOpen = false;
    modelToggle?.focus();
  }

  function moveModelFocus(event: KeyboardEvent & { currentTarget: HTMLButtonElement }) {
    const option = event.currentTarget;
    const next = event.key === 'ArrowUp' ? option.previousElementSibling
      : event.key === 'ArrowDown' ? option.nextElementSibling
      : null;
    if (next instanceof HTMLButtonElement) {
      event.preventDefault();
      next.focus();
    }
  }

  function newChat() {
    if (busy) return;
    sessionId = undefined;
    pending = null;
    draft = '';
    messages = [];
    error = '';
    composer.focus();
  }

  async function scrollToLatest() {
    await tick();
    history.scrollTop = history.scrollHeight;
  }

  async function readReply(run: NonNullable<typeof pending>) {
    try {
      while (true) {
        const status = await localApi<Run>('get_run', { runId: run.id });
        if (status.status !== 'queued' && status.status !== 'running') {
          pending = null;
          if (status.status === 'completed' || status.status === 'waiting_input') {
            messages.push({ id: nextId++, text: status.result?.final_text ?? '', model: run.model, role: 'assistant' });
            await scrollToLatest();
          } else {
            error = `Chat request ended with status: ${status.status}.`;
          }
          break;
        }
        await new Promise<void>((resolve) => setTimeout(resolve, 700));
      }
    } catch (cause) {
      error = errorText(cause);
    }
  }

  async function send() {
    const text = draft.trim();
    if (busy || pending || !text || !activeModel) return;

    busy = true;
    modelOpen = false;
    error = '';
    const sentModel = activeModel;
    try {
      const run = await localApi<Run>('create_run', {
        body: {
          message: text,
          session_id: sessionId,
          model: catalog?.provider === 'ollama' ? sentModel : undefined,
          tools: messageTools,
        },
      });
      toolMenu.open = false;
      sessionId = run.session_id;
      pending = { id: run.run_id, model: sentModel };
      messages.push({ id: nextId++, text, model: sentModel, role: 'user' });
      if (text === draft.trim()) draft = '';
      await scrollToLatest();
      await readReply(pending);
    } catch (cause) {
      error = errorText(cause);
    } finally {
      busy = false;
    }
  }

  async function checkReply() {
    if (!pending || busy) return;
    busy = true;
    error = '';
    try {
      await readReply(pending);
    } finally {
      busy = false;
    }
  }

  function handleComposerKey(event: KeyboardEvent) {
    if (sendOnEnter && event.key === 'Enter' && !event.shiftKey && !event.ctrlKey
        && !event.metaKey && !event.altKey && !event.isComposing) {
      event.preventDefault();
      void send();
    }
  }
</script>

<svelte:window
  onclick={(event) => {
    if (!(event.target instanceof Node)) return;
    if (toolMenu?.open && !toolMenu.contains(event.target)) toolMenu.open = false;
    if (modelOpen && !modelPicker?.contains(event.target)) modelOpen = false;
  }}
  onkeydown={(event) => {
    if (event.key !== 'Escape') return;
    if (modelOpen) {
      modelOpen = false;
      modelToggle?.focus();
    } else if (toolMenu?.open) {
      toolMenu.open = false;
      toolToggle.focus();
    }
  }}
/>

<section class="chat" aria-labelledby="chat-title">
  <header class="chat-heading">
    <h1 id="chat-title">Chat</h1>
    <button class="utility" type="button" onclick={newChat} disabled={busy || (!draft && !messages.length)}>
      New chat
    </button>
  </header>

  <div class="transcript" role="log" aria-label="Messages" bind:this={history}>
    {#if messages.length === 0}
      <p class="empty-chat">Start a conversation</p>
    {:else}
      {#each messages as message (message.id)}
        <article class={['message', message.role]}>
          <header>
            <strong>{message.role === 'user' ? 'You' : 'Suto'}</strong>
            {#if message.role === 'assistant'}<span>{message.model}</span>{/if}
          </header>
          <p>{message.text}</p>
        </article>
      {/each}
    {/if}
    {#if busy}<p class="waiting" role="status">Waiting for Suto…</p>{/if}
  </div>

  <form class="compose" onsubmit={(event) => { event.preventDefault(); void send(); }}>
    {#if error || (!activeModel && modelError)}
      <p class="composer-error" role="alert">{error || modelError}</p>
    {/if}
    <div class="editor">
      <textarea
        aria-label="Message" id="chat-message" rows="2" maxlength="8000"
        placeholder="Write a message…" bind:value={draft} bind:this={composer} onkeydown={handleComposerKey}
      ></textarea>
      <div class="toolbar">
        <div class="options">
          {#if activeModel && catalog?.provider === 'ollama'}
            <div
              class="model-picker" bind:this={modelPicker}
              onfocusout={(event) => {
                if (event.relatedTarget instanceof Node && !modelPicker?.contains(event.relatedTarget)) modelOpen = false;
              }}
            >
              <button
                class="model-toggle" id="chat-model" type="button" aria-label={`Model: ${activeModel}`}
                aria-expanded={modelOpen} aria-controls="chat-models" disabled={busy}
                bind:this={modelToggle} onclick={toggleModels}
              >
                <span>{activeModel}</span>
                <span class="chevron" aria-hidden="true"></span>
              </button>
              <div class="model-panel" id="chat-models" role="group" aria-label="Available models" hidden={!modelOpen}>
                {#each catalog.models as option (option)}
                  <button
                    type="button" aria-pressed={option === model}
                    onclick={() => chooseModel(option)} onkeydown={moveModelFocus}
                  >{option}</button>
                {/each}
              </div>
            </div>
          {:else if activeModel}
            <span class="provider-model">{activeModel}</span>
          {:else}
            <button class="utility setup" type="button" onclick={openSettings}>Set up model</button>
          {/if}

          <details class="tools" bind:this={toolMenu}>
            <summary bind:this={toolToggle}>
              Tools{messageTools.length ? ` · ${messageTools.length}` : ''}
            </summary>
            <div class="tool-panel">
              <div class="tool-header">
                <span>Allowed tools</span>
                <button class="utility" type="button" disabled={busy} onclick={() => {
                  selected = messageTools.length === availableTools.length
                    ? []
                    : [...new Set([...selected, ...availableTools])];
                }}>{messageTools.length === availableTools.length ? 'Clear' : 'Select all'}</button>
              </div>
              {#each chatToolOptions as tool (tool.name)}
                <label>
                  <input type="checkbox" value={tool.name} bind:group={selected} disabled={busy || !availableTools.includes(tool.name)} />
                  <span>{tool.label}</span>
                </label>
              {/each}
              {#if searchError}<p>Web search is offline. Use Run in Settings.</p>{/if}
            </div>
          </details>
        </div>

        {#if pending && !busy}
          <button class="send" type="button" onclick={checkReply}>Check reply</button>
        {:else}
          <button class="send" type="submit" disabled={!draft.trim() || !activeModel || busy}>Send</button>
        {/if}
      </div>
    </div>
  </form>
</section>

<style>
  .chat {
    --chat-stroke: #3a3234;
    --chat-muted: #bcb1b3;
    display: grid;
    grid-template-rows: auto minmax(0, 1fr) auto;
    height: calc(100dvh - 80px);
    min-height: 390px;
    max-width: 780px;
    margin-inline: auto;
  }
  .chat-heading {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 14px 0;
    border-bottom: 1px solid var(--chat-stroke);
  }
  h1 { font-size: 21px; font-weight: 650; line-height: 1.3; }
  .utility { background: transparent; padding: 6px 8px; border-radius: 5px; font-size: 13px; }
  .utility:enabled:hover, summary:hover { background: #ffffff10; }
  .utility:disabled { opacity: 0.45; cursor: default; }

  .transcript { min-width: 0; overflow: auto; padding: 20px 5px 10px 0; }
  .empty-chat { color: var(--chat-muted); margin: 32px 0 0; font-size: 15px; }
  .message { max-width: 68ch; padding: 14px 0; overflow-wrap: anywhere; }
  .message + .message { border-top: 1px solid var(--chat-stroke); }
  .message header { display: flex; align-items: baseline; gap: 10px; color: var(--chat-muted); font-size: 13px; }
  .message.assistant strong { color: var(--suto-focus); }
  .message header span { overflow-wrap: anywhere; }
  .message p { margin: 6px 0 0; white-space: pre-wrap; font-size: 15px; line-height: 1.62; }
  .waiting { font-size: 13px; color: var(--chat-muted); }

  .compose { padding: 10px 0 20px; min-width: 0; }
  .composer-error { margin: 0 0 8px; color: var(--suto-focus); font-size: 14px; }
  .editor { background: #1d191a; border: 1px solid #514549; border-radius: 10px; }
  .editor:focus-within { border-color: #906571; }
  textarea {
    display: block;
    width: 100%;
    min-height: 58px;
    max-height: 150px;
    resize: vertical;
    padding: 11px 12px 6px;
    border: 0;
    border-radius: 9px;
    background: transparent;
    color: inherit;
    font: inherit;
  }
  textarea:focus-visible { outline: none; }
  textarea::placeholder { color: var(--chat-muted); }
  .toolbar, .options { display: flex; align-items: center; gap: 6px; min-width: 0; }
  .toolbar { justify-content: space-between; padding: 6px 8px 8px; }
  .options { position: relative; flex-wrap: wrap; }
  .provider-model, .setup { color: var(--chat-muted); font-size: 13px; overflow-wrap: anywhere; }
  .model-picker { position: relative; }
  .model-toggle {
    display: flex;
    align-items: center;
    gap: 8px;
    min-height: 32px;
    max-width: min(44vw, 250px);
    padding: 4px 8px;
    border: 1px solid var(--chat-stroke);
    border-radius: 5px;
    background: transparent;
    font-size: 13px;
  }
  .model-toggle:enabled:hover, .model-toggle[aria-expanded="true"] { background: #ffffff10; }
  .model-toggle:disabled { opacity: 0.55; cursor: default; }
  .model-toggle span:first-child { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .chevron { flex: none; width: 6px; height: 6px; border-top: 1px solid; border-right: 1px solid; transform: translateY(2px) rotate(-45deg); }
  .model-panel { width: max-content; min-width: 100%; max-width: min(72vw, 320px); max-height: min(38dvh, 18rem); overflow: auto; }
  .model-panel button {
    display: block;
    width: 100%;
    min-height: 34px;
    padding: 5px 9px;
    border-radius: 5px;
    background: transparent;
    font-size: 13px;
    text-align: start;
    overflow-wrap: anywhere;
  }
  .model-panel button[aria-pressed="true"] { background: #f597a521; color: var(--suto-focus); }
  .model-panel button:hover { background: #ffffff10; }
  .model-panel button:focus-visible { outline-offset: -2px; }

  .tools { color: #e3dadd; }
  summary { border-radius: 5px; padding: 6px 8px; font-size: 13px; cursor: pointer; }
  summary:focus-visible { outline: 2px solid var(--suto-focus); outline-offset: 2px; }
  .model-panel, .tool-panel {
    position: absolute;
    bottom: calc(100% + 7px);
    left: 0;
    z-index: 1;
    padding: 6px;
    border: 1px solid #635257;
    border-radius: 8px;
    background: #282022;
    box-shadow: 0 4px 14px #0006;
  }
  .tool-panel { width: 220px; }
  .tool-header, .tool-panel label { display: flex; align-items: center; gap: 8px; min-height: 34px; padding-inline: 6px; font-size: 13px; }
  .tool-header { justify-content: space-between; color: var(--chat-muted); border-bottom: 1px solid #473a40; }
  .tool-panel label { cursor: pointer; border-radius: 5px; }
  .tool-panel label:hover { background: #ffffff0a; }
  .tool-panel label:has(:disabled) { opacity: 0.55; cursor: default; }
  .tool-panel input { accent-color: var(--suto-red-hover); }
  .tool-panel p { margin: 5px 6px; color: var(--suto-focus); font-size: 12px; line-height: 1.4; }
  .send { min-height: 34px; padding: 5px 12px; border-radius: 6px; background: var(--suto-red); color: var(--suto-on-red); font-size: 13px; font-weight: 650; }
  .send:enabled:hover { background: var(--suto-red-hover); }
  .send:disabled { background: #362a2e; color: var(--chat-muted); cursor: default; }

  @media (max-width: 680px) {
    .chat { height: calc(100dvh - 122px); }
    .compose { padding-bottom: 12px; }
  }
</style>
