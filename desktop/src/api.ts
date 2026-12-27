export type ModelCatalog = {
  provider: string;
  default_model: string;
  models: string[];
  error: string | null;
};

export type ServiceStatus = { catalog: ModelCatalog; search_error: string | null };

export type Run = {
  run_id: string;
  session_id: string;
  status: string;
  result: { final_text: string } | null;
};

type Operation = 'models' | 'start_services' | 'create_run' | 'get_run';
type Invoke = <T>(command: string, args: Record<string, unknown>) => Promise<T>;

export function localApi<T>(
  operation: Operation,
  args: { body?: Record<string, unknown>; runId?: string } = {},
): Promise<T> {
  const tauri = (window as Window & { __TAURI__?: { core: { invoke: Invoke } } }).__TAURI__;
  if (!tauri) return Promise.reject('Open Suto Desktop to connect to the local API.');
  return tauri.core.invoke<T>('local_api', { operation, ...args });
}

export function errorText(error: unknown): string {
  return typeof error === 'string' ? error : 'The local API request failed.';
}
