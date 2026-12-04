// Fixed for the page lifetime. Changing source requires a full navigation.
const mode = new URLSearchParams(window.location.search).get("mode");
export const sourceMode = __DEMO_ONLY__ || mode === "demo" ? "fixture"
  : mode === "plan-demo" ? "api-plan" : "api-live";
