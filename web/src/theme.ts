// Light, dark or the system's theme (ADR-0022 п. 5, §14.5): CSS variables
// on the root element; "system" follows prefers-color-scheme in CSS.
export type Theme = "system" | "light" | "dark";

export function initialTheme(stored: string | null): Theme {
  return stored === "light" || stored === "dark" ? stored : "system";
}

export function applyTheme(theme: Theme): void {
  document.documentElement.dataset.theme = theme;
}
