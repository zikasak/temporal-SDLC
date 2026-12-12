import type { JSX } from "react";

/**
 * The Settings tab. It takes no props and calls the API with `fetch` (paths as given, a
 * test replaces `globalThis.fetch`):
 *
 * - `GET /api/settings` on mounting: `{ workflows, agent, workflow_labels, providers,
 *   openai_endpoint, provider_max_age_seconds }` as before, where `workflows` maps a
 *   workflow type to `{ adapter, model, thinking_level, compaction_tokens }`, `agent` is
 *   `{ contract_embed_chars, agents_md_chars }`, `workflow_labels` maps a type to its label
 *   and `openai_endpoint` is `{ display_name: null }`. `providers` maps an adapter ("pi",
 *   "openai", "claude") to the stored list `{ label, models: [{ id, label, thinking_levels
 *   (includes "default"), context_window }], error: string | null, hint: string | null,
 *   refreshed_at: string | null, stale: boolean }`; `refreshed_at` is the ISO 8601 UTC time
 *   of the stored list's discovery, null while no list is stored for that adapter (then
 *   `models` is empty and `error` null); `stale`, set by the API, is true when the list is
 *   missing or older than the maximum age. `provider_max_age_seconds` is the maximum age of
 *   a stored list.
 * - `GET /api/settings?refresh=true`: the same request repeated with the `refresh=true`
 *   query; the API discovers every provider's list at once and answers the same object, with
 *   `providers` in the same shape (with `refreshed_at` set to the discovery time, or the old
 *   stored list and the failure's `error` for a provider whose discovery failed). There is no
 *   separate providers endpoint.
 * - `GET /api/skills` (the global skills section, answer `[]`), `PUT /api/settings` when saving.
 *
 * Behaviour: the tab is shown at once from the `GET /api/settings` answer. When any
 * provider has `stale` true (its list is missing or older than the maximum age, as decided
 * by the API, not the browser clock), the tab calls
 * `GET /api/settings?refresh=true` once in the background after showing the stored lists, and
 * when it answers replaces the displayed provider lists with the answer's `providers`,
 * without blocking the page and without discarding the user's unsaved edits; when no
 * provider is `stale` it makes no such call. While a provider has no stored list a loading indicator (role "status",
 * text containing "Loading") shows on that provider's lists. A workflow's model or thinking
 * level not offered by the displayed lists (or with no list stored for its provider) shows
 * the text "Not Available" as its selection, and the text "(unavailable)" is never shown.
 * "Save settings" (button) is disabled while any workflow's model or thinking level is not
 * offered by the displayed lists, until the user chooses an offered value. The button
 * "Refresh provider options" calls `GET /api/settings?refresh=true` at once whatever the age of
 * the lists and shows the answer; a provider's `error` is shown next to its list while its
 * stored models stay offered.
 */
declare function Settings(): JSX.Element;
export default Settings;
