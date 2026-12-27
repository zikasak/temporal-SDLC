import { useEffect, useRef, useState, type FormEvent } from "react";
import { useHasPermission, useIsAdmin } from "./Surfaces";
import { errorMessage, failure, isObject, readBody } from "./api";

// A global skill (Agent Skills format) uploaded with skills.manage, available to every
// user's agents in its selected stages (workflow types).
type GlobalSkill = {
  skill_id: string;
  name: string;
  description: string;
  workflow_types: string[];
  files: string[];
  created_at: string;
  updated_at: string;
};

// The backend's limit on one upload (POST /skills, PUT /skills/{skill_id}).
const MAX_UPLOAD_BYTES = 5 * 1024 * 1024;
const ACCEPTED = ".zip,.md,application/zip,text/markdown";

function skillResponse(value: unknown): GlobalSkill {
  if (!isObject(value) || typeof value.skill_id !== "string" || typeof value.name !== "string" ||
      typeof value.description !== "string" || !Array.isArray(value.workflow_types) ||
      !value.workflow_types.every((item) => typeof item === "string") ||
      !Array.isArray(value.files) || !value.files.every((item) => typeof item === "string")) {
    throw new Error("The backend returned an invalid skill.");
  }
  return value as GlobalSkill;
}

function skillsResponse(value: unknown): GlobalSkill[] {
  if (!Array.isArray(value)) throw new Error("The backend returned an invalid skill list.");
  return value.map(skillResponse);
}

function byName(skills: GlobalSkill[]) {
  return [...skills].sort((a, b) => a.name.localeCompare(b.name));
}

/** Why a chosen file cannot be uploaded, or "" when it can. */
function fileProblem(file: File | null) {
  if (!file) return "Choose a .zip of the skill folder or a SKILL.md.";
  if (file.size > MAX_UPLOAD_BYTES) return "The file is larger than 5 MB.";
  const name = file.name.toLowerCase();
  if (!name.endsWith(".zip") && !name.endsWith(".md")) return "Choose a .zip or a SKILL.md file.";
  return "";
}

function uploadForm(file: File, stages: string[]) {
  const form = new FormData();
  form.append("file", file);
  for (const stage of stages) form.append("workflow_types", stage);
  return form;
}

function StagePicker({ idPrefix, labels, selected, disabled, onChange }: {
  idPrefix: string; labels: Record<string, string>; selected: string[]; disabled: boolean;
  onChange: (stages: string[]) => void;
}) {
  return (
    <fieldset className="skill-stages" disabled={disabled}>
      <legend>Stages</legend>
      {Object.entries(labels).map(([key, label]) => (
        <label className="checkbox-label" key={key} htmlFor={`${idPrefix}-${key}`}>
          <input id={`${idPrefix}-${key}`} type="checkbox" checked={selected.includes(key)}
            onChange={(event) => onChange(event.target.checked
              ? Object.keys(labels).filter((item) => item === key || selected.includes(item))
              : selected.filter((item) => item !== key))} /> {label}
        </label>
      ))}
    </fieldset>
  );
}

/** The global skills: listed to every signed-in user; uploaded, replaced, given other
 * stages and deleted with skills.manage. */
export default function GlobalSkills({ workflowLabels }: {
  workflowLabels: Record<string, string>;
}) {
  const isAdmin = useIsAdmin();
  const canManageSkills = useHasPermission("skills.manage");
  const admin = isAdmin || canManageSkills;
  const [skills, setSkills] = useState<GlobalSkill[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [reload, setReload] = useState(0);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  // The action in flight: "upload", or an action and the skill it concerns.
  const [busy, setBusy] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [stages, setStages] = useState<string[]>([]);
  const fileInput = useRef<HTMLInputElement>(null);
  // The skill whose stages are being edited, with the draft selection.
  const [editing, setEditing] = useState<{ id: string; stages: string[] } | null>(null);
  const replaceInput = useRef<HTMLInputElement>(null);
  const [replacing, setReplacing] = useState<GlobalSkill | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    void (async () => {
      try {
        const response = await fetch("/api/skills", { signal: controller.signal });
        const body = await readBody(response);
        if (!response.ok) throw new Error(errorMessage(body, response.status));
        if (!controller.signal.aborted) { setSkills(byName(skillsResponse(body))); setError(""); }
      } catch (caught) {
        if (!controller.signal.aborted) setError(failure(caught, "Could not load the global skills."));
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    })();
    return () => controller.abort();
  }, [reload]);

  function stored(skill: GlobalSkill) {
    setSkills((current) => byName([...(current ?? []).filter((item) => item.skill_id !== skill.skill_id), skill]));
  }

  async function run(action: string, request: () => Promise<Response>, done: (body: unknown) => string,
                     fallback: string) {
    setBusy(action);
    setError("");
    setNotice("");
    try {
      const response = await request();
      const body = await readBody(response);
      if (!response.ok) throw new Error(errorMessage(body, response.status));
      setNotice(done(body));
      return true;
    } catch (caught) {
      setError(failure(caught, fallback));
      return false;
    } finally {
      setBusy("");
    }
  }

  async function upload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!file || fileProblem(file) || busy) return;
    const ok = await run("upload",
      () => fetch("/api/skills", { method: "POST", body: uploadForm(file, stages) }),
      (body) => {
        const skill = skillResponse(body);
        stored(skill);
        return `Uploaded the skill ${skill.name}.`;
      }, "Could not upload the skill.");
    if (ok) {
      setFile(null);
      setStages([]);
      if (fileInput.current) fileInput.current.value = "";
    }
  }

  function chooseReplacement(skill: GlobalSkill) {
    setReplacing(skill);
    setError("");
    setNotice("");
    replaceInput.current?.click();
  }

  async function replace(skill: GlobalSkill, chosen: File) {
    const problem = fileProblem(chosen);
    if (problem) {
      setError(problem);
      return;
    }
    if (!window.confirm(`Replace the files of the skill ${skill.name} with ${chosen.name}? Its stages stay as selected.`)) return;
    await run(`replace:${skill.skill_id}`,
      () => fetch(`/api/skills/${encodeURIComponent(skill.skill_id)}`,
        { method: "PUT", body: uploadForm(chosen, skill.workflow_types) }),
      (body) => {
        const saved = skillResponse(body);
        stored(saved);
        return `Replaced the skill ${skill.name}${saved.name !== skill.name ? `; it is now named ${saved.name}` : ""}.`;
      }, "Could not replace the skill.");
  }

  async function saveStages(skill: GlobalSkill, selected: string[]) {
    const ok = await run(`stages:${skill.skill_id}`,
      () => fetch(`/api/skills/${encodeURIComponent(skill.skill_id)}`, {
        method: "PATCH", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ workflow_types: selected }),
      }),
      (body) => {
        stored(skillResponse(body));
        return `Saved the stages of ${skill.name}.`;
      }, "Could not save the skill's stages.");
    if (ok) setEditing(null);
  }

  async function remove(skill: GlobalSkill) {
    if (!window.confirm(`Delete the skill ${skill.name}? No agent will be offered it any more.`)) return;
    await run(`delete:${skill.skill_id}`,
      () => fetch(`/api/skills/${encodeURIComponent(skill.skill_id)}`, { method: "DELETE" }),
      () => {
        setSkills((current) => (current ?? []).filter((item) => item.skill_id !== skill.skill_id));
        return `Deleted the skill ${skill.name}.`;
      }, "Could not delete the skill.");
  }

  const stageNames = (keys: string[]) => keys.length
    ? keys.map((key) => workflowLabels[key] ?? key).join(", ") : "No stage: offered to no agent";
  const problem = file ? fileProblem(file) : "";

  return (
    <section className="workflow-settings global-skills" aria-labelledby="global-skills-heading">
      <div className="settings-heading">
        <h2 id="global-skills-heading">Global skills</h2>
        <p>
          Skills in the Agent Skills format: a SKILL.md whose frontmatter gives a name and a description,
          plus optional files. A global skill is offered to the agents of every user's sessions in the stages
          selected for it; a repository's own skills in .agents/skills are offered in every stage and take the
          place of a global skill with the same name. Agents read skills as text only; nothing in a skill is run.
          {admin ? "" : " Only a user with the skills.manage permission can upload, change or delete them."}
        </p>
      </div>
      {loading && !skills ? <p role="status">Loading skills…</p> : skills && (
        skills.length ? (
          <ul className="skill-list">
            {skills.map((skill) => {
              const working = busy.endsWith(`:${skill.skill_id}`);
              const edit = editing?.id === skill.skill_id ? editing : null;
              return (
                <li className="skill-item" key={skill.skill_id}>
                  <div className="skill-summary">
                    <strong>{skill.name}</strong>
                    <p>{skill.description}</p>
                    <p className="field-hint">
                      {skill.files.length} {skill.files.length === 1 ? "file" : "files"} · Stages: {stageNames(skill.workflow_types)}
                    </p>
                  </div>
                  {admin && (edit ? (
                    <div className="skill-edit">
                      <StagePicker idPrefix={`skill-${skill.skill_id}`} labels={workflowLabels}
                        selected={edit.stages} disabled={!!busy}
                        onChange={(next) => setEditing({ id: skill.skill_id, stages: next })} />
                      <div className="repository-actions">
                        <button type="button" className="submit-button" disabled={!!busy}
                          onClick={() => void saveStages(skill, edit.stages)}>
                          {busy === `stages:${skill.skill_id}` ? "Saving…" : "Save stages"}
                        </button>
                        <button type="button" className="workflows-refresh" disabled={!!busy}
                          onClick={() => setEditing(null)}>Cancel</button>
                      </div>
                    </div>
                  ) : (
                    <div className="repository-actions skill-actions">
                      <button type="button" className="workflows-refresh" disabled={!!busy}
                        onClick={() => setEditing({ id: skill.skill_id, stages: skill.workflow_types })}>Change stages</button>
                      <button type="button" className="workflows-refresh" disabled={!!busy}
                        onClick={() => chooseReplacement(skill)}>
                        {busy === `replace:${skill.skill_id}` ? "Replacing…" : "Replace"}
                      </button>
                      <button type="button" className="danger-button" disabled={!!busy}
                        onClick={() => void remove(skill)}>
                        {working && busy.startsWith("delete:") ? "Deleting…" : "Delete"}
                      </button>
                    </div>
                  ))}
                </li>
              );
            })}
          </ul>
        ) : <p className="settings-hint">No global skills are uploaded.</p>
      )}
      {!loading && !skills && (
        <button className="workflows-refresh" type="button" onClick={() => setReload((value) => value + 1)}>Retry loading</button>
      )}
      {admin && (
        <>
          <input ref={replaceInput} type="file" accept={ACCEPTED} hidden aria-hidden="true" tabIndex={-1}
            onChange={(event) => {
              const chosen = event.target.files?.[0];
              event.target.value = "";
              if (chosen && replacing) void replace(replacing, chosen);
            }} />
          <form className="message-form github-token-form skill-upload" onSubmit={(event) => void upload(event)}>
            <h3>Upload a skill</h3>
            <label htmlFor="skill-file">A .zip of the skill folder or a single SKILL.md (at most 5 MB)</label>
            <input id="skill-file" ref={fileInput} type="file" accept={ACCEPTED} disabled={!!busy}
              aria-invalid={!!problem} aria-describedby={problem ? "skill-file-error" : undefined}
              onChange={(event) => { setFile(event.target.files?.[0] ?? null); setError(""); setNotice(""); }} />
            {problem && <p id="skill-file-error" className="field-hint">{problem}</p>}
            <StagePicker idPrefix="skill-upload" labels={workflowLabels} selected={stages}
              disabled={!!busy} onChange={setStages} />
            {!stages.length && <p className="field-hint">Without a stage the skill is saved but offered to no agent.</p>}
            <div className="repository-actions">
              <button type="submit" className="submit-button" disabled={!file || !!problem || !!busy}>
                {busy === "upload" ? "Uploading…" : "Upload skill"}
              </button>
            </div>
          </form>
        </>
      )}
      {error && <p className="connector-error" role="alert">{error}</p>}
      <p className="connector-notice" role="status">{notice}</p>
    </section>
  );
}
