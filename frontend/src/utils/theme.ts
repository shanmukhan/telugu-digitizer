export type ThemePreference = "system" | "light" | "dark";
export type TeluguFontPreference = "serif" | "sans";

const COLOR_SCHEME_KEY = "color-scheme";
const TELUGU_FONT_KEY = "telugu-font";

export function readStoredTheme(): ThemePreference {
  try {
    const val = window.localStorage.getItem(COLOR_SCHEME_KEY);
    if (val === "light" || val === "dark") return val;
  } catch {
    // ignore
  }
  return "system";
}

export function applyThemePreference(pref: ThemePreference): void {
  const metaValue = pref === "system" ? "light dark" : pref;
  if (typeof document !== "undefined") {
    let meta = document.querySelector<HTMLMetaElement>('meta[name="color-scheme"]');
    if (!meta) {
      meta = document.createElement("meta");
      meta.name = "color-scheme";
      document.head.appendChild(meta);
    }
    meta.content = metaValue;
    if (pref === "system") {
      delete document.documentElement.dataset.theme;
    } else {
      document.documentElement.dataset.theme = pref;
    }
  }
  try {
    if (pref === "system") {
      window.localStorage.removeItem(COLOR_SCHEME_KEY);
    } else {
      window.localStorage.setItem(COLOR_SCHEME_KEY, pref);
    }
  } catch {
    // ignore
  }
}

export function readStoredTeluguFont(): TeluguFontPreference {
  try {
    const val = window.localStorage.getItem(TELUGU_FONT_KEY);
    if (val === "sans" || val === "serif") return val;
  } catch {
    // ignore
  }
  return "serif";
}

export function applyTeluguFontPreference(pref: TeluguFontPreference): void {
  if (typeof document !== "undefined") {
    document.documentElement.dataset.teluguFont = pref;
  }
  try {
    window.localStorage.setItem(TELUGU_FONT_KEY, pref);
  } catch {
    // ignore
  }
}
