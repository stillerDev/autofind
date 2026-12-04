// Shared configuration for the opt-in browser checks (tests/verify_*.js).
// No machine-specific path or port lives in those files any more: point them
// at any Chromium-compatible binary and any running AutoFind UI.
const path = require("path");

const BASE_URL = (process.env.AUTOFIND_BASE_URL || "http://127.0.0.1:9099").replace(/\/$/, "");

function browserOptions() {
  const executablePath = process.env.AUTOFIND_BROWSER_PATH
    || path.join(
      process.env.PROGRAMFILES || "C:\\Program Files",
      "Microsoft", "Edge", "Application", "msedge.exe",
    );
  return { executablePath, headless: true };
}

module.exports = { BASE_URL, browserOptions };
