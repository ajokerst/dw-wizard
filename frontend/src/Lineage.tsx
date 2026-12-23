import { useEffect, useRef, useState } from "react";
import { api } from "./api";
import type { WizardState } from "./types";

/** Full-window lineage graph of the current design. */
export default function Lineage({ state, theme, onClose }: { state: WizardState; theme: string; onClose: () => void }) {
  const [page, setPage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const ref = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    ref.current?.showModal();
    api.lineage(state, theme).then(setPage).catch((e) => setError((e as Error).message));
  }, []); // eslint-disable-line

  return (
    <dialog ref={ref} className="lineage" aria-label="Lineage" onClose={onClose}>
      <button className="ghost close" onClick={() => ref.current?.close()}>Close</button>
      {error && <p className="error">{error}</p>}
      {!page && !error && <p className="muted">Drawing the lineage...</p>}
      {page && <iframe title="Lineage graph" srcDoc={page} sandbox="allow-scripts" />}
    </dialog>
  );
}
