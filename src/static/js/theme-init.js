try {
  var savedScheme = localStorage.getItem("color-scheme");
  var meta = document.querySelector('meta[name="color-scheme"]');
  if (meta && (savedScheme === "light" || savedScheme === "dark")) {
    meta.content = savedScheme;
  }
} catch (_) {}
