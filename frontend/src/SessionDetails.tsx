import { createContext, useContext, useEffect, useId, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useBackdropClose } from "./backdrop";

/** The right end of the flow panel's bar, where a panel puts its details button when the
 * window is narrow; null outside the panel or before the bar is mounted. */
export const PanelTools = createContext<HTMLElement | null>(null);

const NARROW = "(max-width: 760px)";

function subscribe(onChange: () => void) {
  const query = window.matchMedia(NARROW);
  query.addEventListener("change", onChange);
  return () => query.removeEventListener("change", onChange);
}

function isNarrow() {
  return window.matchMedia(NARROW).matches;
}

/** A session's technical details, such as its repository, ID and task flow. In a wide
 * window they are shown in place; in a narrow one they are behind a "Details" button in the
 * panel's bar, opposite "All flows", which opens them in a dialog. */
export function SessionDetails({ show, children }: {
  /** Whether there is anything to show yet. */
  show: boolean;
  children: ReactNode;
}) {
  const tools = useContext(PanelTools);
  const narrow = useSyncExternalStore(subscribe, isNarrow, () => false);
  const [open, setOpen] = useState(false);
  if (!show) return null;
  if (!narrow || !tools) return <div className="session-details">{children}</div>;
  return createPortal(
    <>
      <button type="button" className="details-button" aria-haspopup="dialog"
        onClick={() => setOpen(true)}>
        Details
      </button>
      {open && <DetailsDialog onClose={() => setOpen(false)}>{children}</DetailsDialog>}
    </>,
    tools,
  );
}

function DetailsDialog({ onClose, children }: { onClose: () => void; children: ReactNode }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const title = useId();
  const backdrop = useBackdropClose(onClose);
  useEffect(() => {
    const element = dialog.current;
    if (!element || element.open) return;
    if (typeof element.showModal === "function") element.showModal();
    else element.setAttribute("open", "");
  }, []);
  return (
    <dialog ref={dialog} className="details-dialog" aria-labelledby={title}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      // A press that starts and ends on the backdrop, outside the dialog's box, closes it.
      {...backdrop}>
      {/* The dialog has no padding of its own, so that a press on it is on the backdrop. */}
      <div className="details-dialog-body">
        <div className="details-dialog-header">
          <h2 id={title}>Details</h2>
          <button type="button" onClick={onClose}>Close</button>
        </div>
        <div className="session-details">{children}</div>
      </div>
    </dialog>
  );
}
