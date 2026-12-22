interface OnboardingWalkthroughProps {
  visible: boolean;
  onDismiss: () => void;
  onOpenHelp: () => void;
}

const WORKFLOW_STEPS = [
  "1. Upload Book",
  "2. Run OCR",
  "3. Review Text",
  "4. Correct Mistakes",
  "5. Build Reference Knowledge",
  "6. Approve Pages",
  "7. Export",
];

export function OnboardingWalkthrough({
  visible,
  onDismiss,
  onOpenHelp,
}: OnboardingWalkthroughProps) {
  if (!visible) return null;

  return (
    <section className="onboarding-banner" aria-label="First-time workflow walkthrough">
      <div style={{ display: "flex", flexDirection: "column", gap: "0.4rem" }}>
        <strong style={{ fontSize: "0.9rem" }}>
          Welcome to Telugu Digitizer Studio — Your 7-Step Proofreading Workflow
        </strong>
        <div className="onboarding-steps-row">
          {WORKFLOW_STEPS.map((label, idx) => (
            <span key={label} style={{ display: "inline-flex", alignItems: "center", gap: "0.3rem" }}>
              <span className="onboarding-step-chip">{label}</span>
              {idx < WORKFLOW_STEPS.length - 1 && <span aria-hidden="true">→</span>}
            </span>
          ))}
        </div>
      </div>
      <div className="badge-row">
        <button type="button" className="btn-compact" onClick={onOpenHelp}>
          Open Full Guide
        </button>
        <button type="button" className="primary btn-compact" onClick={onDismiss}>
          Got It
        </button>
      </div>
    </section>
  );
}
