export type ModelCatalog = {
  provider: string;
  default_model: string;
  models: string[];
  error: string | null;
  api_key_active?: boolean;
  api_host?: string;
  api_model?: string;
  api_allowed?: boolean;
};

export type ServiceStatus = { local_catalog: ModelCatalog; search_error: string | null };

export type ToolActivity = {
  id: string;
  name: string;
  status: 'running' | 'completed' | 'failed' | 'stopped';
};

export type Run = {
  run_id: string;
  session_id: string;
  status: string;
  result: { final_text: string } | null;
  tool_activity?: ToolActivity[];
};

export type CodeJob = {
  id: string;
  status: string;
  result?: string | null;
  error?: string | null;
  tool_activity?: ToolActivity[];
};

type Operation = 'models' | 'local_models' | 'start_services' | 'set_api_key' | 'create_run' | 'get_run'
  | 'sucode_models' | 'clear_code_workspace' | 'create_code_job' | 'get_code_job';
type Invoke = <T>(command: string, args: Record<string, unknown>) => Promise<T>;

function desktopInvoke<T>(command: string, args: Record<string, unknown>): Promise<T> {
  const tauri = (window as Window & { __TAURI__?: { core: { invoke: Invoke } } }).__TAURI__;
  if (!tauri) return Promise.reject('Open Suto Desktop to use this feature.');
  return tauri.core.invoke<T>(command, args);
}

export function localApi<T>(
  operation: Operation,
  args: { body?: Record<string, unknown>; runId?: string } = {},
): Promise<T> {
  return desktopInvoke<T>('local_api', { operation, ...args });
}

export function chooseWorkspaceDirectory(initialDirectory: string | null): Promise<string | null> {
  return desktopInvoke<string | null>('choose_workspace_directory', { initialDirectory });
}

export function errorText(error: unknown): string {
  return typeof error === 'string' ? error : 'The local API request failed.';
}
