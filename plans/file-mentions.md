# Mentions of files, folders and skills in interviews and chat

## Context
Users want to point the model at specific repository files, folders and skills while
they talk to it. Today they must type paths from memory, nothing checks them, and a
path in the conversation is plain text.

The interviewer and the repository chat can already read the session's checkout
(`list_files`, `search_files`, `read_file`; `backend/app/tools/repository.py`) and its
skills (`list_skills`, `read_skill`, `read_skill_file`; `backend/app/skills/files.py`). A
mention therefore only has to name a valid target. The model reads the target itself, so
no file contents go into the transcript.

**Outcome:** typing `@` in an answer opens a fuzzy picker over the checkout's files,
folders and skills. Choosing one inserts a mention token. In the conversation, mention
tokens render as chips. Clicking a chip opens a read-only viewer: the file at the
checked-out commit, the folder's listing, or the skill's SKILL.md and file list.

### Decisions (from review)
- **Where:** the composer of the four interviews (requirements, onboarding, API design,
  architecture), the free-text "other" answer to the interviewer's questions
  (`Questions.tsx`), and the free chat when a repository is attached.
  Not the first task description (`Intake.tsx`): it is written before the checkout exists.
  ⚠ My reading of "first and third". Correct me if you meant something else.
- **To the model:** the path only. The system guidance explains the token syntax and tells
  the model to read what is mentioned. No contents are added.
- **Targets:** files, folders, and skills: local (`.agents/skills`) and global, those the
  session's model actually gets.
- **Chips:** clickable, with a read-only viewer.
- **Matching:** `@leeoniya/ufuzzy` in the browser. Server-side `?q=` filtering for very
  large repositories comes later; the endpoint already reports `truncated`.

## Approach

### Token syntax (one grammar, shared by the backend and the frontend)
| Target | Token | Example |
|---|---|---|
| File | `@<path>` | `@backend/app/config.py` |
| Folder | `@<path>/` (trailing slash) | `@backend/app/github/` |
| Skill | `@skill:<name>` | `@skill:langfuse` |
| Any of these containing whitespace | backtick-quoted after `@` | `` @`docs/My notes.md` ``, `` @skill:`code review` `` |

- A token starts at the start of the text or after whitespace or `(`. That keeps e-mail
  addresses from matching.
- Trailing `.,;:!?)` is dropped when the remainder resolves. The picker always inserts the
  token followed by a space.
- When the conversation renders, a token becomes a chip only if it resolves against the
  session's mention index. Anything else stays plain text, such as a file deleted by a
  later checkout update.

### Backend
1. **Mention index (new `backend/app/mentions/index.py`).**
   - `tracked_files(root)`: run `git ls-files -s -z` in the checkout. Keep regular files
     only (modes 100644 and 100755); drop symlinks (120000) and submodules (160000), which
     the interviewer's `read_file` can't read either. Cap the list at
     `MAX_INDEX_FILES = 50_000` and set `truncated` beyond that.
   - Cache the list per (root, checked-out commit), keyed with
     `checked_out_commit(GENERATED_CODE_DIR, session_id)`. Bound the cache the way
     `requirements/lookup._contract_cache` is bounded.
   - `session_skills(session_id)` calls `skills.service.available_skills(root,
     workflow_type)`. This is the same merge the turn uses: a local skill hides a global
     one with the same name.
   - Map session ID patterns to their kind and skill workflow type:
     `requirements-session-` → `requirements`; `onboarding-session-`,
     `architecture-session-` and `api-design-session-` → `api_design` (the stage each turn
     takes its skills from); `llm-request-` → `chat`, which is the chat's `session_id`,
     not its request ID.
   - `read_file(root, path)` accepts only paths in the index, resolved inside the root
     (the same check as `workspace_path` in `agent_workflows/runtime.py`). It returns at
     most `VIEW_BYTES = 256 KiB` with `truncated`, and reports a file holding a NUL byte
     in its first 8 KiB as `binary`, without content.
   - `read_skill(skill)` reuses `skills.files.read_text` / `skill_files` for SKILL.md and
     the skill's file list.
2. **Routes (new `backend/app/api/routes/mentions.py`, registered in `api/main.py`).**
   Registering there puts them behind `require_user`.
   - `GET /mentions/{session_id}` returns
     `{commit, files: [path], truncated, skills: [{name, description, source}]}`.
     Folders are derived from the file paths in the browser.
   - `GET /mentions/{session_id}/file?path=` returns
     `{path, commit, content | null, binary, truncated, size}`.
   - `GET /mentions/{session_id}/skills/{name}` returns
     `{name, description, source, content, files}`.
   - Errors: 404 for an unknown ID pattern, a path outside the index or an unknown skill.
     409 `"The repository is not checked out yet"` when there is no checkout on this
     host's disk. 503 when global skill storage is down; local skills are then still
     listed, as `available_skills` already does.
3. **Model guidance.**
   - Add a `MENTIONS` paragraph to `tools/repository.GUIDANCE` and to the "available"
     branch of `chat_guidance`: "`@path` in a user message names a repository file and
     `@path/` a folder: read them with read_file / list_files before you reply or ask about
     them."
   - Add the skill sentence to `skills/files.GUIDANCE`: "`@skill:name` names a skill:
     read it with read_skill."
   - No per-turn change and no change to the stored transcript.

### Frontend
1. Add `@leeoniya/ufuzzy` to `frontend/package.json` (lockfile updated).
2. **`frontend/src/mentions.ts`.** The token grammar (`parseMentions(text)`,
   `formatMention(target)`), the index types, `useMentionIndex(sessionId)` (fetched on
   first use and cached per session and commit; a 409 is kept as "not ready" and fetched
   again on the next `@`), and `searchMentions(index, query)`. The search runs uFuzzy over
   files, derived folders and `skill:` names, shows at most 50 results, puts a match in
   the file name above a match elsewhere in the path, and groups results as Skills,
   Folders, Files.
3. **`frontend/src/MentionPicker.tsx`.** A textarea add-on with ARIA combobox semantics
   (`role="listbox"`, `aria-activedescendant`). Typing `@` at a token start opens it, and
   the text up to the caret is the query. ↑/↓ move, Enter/Tab insert, Esc closes. It
   shows "Repository files are not available yet" for a 409. It does not take over
   Ctrl/⌘+Enter (send).
4. **`frontend/src/MentionChip.tsx`.**
   - `UserMessage` renders a user turn's text with resolved tokens as chip buttons. It
     replaces `<p className="turn-content">{item.content}</p>`.
   - `MentionViewer` is a `<dialog>` that closes on its backdrop (`backdrop.ts`
     `useBackdropClose`, as `SessionDetails.tsx` does). For a file it shows the content in
     `<pre>`, or a notice when the file is binary or cut. For a folder it lists the
     folder's index entries; clicking one opens it. For a skill it shows SKILL.md as
     Markdown (`markdownComponents`) and the skill's files.
5. **Wiring.**
   - `Composer.tsx` gets an optional `mentionSession?: string`; when it is set, the
     picker is on.
   - Pass it from `Requirements.tsx`, `Onboarding.tsx`, `ApiDesign.tsx`,
     `Architecture.tsx` and `App.tsx` (chat: `record.session_id` once a repository chat
     exists; off for a chat's first message and for chats without a repository).
   - Add it to the "other" answer textarea in `Questions.tsx`.
   - Use `UserMessage` for user turns in the same five views. Answers to questions are
     stored as user turns (`answers_text`), so their mentions become chips too.
6. `styles.css`: the picker popover, the chips (a monospace pill with a file, folder or
   skill icon) and the viewer dialog, at the desktop, tablet and phone viewports.

### Contracts (this repository publishes its own)
- `contracts/requirements.json` (+ `requirements.md` if it is rendered from it): add FR-298
  and later for the picker, chips and viewer, and the guidance; NFR/TR for path
  confinement and the tests. Components: Web client, HTTP API, Skills.
- `contracts/api.json`: the three endpoints. Render `contracts/openapi.yaml` from it with
  `app/api_design/openapi.render_openapi`.
- `contracts/parts/frontend/browser/pages.json` and `fixtures/` (`getMentionsBySessionId`,
  `getMentionsBySessionIdFile`, `getMentionsBySessionIdSkillsByName`, plus a requirements
  session fixture with a user turn holding mentions). Check them with
  `backend/tools/check_browser_contract.py`.

## Files to modify
- New: `backend/app/mentions/__init__.py`, `backend/app/mentions/index.py`,
  `backend/app/api/routes/mentions.py`, `backend/tests/test_mentions.py`
- `backend/app/api/main.py` (router), `backend/app/tools/repository.py` (guidance),
  `backend/app/skills/files.py` (guidance)
- New: `frontend/src/mentions.ts`, `frontend/src/MentionPicker.tsx`,
  `frontend/src/MentionChip.tsx`, `frontend/browser-tests/tests/mentions.spec.ts`
- `frontend/src/Composer.tsx`, `Questions.tsx`, `Requirements.tsx`, `Onboarding.tsx`,
  `ApiDesign.tsx`, `Architecture.tsx`, `App.tsx`, `styles.css`, `frontend/package.json`
  and its lockfile
- `contracts/requirements.json`, `contracts/api.json`, `contracts/openapi.yaml`,
  `contracts/parts/frontend/browser/pages.json` and `fixtures/*`

## Reuse
- `github/checkout.py`: `checkout_path`, `checked_out_commit`, `_git_bytes` (for
  `git ls-files`)
- `requirements/lookup.py`: how the API reads a checkout from the shared `app_data`
  volume, the bounded cache, and tolerating "not on this host"
- `skills/service.available_skills`, `skills/files.read_text`, `skill_files`, `merge`
- `agent_workflows/runtime.workspace_tools.workspace_path`: the path confinement rule
- `asyncio_utils.run_sync`, `api/errors.http_error`
- Frontend: `RequirementLookup.tsx` (a provider and context for per-session lookup data,
  and an interactive inline reference), `backdrop.ts`, `SessionDetails.tsx` (dialog),
  `markdown.tsx`, `api.ts` (`readJson`, `failure`)

## Steps
- [x] Backend: `mentions/index.py` (tracked files, cache, session kind map, file and skill reads) with unit tests on a temporary git repo
- [x] Backend: `api/routes/mentions.py` and register it; route tests (auth, 404/409, path traversal, binary, truncation, local skill hiding a global one)
- [x] Backend: mention guidance in `tools/repository.py` and `skills/files.py`; update the tests that assert on the guidance text
- [x] Frontend: add `@leeoniya/ufuzzy`; `mentions.ts` (grammar, index hook, search)
- [x] Frontend: `MentionPicker.tsx` and wire it into `Composer` and the `Questions` "other" answer
- [x] Frontend: `MentionChip.tsx` (`UserMessage`, `MentionViewer`) and use it for user turns in the five views
- [x] Styles for the picker, chips and viewer at all viewports
- [x] Contracts: requirements, `api.json` → `openapi.yaml`, browser `pages.json` and fixtures
- [x] Browser tests: `mentions.spec.ts`
- [x] Docs: a short section in `docs/task-flows.md` (mention syntax, and what the model is told)

## Verification
- `cd backend && pytest tests/test_mentions.py tests/test_skill_files.py tests/test_repository_checkout.py`, then the full `pytest`.
- `cd frontend && npm run build` (type check).
- `python backend/tools/check_browser_contract.py`, then the Playwright suite in
  `frontend/browser-tests`, including the new `mentions.spec.ts`:
  - `@` opens the picker, and typing filters it;
  - choosing with the keyboard and with a click/tap inserts the token;
  - Ctrl/⌘+Enter still sends;
  - the chip renders in the sent turn, and clicking it opens the viewer, which fits the window on @desktop, @tablet and @phone;
  - a 409 index shows the "not available yet" notice.
- Manual run on a local stack (`backend/tools/dev_stack.py`), on a real repository:
  - In a requirements interview, mention a file, a folder and a local skill. In Langfuse,
    the turn should show `read_file`, `list_files` and `read_skill` calls for them.
  - In a repository chat, check that the second message offers the picker and the first
    doesn't.
  - Mention a global skill selected for `requirements`; it should be listed. One that
    isn't selected should not be listed.
