import { useRef, type MouseEvent, type PointerEvent } from "react";

/** Whether the point of a pointer event is on the element itself (its backdrop), not on
 * anything inside it. With touch the pointer is captured by the element it went down on,
 * so the event's target alone does not say where the press ended. */
function onElement(event: PointerEvent<HTMLElement>): boolean {
  const element = event.currentTarget;
  const hit = typeof document.elementFromPoint === "function"
    ? document.elementFromPoint(event.clientX, event.clientY)
    : event.target;
  return hit === element;
}

/** Handlers for a modal's backdrop element that close the modal only on a press that both
 * starts and ends on the backdrop, whatever the pointer (mouse, touch or pen). A press that
 * starts inside the modal and ends on the backdrop, or the reverse, keeps it open. */
export function useBackdropClose(onClose: () => void) {
  // Whether the current press went down on the backdrop and was released there; null
  // when no pointer press has been seen.
  const press = useRef<{ down: boolean; up: boolean } | null>(null);
  return {
    onPointerDown(event: PointerEvent<HTMLElement>) {
      if (!event.isPrimary) return;
      press.current = { down: event.target === event.currentTarget, up: false };
    },
    onPointerUp(event: PointerEvent<HTMLElement>) {
      if (!event.isPrimary || !press.current) return;
      press.current.up = onElement(event);
    },
    onPointerCancel() {
      press.current = { down: false, up: false };
    },
    onClick(event: MouseEvent<HTMLElement>) {
      const state = press.current;
      press.current = null;
      if (event.target !== event.currentTarget) return;
      // A click without a pointer press before it (such as one dispatched by a script)
      // counts as a click on its target.
      if (state && !(state.down && state.up)) return;
      onClose();
    },
  };
}
