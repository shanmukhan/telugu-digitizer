(() => {
  try {
    const scheme = localStorage.getItem("color-scheme");
    if (scheme === "light" || scheme === "dark") {
      const meta = document.querySelector('meta[name="color-scheme"]');
      if (meta) meta.setAttribute("content", scheme);
      document.documentElement.dataset.theme = scheme;
    }
    const fontPref = localStorage.getItem("telugu-font");
    if (fontPref === "sans" || fontPref === "serif") {
      document.documentElement.dataset.teluguFont = fontPref;
    }
  } catch {
    // Ignore storage access errors in restricted browsing modes.
  }
})();
