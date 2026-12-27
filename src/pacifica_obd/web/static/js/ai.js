// Reading the AI configuration payload, shared by Settings and the Assistant.

export function savedProviders(config) {
  if (Array.isArray(config.saved_key_providers)) return config.saved_key_providers;
  return Object.entries(config.keys || {})
    .filter(([, info]) => info?.configured)
    .map(([id]) => id);
}

// A provider's human name without the parenthetical ("Anthropic (Claude)" ->
// "Anthropic"), for a sentence and a one-click button.
export function providerShort(config, provider) {
  const label = config?.provider_labels?.[provider] || provider || "provider";
  return String(label).replace(/\s*\(.*\)\s*$/, "");
}

export function article(name) {
  return /^(LM|LLM|[AEIOU])/i.test(String(name)) ? "An" : "A";
}

// The server sends an explicit `state`; derive it when it does not, so a saved key
// is never misreported as "no provider".
export function configState(config) {
  if (config.state) return config.state;
  if (!config.provider) return savedProviders(config).length ? "key_without_provider"
    : "unconfigured";
  if (config.requires_key && !config.keys?.[config.provider]?.configured) {
    return "provider_without_key";
  }
  return "ready";
}
