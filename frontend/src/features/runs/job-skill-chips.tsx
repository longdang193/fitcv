import { extractJobSkillsDisplay } from "./api";

export function JobSkillChips({ item }: { item: unknown }) {
  const { values, source } = extractJobSkillsDisplay(item);
  if (!values.length) return <span style={{ color: "var(--muted)", fontSize: 12 }}>-</span>;
  const label = source === "required_skills" ? "Required" : source === "tech_stack" ? "Technologies mentioned" : source === "preferred_skills" ? "Preferred" : "Skills (unclassified)";
  const extra = values.length - 5;
  return (
    <div title={values.join(", ")}>
      <div style={{ color: "var(--muted)", fontSize: 12, marginBottom: 4 }}>{label}</div>
      <div className="skill-list">
        {values.slice(0, 5).map((value, idx) => <span key={idx} className="skill-chip">{value}</span>)}
        {extra > 0 && <span className="skill-chip">+{extra} more</span>}
      </div>
    </div>
  );
}
