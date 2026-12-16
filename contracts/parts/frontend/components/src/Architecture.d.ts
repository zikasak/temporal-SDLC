import type { JSX } from "react";

/**
 * The architecture session panel. It takes no props. It opens the session whose ID is the
 * `session_id` query parameter of `window.location` (for example `?mode=architecture&session_id=abc`)
 * and calls the API with `fetch` (a test replaces `globalThis.fetch`):
 *
 * - `GET /api/architecture/sessions/{session_id}` on mounting, answering a session object
 *   `{ session_id, source_session_id, status, kind, messages: [{ role, content }], requirements: [],
 *   lookup_requirements: [], architecture, structure, skip_declined, document, error, task_flow_id,
 *   problems: [], api_design_session_id, http_surface }` where `status` is one of "preparing",
 *   "drafting", "interviewing", "turn_running", "finalizing", "completed", "skipped", "failed",
 *   `task_flow_id` and `api_design_session_id` are strings or null, `document` is null or
 *   `{ document_id, filename, revision }`, and `http_surface` is true, false, or null/absent for
 *   older sessions. The answer's content type is JSON (`Response` with a JSON body).
 * - Any other call the panel makes (such as `GET /api/auth/me` or `GET /api/workflows`) may be answered
 *   with an error status or an empty object.
 *
 * Behaviour: the panel reads `http_surface` from the session. While the session is "completed" or
 * "skipped", `api_design_session_id` is null and `http_surface` is true, null or absent, the panel
 * shows the text "Starting the API design…" and polls the session again every 2 seconds (up to a
 * limited number of times). When `api_design_session_id` is set, it shows a link "Continue with the
 * API design →" to `?mode=api-design&session_id=<id>`.
 *
 * When the session is "completed" or "skipped" and `http_surface` is false, the panel does not show
 * "Starting the API design…" and does not poll the session again (no further
 * `GET /api/architecture/sessions/{session_id}` call after the answer, even after more than 30 seconds
 * of timer time). Instead it states that the project has no HTTP surface, so the API design was
 * skipped and the task goes straight to its delivery (the text mentions "no HTTP surface" and that
 * the API design was skipped), and, when `task_flow_id` is a string, shows a link (an anchor)
 * whose `href` is `?parent=<task_flow_id URL-encoded>`, the task flow's steps view where the delivery
 * progress is shown. While the session is in any other status the message is not shown.
 */
declare function Architecture(): JSX.Element;
export default Architecture;
