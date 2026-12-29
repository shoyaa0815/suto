<script lang="ts">
  import { tick, type Snippet } from 'svelte';
  import ChatMascot from './ChatMascot.svelte';
  import { errorText, localApi, type CodeJob, type ModelCatalog, type Run, type ToolActivity } from './api';
  import { chatToolOptions, readPreference, savePreference } from './preferences';

  type Message = { id: number; text: string; model: string; role: 'user' | 'assistant'; activity?: ToolActivity[] };
  const codeToolOptions = [
    { name: 'list_workspace_files', label: 'List files' },
    { name: 'search_workspace', label: 'Search code' },
    { name: 'read_workspace_file', label: 'Read file' },
  ];
  const toolLabels = new Map([...codeToolOptions, ...chatToolOptions].map(({ name, label }) => [name, label]));
  const activityLabels: Record<ToolActivity['status'], string> = {
    running: 'Running…',
    completed: 'Done',
    failed: 'Failed',
    stopped: 'Stopped',
  };
  const toolPreference = 'suto.chat.tools';
  const savedTools = readPreference(toolPreference)?.split(',') ?? [];

  let {
    model = $bindable(), catalog, modelError, searchError, sendOnEnter, openSettings, workspace, code,
  }: {
    model: string;
    catalog: ModelCatalog | null;
    modelError: string;
    searchError: string | null;
    sendOnEnter: boolean;
    openSettings: () => void;
    workspace?: Snippet;
    code?: { directory: string | null; checking: boolean; loadingModels: boolean; refreshModels: () => void };
  } = $props();
  let title = $derived(workspace ? 'SuCode' : 'SuChat');
  let id = $derived(workspace ? 'sucode' : 'chat');
  let enterToSend = $derived(sendOnEnter);
  let draft = $state('');
  let messages = $state<Message[]>([]);
  let pending = $state<{ id: string; messageId: number; model: string; draft?: string } | null>(null);
  let busy = $state(false);
  let error = $state('');
  let selected = $state<string[]>(['search_workspace', 'read_workspace_file']);
  let phase = $state('');
  let modelOpen = $state(false);
  let modelPicker = $state<HTMLDivElement>();
  let modelToggle = $state<HTMLButtonElement>();
  let toolMenu = $state<HTMLDetailsElement>();
  let toolToggle = $state<HTMLElement>();
  let composer: HTMLTextAreaElement;
  let sessionId: string | undefined;
  let nextId = 0;
  let history: HTMLDivElement;

  let activeModel = $derived(catalog?.provider === 'ollama'
    ? (!catalog.error && catalog.models.includes(model) ? model : '')
    : catalog?.default_model ?? '');
  let toolOptions = $derived(code ? codeToolOptions : chatToolOptions);
  let chatSelection = $state<string[]>(chatToolOptions.map(({ name }) => name).filter((name) => savedTools.includes(name)));
  let availableTools = $derived(toolOptions.filter(({ name }) =>
    !searchError || (name !== 'search_web' && name !== 'research'),
  ).map(({ name }) => name));
  let messageTools = $derived((code ? selected : chatSelection).filter((name) => availableTools.includes(name)));
  let codeBlocker = $derived.by(() => {
    if (!code) return '';
    if (code.checking) return 'Checking project folder…';
    if (!code.directory) return 'Choose a project folder.';
    if (code.loadingModels) return 'Checking installed Ollama models…';
    if (!activeModel) return modelError || 'Select an installed Ollama model with tool calling.';
    if (!messageTools.length) return 'Enable at least one Tool.';
    if (!draft.trim()) return 'Enter a question about your project.';
    return '';
  });

  $effect(() => {
    if (!code) savePreference(toolPreference, chatSelection.join(','));
  });

  async function toggleModels() {
    modelOpen = !modelOpen;
    if (!modelOpen) return;
    if (toolMenu) toolMenu.open = false;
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
        const status = code
          ? await localApi<CodeJob>('get_code_job', { runId: run.id })
          : await localApi<Run>('get_run', { runId: run.id });
        const activity = status.tool_activity;
        const message = messages.find(({ id }) => id === run.messageId);
        if (message && activity && (
          message.activity?.length !== activity.length ||
          activity.some((call, index) => call.id !== message.activity?.[index]?.id ||
            call.status !== message.activity?.[index]?.status)
        )) {
          message.activity = activity;
          if (activity.length) await scrollToLatest();
        }
        if (status.status !== 'queued' && status.status !== 'running') {
          pending = null;
          if (status.status === 'completed' || status.status === 'waiting_input') {
            const answer = 'session_id' in status ? status.result?.final_text : status.result;
            messages.push({ id: nextId++, text: answer ?? '', model: run.model, role: 'assistant' });
            await scrollToLatest();
          } else {
            if (code && !draft && run.draft !== undefined) draft = run.draft;
            error = ('error' in status && status.error) || `${title} request ended with status: ${status.status}.`;
          }
          break;
        }
        if (code) phase = status.status === 'queued' ? 'Queued for the worker…' : 'Inspecting the project…';
        await new Promise<void>((resolve) => setTimeout(resolve, 700));
      }
    } catch (cause) {
      error = errorText(cause);
    }
  }

  async function send() {
    const sentDraft = draft;
    const text = sentDraft.trim();
    if (busy || pending || !text || !activeModel || codeBlocker) return;

    busy = true;
    modelOpen = false;
    error = '';
    const sentModel = activeModel;
    const messageId = nextId++;
    phase = code ? 'Submitting question…' : '';
    try {
      if (code) {
        if (toolMenu) toolMenu.open = false;
        const job = await localApi<CodeJob>('create_code_job', {
          body: { message: text, workspace: code.directory, model: sentModel, tools: [...messageTools] },
        });
        pending = { id: job.id, messageId, model: sentModel, draft: sentDraft };
        if (draft === sentDraft) draft = '';
      } else {
        const run = await localApi<Run>('create_run', {
          body: {
            message: text,
            session_id: sessionId,
            model: catalog?.provider === 'ollama' ? sentModel : undefined,
            tools: messageTools,
          },
        });
        if (toolMenu) toolMenu.open = false;
        sessionId = run.session_id;
        pending = { id: run.run_id, messageId, model: sentModel };
        if (text === draft.trim()) draft = '';
      }
      messages.push({ id: messageId, text, model: sentModel, role: 'user' });
      await scrollToLatest();
      await readReply(pending);
    } catch (cause) {
      error = errorText(cause);
      code?.refreshModels();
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
    if (enterToSend && event.key === 'Enter' && !event.shiftKey && !event.ctrlKey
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
      toolToggle?.focus();
    }
  }}
/>

<section class="chat" aria-labelledby={`${id}-title`}>
  <header class="chat-heading">
    <h1 id={`${id}-title`}>{title}</h1>
    <div class="chat-heading-actions">
      <button class="utility" type="button" onclick={newChat} disabled={busy || (!!code && !!pending) || (!draft && !messages.length)}>
        {workspace ? 'Clear' : 'New chat'}
      </button>
      <ChatMascot />
    </div>
  </header>

  <div class="transcript" role="log" aria-label="Messages" bind:this={history}>
    {#if messages.length === 0}
      <p class="empty-chat">{workspace ? 'Choose a folder and draft a question about your code.' : 'Start a conversation'}</p>
    {:else}
      {#each messages as message (message.id)}
        <article class={['message', message.role]}>
          <header>
            <strong>{message.role === 'user' ? 'You' : 'Suto'}</strong>
            {#if message.role === 'assistant'}<span>{message.model}</span>{/if}
          </header>
          <p>{message.text}</p>
          {#if message.activity?.length}
            <ul class="tool-activity" aria-label="Tool activity" aria-live="polite">
              {#each message.activity as call (call.id)}
                <li><span>{toolLabels.get(call.name) ?? call.name}</span><span>{activityLabels[call.status]}</span></li>
              {/each}
            </ul>
          {/if}
        </article>
      {/each}
    {/if}
    {#if busy}<p class="waiting" role="status">{phase || 'Waiting for Suto…'}</p>{/if}
  </div>

  <form class="compose" onsubmit={(event) => { event.preventDefault(); void send(); }}>
    {#if error || (!code && !activeModel && modelError)}
      <p class="composer-error" role="alert">{error || modelError}</p>
    {/if}
    <div class="editor">
      {@render workspace?.()}
      <textarea
        aria-label={workspace ? 'Question about your project' : 'Message'} id={`${id}-message`} rows="3" maxlength="8000"
        aria-describedby={code ? 'sucode-status' : enterToSend ? 'chat-shortcuts' : undefined}
        placeholder={workspace ? 'Ask SuCode about your project…' : 'Message SuChat…'}
        bind:value={draft} readonly={!!code && (busy || !!pending)} bind:this={composer} onkeydown={handleComposerKey}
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
                class="composer-control model-toggle" id={`${id}-model`} type="button" aria-label={`Model: ${activeModel}`}
                aria-expanded={modelOpen} aria-controls={`${id}-models`} disabled={busy}
                bind:this={modelToggle} onclick={toggleModels}
              >
                <span class="model-label" aria-hidden="true">Model</span>
                <span class="model-name">{activeModel}</span>
                <span class="chevron" aria-hidden="true"></span>
              </button>
              <div class="model-panel" id={`${id}-models`} role="group" aria-label="Available models" hidden={!modelOpen}>
                {#each catalog.models as option (option)}
                  <button
                    type="button" aria-pressed={option === model}
                    onclick={() => chooseModel(option)} onkeydown={moveModelFocus}
                  >{option}</button>
                {/each}
              </div>
            </div>
          {:else if activeModel}
            <span class="composer-control provider-model">
              <span class="model-label">Model</span>
              <span class="model-name">{activeModel}</span>
            </span>
          {:else if code}
            <button class="composer-control setup" type="button" onclick={code.refreshModels} disabled={code.loadingModels}>Refresh models</button>
            <button class="composer-control setup" type="button" onclick={openSettings}>Set up model</button>
          {:else}
            <button class="composer-control setup" type="button" onclick={openSettings}>Set up model</button>
          {/if}

          <details class="tools" bind:this={toolMenu}>
            <summary class={['composer-control', { 'tools-selected': messageTools.length > 0 }]} bind:this={toolToggle}>
              Tools
              {#if messageTools.length}<span class="tool-count">{messageTools.length}</span>{/if}
            </summary>
            <div class="tool-panel">
              {#if !code}
                <div class="tool-header">
                  <span>Message tools</span>
                  <button type="button" class="utility" disabled={busy || availableTools.length === 0} onclick={() => {
                    chatSelection = messageTools.length === availableTools.length
                      ? []
                      : [...new Set([...chatSelection, ...availableTools])];
                  }}>{messageTools.length === availableTools.length ? 'Clear' : 'Select all'}</button>
                </div>
              {/if}
              {#each toolOptions as tool (tool.name)}
                <label>
                  {#if code}
                    <input type="checkbox" value={tool.name} bind:group={selected} disabled={busy} />
                  {:else}
                    <input type="checkbox" value={tool.name} bind:group={chatSelection} disabled={busy || !availableTools.includes(tool.name)} />
                  {/if}
                  <span>{tool.label}</span>
                </label>
              {/each}
              {#if searchError}<p>Web search is offline. Start services in Settings.</p>{/if}
            </div>
          </details>
        </div>

        {#if pending && !busy}
          <button class="send" type="button" onclick={checkReply}>Check reply</button>
        {:else}
          <button class="send" type="submit" disabled={!!codeBlocker || !draft.trim() || !activeModel || busy}>
            Send <span aria-hidden="true">↑</span>
          </button>
        {/if}
      </div>
    </div>
    {#if code}
      <p class="shortcuts" id="sucode-status" aria-live="polite">
        {#if !busy && !pending}
          {#if codeBlocker}
            {codeBlocker}
          {:else if enterToSend}
            <kbd>Enter</kbd> to send <span aria-hidden="true">·</span> <kbd>Shift + Enter</kbd> for a new line
          {/if}
        {/if}
      </p>
    {:else if enterToSend}
      <p class="shortcuts" id="chat-shortcuts"><kbd>Enter</kbd> to send <span aria-hidden="true">·</span> <kbd>Shift + Enter</kbd> for a new line</p>
    {/if}
  </form>
</section>

<style>
  .chat {
    --chat-stroke: #3a3234;
    --chat-muted: #bcb1b3;
    display: grid;
    grid-template-rows: auto minmax(0, 1fr) auto;
    height: calc(100dvh - var(--desktop-chrome-height, 80px));
    min-height: 390px;
    max-width: 780px;
    margin-inline: auto;
  }
  .chat-heading {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 6px 0;
    border-bottom: 1px solid var(--chat-stroke);
  }
  .chat-heading-actions { display: flex; align-items: center; gap: 6px; }
  h1 { font-size: 21px; font-weight: 650; line-height: 1.3; }
  .utility { background: transparent; padding: 6px 8px; border-radius: 5px; font-size: 13px; }
  .utility:enabled:hover { background: #ffffff10; }
  .utility:disabled { opacity: 0.45; cursor: default; }

  .transcript { min-width: 0; overflow: auto; padding: 20px 5px 10px 0; }
  .empty-chat { color: var(--chat-muted); margin: 32px 0 0; font-size: 15px; }
  .message { max-width: 68ch; padding: 14px 0; overflow-wrap: anywhere; }
  .message + .message { border-top: 1px solid var(--chat-stroke); }
  .message header { display: flex; align-items: baseline; gap: 10px; color: var(--chat-muted); font-size: 13px; }
  .message.assistant strong { color: var(--suto-focus); }
  .message header span { overflow-wrap: anywhere; }
  .message p { margin: 6px 0 0; white-space: pre-wrap; font-size: 15px; line-height: 1.62; }
  .tool-activity { display: grid; gap: 4px; margin: 9px 0 0; padding: 0; list-style: none; }
  .tool-activity li {
    display: flex;
    gap: 10px;
    width: fit-content;
    border-inline-start: 2px solid var(--chat-stroke);
    padding-inline-start: 8px;
    color: var(--chat-muted);
    font-size: 13px;
  }
  .tool-activity li span:first-child { color: inherit; font-weight: 600; }
  .waiting { font-size: 13px; color: var(--chat-muted); }

  .compose { padding: 10px 0 16px; min-width: 0; }
  .composer-error { margin: 0 0 8px; color: var(--suto-focus); font-size: 14px; }
  .editor {
    --composer-button: #3d3d3d;
    --composer-button-hover: #4a4a4a;
    background: #292929;
    border-radius: 17px;
  }
  .editor:focus-within { background: #343434; }
  textarea {
    display: block;
    width: 100%;
    min-height: 76px;
    max-height: min(34dvh, 200px);
    resize: vertical;
    padding: 16px 16px 12px;
    border: 0;
    border-radius: 16px 16px 0 0;
    background: transparent;
    color: inherit;
    font: inherit;
    font-size: 15px;
    line-height: 1.55;
  }
  @supports (field-sizing: content) {
    textarea { field-sizing: content; resize: none; }
  }
  textarea:focus-visible { outline: none; }
  textarea::placeholder { color: var(--chat-muted); }
  .toolbar, .options { display: flex; align-items: center; gap: 8px; min-width: 0; }
  .toolbar { justify-content: space-between; margin-inline: 12px; padding-block: 10px; }
  .options { position: relative; flex-wrap: wrap; }
  .model-picker { position: relative; min-width: 0; max-width: 100%; }
  .composer-control {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    min-height: 36px;
    padding: 4px 10px;
    border-radius: 8px;
    background: var(--composer-button);
    font-size: 13px;
  }
  .composer-control:enabled:hover, summary:hover, .model-toggle[aria-expanded="true"], .tools[open] summary { background: var(--composer-button-hover); }
  button.composer-control:disabled { opacity: 0.55; cursor: default; }
  .model-toggle, .provider-model { max-width: min(44vw, 240px, 100%); }
  .model-label, .setup { color: var(--chat-muted); }
  .model-name { font-weight: 650; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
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
  .model-panel button[aria-pressed="true"] { background: var(--composer-button-hover); color: #fff; }
  .model-panel button:hover { background: #ffffff10; }
  .model-panel button:focus-visible { outline-offset: -2px; }

  .tools { color: #e3dadd; }
  summary { list-style: none; cursor: pointer; }
  summary::-webkit-details-marker { display: none; }
  summary:focus-visible { outline: 2px solid var(--suto-button-focus); outline-offset: 2px; }
  summary.tools-selected { background: var(--composer-button-hover); color: #fff; }
  .tool-count { min-width: 19px; padding: 1px 4px; border-radius: 5px; background: #5e5e5e; color: #fff; text-align: center; font-size: 12px; }
  .model-panel, .tool-panel {
    position: absolute;
    bottom: calc(100% + 7px);
    left: 0;
    z-index: 1;
    padding: 6px;
    border: 1px solid #505050;
    border-radius: 8px;
    background: #303030;
    box-shadow: 0 4px 14px #0006;
  }
  .tool-panel { width: 220px; }
  .tool-header, .tool-panel label { display: flex; align-items: center; gap: 8px; min-height: 34px; padding-inline: 6px; font-size: 13px; }
  .tool-header { justify-content: space-between; color: var(--chat-muted); border-bottom: 1px solid #505050; }
  .tool-panel label { cursor: pointer; border-radius: 5px; }
  .tool-panel label:hover { background: #ffffff0a; }
  .tool-panel label:has(:disabled) { opacity: 0.55; cursor: default; }
  .tool-panel input { accent-color: var(--suto-red-hover); }
  .tool-panel p { margin: 5px 6px; color: var(--suto-focus); font-size: 12px; line-height: 1.4; }
  .send { display: inline-flex; align-items: center; justify-content: center; gap: 8px; flex: none; min-height: 38px; padding: 6px 13px; border-radius: 9px; background: var(--suto-red); color: var(--suto-on-red); font-size: 13px; font-weight: 650; }
  .send span { font-size: 17px; line-height: 1; }
  .send:enabled:hover { background: var(--suto-red-hover); }
  .send:disabled { background: var(--composer-button); color: var(--chat-muted); cursor: default; }
  .shortcuts { margin: 9px 0 0; color: var(--chat-muted); font-size: 12px; text-align: end; }
  .shortcuts kbd { font: inherit; color: #e8dbe0; }

  @media (max-width: 680px) {
    .compose { padding-bottom: 12px; }
  }
  @media (max-width: 480px) {
    .model-label { display: none; }
    .toolbar { margin-inline: 10px; }
  }
</style>
