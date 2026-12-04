import { useId, useRef, useState, type FormEvent, type KeyboardEvent, type ReactNode } from "react";
import { MentionTextarea } from "./MentionPicker";
import { RequirementText } from "./RequirementLookup";

/** A question the model asked with ask_user: the user picks an option or writes their own. */
export type Question = { question: string; options: string[] };

const MAX_ANSWER_CHARS = 50000;

const OTHER = "\u0000other";

function isQuestion(value: unknown): value is Question {
  return typeof value === "object" && value !== null &&
    typeof (value as Question).question === "string" &&
    Array.isArray((value as Question).options) &&
    (value as Question).options.every((option) => typeof option === "string");
}

/** The questions in `value`; none when it holds anything else. */
export function questionList(value: unknown): Question[] {
  return Array.isArray(value) && value.every(isQuestion) ? value : [];
}

/** The questions a message asked, listed under it in the conversation. */
export function AskedQuestions({ questions }: { questions: Question[] }) {
  if (questions.length === 0) return null;
  return (
    <ol className="asked-questions">
      {questions.map((item, index) => <li key={index}>
        <strong><RequirementText text={item.question} /></strong>
        <span>{item.options.map((option, position) => <span key={position}>
          {position > 0 && " · "}<RequirementText text={option} />
        </span>)}</span>
      </li>)}
    </ol>
  );
}

/** One choice per question, each an option or the user's own answer under "Other". */
export function QuestionForm({ questions, disabled, submitting, label = "Send answers", onSubmit, mentionSession }: {
  questions: Question[];
  disabled: boolean;
  submitting: boolean;
  label?: string;
  /** The session whose files, folders and skills an answer of one's own can mention. */
  mentionSession?: string;
  onSubmit: (answers: string[]) => Promise<boolean>;
}) {
  const [choices, setChoices] = useState<Choice[]>(() => questions.map(() => noChoice));
  const answers = choices.map(choiceAnswer);
  const answered = answers.filter(Boolean).length;
  const complete = answers.length === questions.length && answered === questions.length;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!complete || disabled) return;
    if (await onSubmit(answers)) setChoices(questions.map(() => noChoice));
  }

  return (
    <form className="question-form" onSubmit={submit}>
      <QuestionTabs label="Questions" tabs={questions.map((item, index) => ({
        key: String(index),
        label: item.question,
        answered: Boolean(answers[index]),
        content: (
          <QuestionField name={`question-${index}`} question={item} disabled={disabled}
            value={choices[index]} mentionSession={mentionSession}
            onChange={(choice) => setChoices(choices.map((old, position) => (position === index ? choice : old)))} />
        ),
      }))} />
      <div className="question-actions">
        {questions.length > 1 && (
          <span className="question-progress">{answered} of {questions.length} answered</span>
        )}
        <button className="run-button" type="submit" disabled={disabled || !complete}>
          <span>{submitting ? "Sending" : label}</span>
          {submitting && <span className="spinner" aria-hidden="true" />}
        </button>
      </div>
    </form>
  );
}

/** One question of a set shown as tabs; `label` is its plain-text title. */
export type QuestionTab = {
  key: string;
  label: string;
  /** Who asked, shown above the label, such as "The test agent". */
  owner?: string;
  answered: boolean;
  content: ReactNode;
};

/** Several questions shown one at a time, switched like a browser's tabs; a single
 * question is shown on its own. Every panel stays mounted, so a choice or an answer of
 * one's own is kept while another question is shown. */
export function QuestionTabs({ tabs, label }: { tabs: QuestionTab[]; label: string }) {
  const [activeKey, setActiveKey] = useState<string | null>(null);
  const tabRefs = useRef<(HTMLButtonElement | null)[]>([]);
  const id = useId();
  if (tabs.length === 0) return null;
  if (tabs.length === 1) return <div className="question-panel">{tabs[0].content}</div>;
  // A question that is gone, such as one answered by an agent's group, falls back to the first.
  const active = Math.max(0, tabs.findIndex((tab) => tab.key === activeKey));

  function select(index: number) {
    setActiveKey(tabs[index].key);
    tabRefs.current[index]?.focus();
  }

  function onKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    const moves: Record<string, number> = {
      ArrowRight: active + 1, ArrowLeft: active - 1, Home: 0, End: tabs.length - 1,
    };
    if (!(event.key in moves)) return;
    event.preventDefault();
    select((moves[event.key] + tabs.length) % tabs.length);
  }

  return (
    <div className="question-tabs">
      <div className="question-tablist" role="tablist" aria-label={label} onKeyDown={onKeyDown}>
        {tabs.map((tab, index) => (
          <button key={tab.key} ref={(element) => { tabRefs.current[index] = element; }}
            type="button" role="tab" id={`${id}-tab-${index}`} aria-controls={`${id}-panel-${index}`}
            aria-selected={index === active} tabIndex={index === active ? 0 : -1}
            className={`question-tab${tab.answered ? " question-tab-answered" : ""}`}
            title={tab.label} onClick={() => setActiveKey(tab.key)}>
            <span className="question-tab-number" aria-hidden="true">{tab.answered ? "\u2713" : index + 1}</span>
            <span className="question-tab-text">
              {tab.owner && <span className="question-tab-owner">{tab.owner}</span>}
              <span className="question-tab-label">{tab.label}</span>
            </span>
            {tab.answered && <span className="visually-hidden"> (answered)</span>}
          </button>
        ))}
      </div>
      {tabs.map((tab, index) => (
        <div key={tab.key} className="question-panel" role="tabpanel" id={`${id}-panel-${index}`}
          aria-labelledby={`${id}-tab-${index}`} hidden={index !== active}>
          {tab.content}
        </div>
      ))}
    </div>
  );
}

/** What the user picked for one question: an option, or "Other" with their own text. */
export type Choice = { option: string; other: string };

export const noChoice: Choice = { option: "", other: "" };

/** The answer a choice gives; empty while it gives none. */
export function choiceAnswer(choice: Choice) {
  return (choice.option === OTHER ? choice.other : choice.option).trim();
}

/** One question with its options and "Other"; the parent holds the choice. */
export function QuestionField({ name, question, value, disabled, onChange, mentionSession }: {
  name: string;
  question: Question;
  value: Choice;
  disabled: boolean;
  onChange: (choice: Choice) => void;
  /** The session whose files, folders and skills the answer under "Other" can mention. */
  mentionSession?: string;
}) {
  return (
    <fieldset disabled={disabled}>
      <legend><RequirementText text={question.question} /></legend>
      {question.options.map((option) => (
        <label key={option} className="question-option">
          <input type="radio" name={name} value={option} checked={value.option === option}
            onChange={() => onChange({ ...value, option })} />
          <span><RequirementText text={option} /></span>
        </label>
      ))}
      <label className="question-option">
        <input type="radio" name={name} value={OTHER} checked={value.option === OTHER}
          onChange={() => onChange({ ...value, option: OTHER })} />
        <span>Other</span>
      </label>
      {value.option === OTHER && (
        <MentionTextarea className="question-other" rows={3} maxLength={MAX_ANSWER_CHARS} autoFocus
          aria-label={`Your answer to: ${question.question}`} value={value.other}
          placeholder="Write your own answer…" mentionSession={mentionSession}
          onValueChange={(other) => onChange({ ...value, other })} />
      )}
    </fieldset>
  );
}
