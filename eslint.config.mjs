// Yalnızca hata arayan önerilen kurallar. Biçim denetlenmez: app.js'in yazımı bilerek korunur
// (tests/test_frontend_wiring.py dosyada metin arar).
import js from "@eslint/js";
import globals from "globals";

export default [
  js.configs.recommended,
  {
    files: ["app.js", "login.js"],
    languageOptions: { sourceType: "script", globals: globals.browser },
    rules: {
      // Hatanın türü önemli değilse catch değişkeni kullanılmadan da yazılabilir.
      "no-unused-vars": ["error", { caughtErrors: "none" }],
      // Erişilemeyen localStorage gibi isteğe bağlı adımlar sessizce atlanır.
      "no-empty": ["error", { allowEmptyCatch: true }],
    },
  },
  { files: ["app.js"], languageOptions: { globals: { Chart: "readonly" } } }, // vendor/chart.umd.js
];
