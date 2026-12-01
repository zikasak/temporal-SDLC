import { isObject } from "./api";
import { questionList } from "./Questions";
import { lookupRequirementList, type LookupRequirement } from "./RequirementLookup";

/**
 * The session-record prefix shared by every chat-facing page: an object with
 * a string `session_id`, a `status` from `statuses` and a `messages` array
 * of `{ role: "user" | "assistant", content: string }`.
 * Throws `new Error(error)` and otherwise returns the record narrowed to
 * `{ session_id: string }`, so `session_id` is already a string.
 */
export function baseSessionRecord(
  value: unknown,
  statuses: readonly unknown[],
  error: string,
): Record<string, unknown> & { session_id: string } {
  if (
    !isObject(value) ||
    typeof value.session_id !== "string" ||
    !statuses.includes(value.status) ||
    !Array.isArray(value.messages) ||
    !value.messages.every(
      (item) =>
        isObject(item) &&
        (item.role === "user" || item.role === "assistant") &&
        typeof item.content === "string",
    )
  ) {
    throw new Error(error);
  }
  return value as Record<string, unknown> & { session_id: string };
}

/** Maps a validated record's raw `messages` to the chat shape. */
export function sessionMessages(value: Record<string, unknown>) {
  return (value.messages as { role: "user" | "assistant"; content: string; questions?: unknown }[]).map(
    (item) => ({
      role: item.role,
      content: item.content,
      questions: questionList(item.questions),
    }),
  );
}

/** Reads the `forked_from` branch origin of a validated record. */
export function forkedFrom(value: Record<string, unknown>): {
  session_id: string;
  message_index: number;
} | null {
  const origin = value.forked_from;
  return isObject(origin) &&
    typeof origin.session_id === "string" &&
    typeof origin.message_index === "number"
    ? { session_id: origin.session_id, message_index: origin.message_index }
    : null;
}

/** Reads the top-level task flow the session is a stage of. */
export function taskFlowId(value: Record<string, unknown>): string | null {
  return "task_flow_id" in value && typeof value.task_flow_id === "string"
    ? value.task_flow_id
    : null;
}

/** Reads every requirement a mentioned requirement ID can refer to. */
export function lookupRequirements(value: Record<string, unknown>): LookupRequirement[] {
  return lookupRequirementList("lookup_requirements" in value ? value.lookup_requirements : null);
}
