import { useEffect, useId, useRef, useState } from "react";

interface HelpTipProps {
  title: string;
  description: string;
  whenToUse?: string;
  warning?: string;
  label?: string;
}

export function HelpTip({
  title,
  description,
  whenToUse,
  warning,
  label,
}: HelpTipProps) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef<HTMLSpanElement>(null);
  const cardId = useId();

  useEffect(() => {
    if (!open) return;
    function onPointerDown(e: MouseEvent) {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    }
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        setOpen(false);
      }
    }
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  return (
    <span ref={wrapRef} className="help-tip-wrap">
      <button
        type="button"
        className="help-tip-btn"
        aria-label={label ?? `Explain ${title}`}
        aria-expanded={open}
        aria-controls={open ? cardId : undefined}
        title={`${title}: ${description}`}
        onClick={(e) => {
          e.stopPropagation();
          setOpen((v) => !v);
        }}
      >
        ?
      </button>
      {open && (
        <div id={cardId} role="region" aria-label={title} className="help-tip-card">
          <strong>{title}</strong>
          <p style={{ margin: "0 0 0.25rem" }}>{description}</p>
          {whenToUse && (
            <p className="hint-text" style={{ margin: 0 }}>
              <strong>When to use:</strong> {whenToUse}
            </p>
          )}
          {warning && <div className="help-tip-warn">⚠ {warning}</div>}
        </div>
      )}
    </span>
  );
}
