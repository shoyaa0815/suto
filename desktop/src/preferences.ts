export function readPreference(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function savePreference(key: string, value: string): void {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Suto remains usable with in-memory preferences if storage is unavailable.
  }
}

export const chatToolOptions = [
  { name: 'search_web', label: 'Web Search' },
  { name: 'fetch_url', label: 'Open URL' },
  { name: 'research', label: 'Research' },
  { name: 'get_current_datetime', label: 'Date and time' },
] as const;

export type ChatTool = (typeof chatToolOptions)[number]['name'];
