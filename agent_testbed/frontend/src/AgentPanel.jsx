import { useEffect, useState } from "react";
import { api } from "./api.js";

// Doctor tab: the agent's own data for one patient (temporary database).
// "Generate plan" assesses the patient and drafts a plan; the draft is
// reviewed here. The doctor has the final say: exercises and doses can be
// changed freely, and the safety grid only shows a small warning.

const KIND = { starter: "First plan", update: "Update to current plan" };
const SOURCE = { ai: "AI draft", rules: "Rules draft", doctor: "Doctor must write" };
const dose = (d) => (d ? `${d.sets} × ${d.amount}` : "—");
// How far back readings count for "Generate plan". Older readings can only make
// the plan stricter (an old BP counts only if high); lab results always count
// for 6 months.
const READING_DAYS = [
  [90, "last 90 days"],
  [180, "last 6 months"],
  [365, "last year"],
];

export default function AgentPanel({ patientId, doctor, doctors, version, onChanged }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [readingDays, setReadingDays] = useState(90);

  useEffect(() => {
    setError("");
    api("GET", `/patients/${patientId}/agent`)
      .then(setData)
      .catch((e) => setError(e.message));
  }, [patientId, version]);

  async function generate() {
    if (data?.pending && !window.confirm("A draft is already waiting. Replace it with a new one?")) return;
    setBusy(true);
    setError("");
    try {
      await api("POST", `/patients/${patientId}/assess`, { doctor_id: doctor.id, reading_days: readingDays });
      onChanged();
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }

  if (!data) return error ? <p className="error">{error}</p> : null;
  const doctorName = (id) => doctors.find((d) => d.id === id)?.name || "a doctor";
  const { plan, pending, assessment, open_case } = data;

  return (
    <>
      <div className="card row-between">
        <span className="small muted">{busy ? "Assessing the record and drafting… (about 20 s)" : "Exercise plan"}</span>
        <label className="small inline" title="Older readings can only make the plan stricter. Lab results always count for 6 months.">
          Readings from{" "}
          <select value={readingDays} onChange={(e) => setReadingDays(Number(e.target.value))} disabled={busy}>
            {READING_DAYS.map(([days, label]) => (
              <option key={days} value={days}>
                {label}
              </option>
            ))}
          </select>
        </label>
        <button className="primary" onClick={generate} disabled={busy}>
          {busy ? "Working…" : pending ? "Generate again" : "Generate plan"}
        </button>
      </div>
      {error && <p className="error small pad">{error}</p>}
      {open_case && <CaseCard c={open_case} doctor={doctor} onChanged={onChanged} />}
      {pending && (
        <ReviewCard key={pending.id} p={pending} patientId={patientId} assessment={assessment} doctor={doctor} onChanged={onChanged} />
      )}
      <div className="card">
        <h3>Current plan</h3>
        {plan ? (
          <>
            <div className="small muted">
              Approved by Dr. {doctorName(plan.doctor_id)} · {plan.given_on}
            </div>
            <p className="small pre">{plan.instructions}</p>
            {plan.exercises.map((e, i) => (
              <div key={i} className="small row-item">
                • {e.name}: {e.sets} × {e.amount} {e.unit}
                {e.days_per_week ? `, ${e.days_per_week >= 7 ? "every day" : `${e.days_per_week} days a week`}` : ""}{" "}
                {e.notes && <span className="muted">({e.notes})</span>}
              </div>
            ))}
          </>
        ) : (
          <div className="small muted">No approved plan yet.</div>
        )}
      </div>
    </>
  );
}

// The latest readings the reading rules tested, e.g. "BP 150/95 (2026-10-20) ·
// Hb 6 g/dL (2026-06-06, older reading) · none in the last 90 days for Sugar".
const READING = {
  bp: ["BP", (r) => `${r.sys}/${r.dia}`],
  sugar: ["Sugar", (r) => `${r.low === r.high ? r.high : `${r.low}–${r.high}`} mg/dL`],
  hb: ["Hb", (r) => `${r.value} g/dL`],
  spo2: ["SpO2", (r) => `${r.value}%`],
  pulse: ["Pulse", (r) => `${r.value}/min`],
  hba1c: ["HbA1c", (r) => `${r.value}%`],
  tsh: ["TSH", (r) => `${r.value} mIU/L`],
};
function readingsText(readings) {
  const known = Object.keys(READING).filter((k) => k in readings);
  const seen = known
    .filter((k) => readings[k])
    .map((k) => {
      const r = readings[k];
      // BP is the average of the latest readings since fix 03 (2026-11-20).
      const when = r.count > 1 ? `average of ${r.count} readings, ${r.from} to ${r.date}` : r.date;
      return `${READING[k][0]} ${READING[k][1](r)} (${when}${r.older ? ", older reading" : ""})`;
    });
  const window = (READING_DAYS.find(([d]) => d === readings.days) || READING_DAYS[0])[1];
  const extra = readings.days > 90 ? ` (older readings included by the doctor: ${window})` : "";
  const missing = known.filter((k) => !readings[k]);
  // Each reading has its own window (SpO2 30 days, Hb 180…); older assessments have one for all.
  const none = readings.windows
    ? missing.length && `none recent for ${missing.map((k) => `${READING[k][0]} (${readings.windows[k]} days)`).join(", ")}`
    : missing.length && `none in the ${window} for ${missing.map((k) => READING[k][0]).join(", ")}`;
  return [...seen, none].filter(Boolean).join(" · ") + extra;
}

const short = (text, n) => (text.length > n ? `${text.slice(0, n - 1)}…` : text);
const plainName = (name) => name.replace(/\s*\(.*?\)/g, "").trim() || name;
const RECENT_DAYS = 90; // a cross-out of a condition recorded this recently shows a small warning (fix 17 F)

// The latest date in a condition's evidence ("visit 2026-10-27, diagnosis: …").
function lastRecorded(assessment, code) {
  const c = (assessment?.conditions || []).find((x) => x.code === code);
  const days = (c?.evidence || []).flatMap((line) => String(line).match(/\d{4}-\d{2}-\d{2}/g) || []);
  return days.length ? days.sort().at(-1) : null;
}

// Fix 17 F (2026-12-01): one line per condition: what it leaves out, and a button to cross it
// out when it is no longer active (its exercises come back into the list, unless another
// condition still leaves them out) or to uncross it. Saved for the patient; it stays until
// uncrossed, or until a later visit records the condition again. A "doctor must write"
// condition is locked; what the readings leave out can't be crossed out (a new reading changes it).
function ConditionButtons({ buttons, assessment, onToggle, onMain }) {
  if (!buttons.conditions.length && !buttons.fixed.length) return null;
  const today = new Date();
  // Fix 19: the main condition(s). A change posts the whole new list; [] goes back to the record's.
  const mains = buttons.conditions.filter((c) => c.main).map((c) => c.code);
  return (
    <div className="small condition-buttons">
      <strong>Conditions for choosing exercises</strong>
      <ul>
        {buttons.conditions.map((c) => {
          const last = c.crossed ? lastRecorded(assessment, c.code) : null;
          const daysAgo = last ? Math.round((today - new Date(last)) / 86400000) : null;
          return (
            <li key={c.code}>
              {c.crossed ? <s>{plainName(c.name)}</s> : <strong>{plainName(c.name)}</strong>}
              {c.main && <span className="main-badge"> ★ Main</span>}{" "}
              {c.main ? (
                <button className="link small" onClick={() => onMain(mains.filter((m) => m !== c.code))}>
                  Not main
                </button>
              ) : c.can_be_main ? (
                <button className="link small" onClick={() => onMain([...mains, c.code])}>
                  Make main
                </button>
              ) : null}
              {" — "}
              {c.crossed
                ? `crossed out on ${c.crossed.at}: not used to choose exercises`
                : c.left_out.length
                  ? `left out: ${c.left_out.join(", ")}`
                  : "nothing left out"}{" "}
              {c.crossable ? (
                <button className="link small" onClick={() => onToggle(c.code, !c.crossed)}>
                  {c.crossed ? "Uncross" : "Cross out (no longer active)"}
                </button>
              ) : (
                <span className="muted">(a doctor must decide: can't be crossed out)</span>
              )}
              {c.crossed && daysAgo !== null && daysAgo <= RECENT_DAYS && (
                <div className="warning">⚠ Recorded {daysAgo} days ago ({last}).</div>
              )}
              {c.back && <div className="muted">{plainName(c.name)} {c.back}: crossed out no longer applies.</div>}
            </li>
          );
        })}
        {buttons.fixed.map((f, i) => (
          <li key={`fixed-${i}`} className="muted">
            {f.line} Left out: {f.left_out.join(", ")}. (A reading: can't be crossed out.)
          </li>
        ))}
      </ul>
    </div>
  );
}

// The dose as one plain row (fix 17 D, 2026-12-01), numbers still editable:
//   minutes / km (1 set only): [10] min a day · [5] days a week · up to 45 min
//   count:                     [2] rounds of [5] · [3] days a week · up to 3 × 12
//   seconds:                   [2] × hold [10] sec, each side · [3] days a week · up to 3 × 30 sec
// "up to" is the rules' limit (max_sets × max_amount): above it the doctor sees a warning.
function DoseRow({ e, info, update }) {
  const num = (k, value, min, max, int) => (
    <input type="number" min={min} max={max} step={int ? "1" : "any"} value={value}
           onChange={(ev) => update(k, (int ? parseInt(ev.target.value, 10) : parseFloat(ev.target.value)) || 0)} />
  );
  const sets = num("sets", e.sets, 1, undefined, true);
  const amount = num("amount", e.amount, 0, undefined, false);
  const days = num("days_per_week", e.days_per_week ?? info?.days_per_week ?? 3, 1, 7, true);
  const side = info?.per_side ? ", each side" : "";
  const single = info && info.max_sets === 1 && e.sets === 1; // walking, breathing: no "sets"
  const unit = e.unit === "count" ? "" : ` ${e.unit}`;
  const limit = !info ? null : single ? `up to ${info.max_amount}${unit}` : `up to ${info.max_sets} × ${info.max_amount}${unit}`;
  return (
    <div className="dose small">
      {single ? (
        <>{amount}<span>{e.unit} a day{side}</span></>
      ) : e.unit === "count" ? (
        <>{sets}<span>rounds of</span>{amount}<span>{side}</span></>
      ) : e.unit === "sec" ? (
        <>{sets}<span>× hold</span>{amount}<span>sec{side}</span></>
      ) : (
        <>{sets}<span>×</span>{amount}<span>{e.unit}{side}</span></>
      )}
      <span>·</span>
      {days}
      <span>days a week</span>
      {limit && <span className="muted">· {limit}</span>}
    </div>
  );
}

// A text of lines as a bulleted list (fix 17 B): one bullet per line, any leading "- " dropped.
function Bullets({ text }) {
  const lines = (text || "").split("\n").map((l) => l.replace(/^\s*-\s+/, "").trim()).filter(Boolean);
  return (
    <ul>
      {lines.map((l, i) =>
        // The AI rated the case severe (option B, 2026-12-01): a warning, never a stop, shown first and in bold.
        l.startsWith("AI suggests a doctor writes this plan") ? (
          <li key={i}>
            <strong>⚠ {l}</strong>
          </li>
        ) : (
          <li key={i}>{l}</li>
        )
      )}
    </ul>
  );
}

function AssessmentView({ a, crossed = {} }) {
  return (
    <div className="assessment">
      <div className="row-between">
        <strong className="small">Assessment</strong>
        <span className={`badge sev-${a.severity}`}>{a.severity}</span>
      </div>
      {a.ai_status === "failed" && (
        <div className="warning">
          ⚠ The AI check didn't run for this assessment: the rules' result is shown on its own. Generate the plan again to retry.
        </div>
      )}
      {a.problem && <p className="small">{a.problem}{a.body_area && <span className="muted"> · {a.body_area}</span>}</p>}
      {a.readings && Object.keys(a.readings).length > 0 && (
        <p className="small muted">Readings used for the plan: {readingsText(a.readings)}</p>
      )}
      {a.severe_reasons.length > 0 && (
        <ul className="small reasons">
          {a.severe_reasons.map((r, i) => (
            <li key={i}>{r}</li>
          ))}
        </ul>
      )}
      <details className="small">
        <summary>
          Conditions ({a.conditions.length}){a.concerns.length > 0 && ` · concerns (${a.concerns.length})`}
        </summary>
        {a.conditions.map((c) => (
          <div key={c.code} className="row-item">
            {crossed[c.code] ? <s>{c.name}</s> : <strong>{c.name}</strong>}{" "}
            <span className="muted">
              · {c.found_by}{c.complaint_only && " · from a complaint only"}
              {crossed[c.code] && ` · crossed out on ${crossed[c.code].at} (not used to choose exercises)`}
            </span>
            {c.evidence.map((e, i) => (
              <div key={i} className="muted evidence">{e}</div>
            ))}
          </div>
        ))}
        {a.concerns.map((c, i) => (
          <div key={i} className="row-item">⚠ {c}</div>
        ))}
        {a.missing.length > 0 && <div className="row-item muted">Missing: {a.missing.join("; ")}</div>}
      </details>
    </div>
  );
}

function ReviewCard({ p, patientId, assessment, doctor, onChanged }) {
  const [exercises, setExercises] = useState(p.exercises);
  const [instructions, setInstructions] = useState(p.instructions);
  const [catalog, setCatalog] = useState([]);
  const [warnings, setWarnings] = useState({});
  // Fix 17 F: the condition buttons; crossVersion refreshes the list and the warnings after a cross or uncross.
  const [buttons, setButtons] = useState({ conditions: [], fixed: [] });
  const [crossVersion, setCrossVersion] = useState(0);
  const [note, setNote] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    const params = new URLSearchParams({ conditions: p.conditions.join(","), patient_id: patientId });
    api("GET", `/exercises?${params}`)
      .then(setCatalog)
      .catch((e) => setError(e.message));
    api("GET", `/patients/${patientId}/conditions?${new URLSearchParams({ conditions: p.conditions.join(",") })}`)
      .then(setButtons)
      .catch((e) => setError(e.message));
  }, [p.conditions, patientId, crossVersion]);

  // Small warnings from the safety grid and the patient's BP reading, refreshed as the doctor edits. They never block.
  useEffect(() => {
    const valid = exercises.filter((e) => e.sets >= 1 && e.amount > 0);
    const t = setTimeout(() => {
      api("POST", "/plans/check", { conditions: p.conditions, exercises: valid.map(payload), patient_id: patientId })
        .then((out) => setWarnings(out.warnings))
        .catch(() => {});
    }, 300);
    return () => clearTimeout(t);
  }, [exercises, p.conditions, patientId, crossVersion]);

  async function toggleCross(code, crossed) {
    setError("");
    try {
      await api("POST", `/patients/${patientId}/crossed`, { doctor_id: doctor.id, code, crossed });
      setCrossVersion((v) => v + 1);
    } catch (e) {
      setError(e.message);
    }
  }

  // Fix 19: the doctor changes the main condition(s); used from the next "Generate again".
  async function chooseMain(codes) {
    setError("");
    try {
      await api("POST", `/patients/${patientId}/main`, { doctor_id: doctor.id, codes });
      setCrossVersion((v) => v + 1);
    } catch (e) {
      setError(e.message);
    }
  }

  const update = (i, field, value) => setExercises((xs) => xs.map((x, j) => (j === i ? { ...x, [field]: value } : x)));
  const remove = (i) => setExercises((xs) => xs.filter((_, j) => j !== i));
  function add(kind) {
    const e = catalog.find((c) => c.activity_type === kind);
    if (!e) return;
    const notes = e.verdict === "modify" ? e.notes : "";
    setExercises((xs) => [...xs, { activity_type: kind, name: e.name, unit: e.unit, sets: e.default_sets,
                                   amount: e.default_amount, notes, days_per_week: e.days_per_week }]);
  }

  async function act(path, body) {
    setError("");
    try {
      await api("POST", `/proposals/${p.id}/${path}`, { doctor_id: doctor.id, ...body });
      onChanged();
    } catch (e) {
      setError(e.message);
    }
  }

  const unused = catalog.filter((c) => !exercises.some((e) => e.activity_type === c.activity_type));
  // Fix 17 F: the exercises the patient can do first ("modify" with its change); the rest folded, a warning if added.
  const allowedToAdd = unused.filter((c) => c.verdict === "safe" || c.verdict === "modify");
  const otherToAdd = unused.filter((c) => c.verdict !== "safe" && c.verdict !== "modify");
  const verdictOf = (kind) => catalog.find((c) => c.activity_type === kind);
  return (
    <div className={`card notice ${p.source === "doctor" ? "priority" : "routine"}`}>
      <div className="row-between">
        <strong>Plan to review</strong>
        <span>
          <span className={`badge ${p.source === "doctor" ? "priority" : "routine"}`}>{SOURCE[p.source] || p.source}</span>{" "}
          <span className="badge">{KIND[p.kind] || p.kind}</span>
        </span>
      </div>
      {assessment && (
        <AssessmentView a={assessment}
                        crossed={Object.fromEntries(buttons.conditions.filter((c) => c.crossed).map((c) => [c.code, c.crossed]))} />
      )}
      {p.ask_first?.length > 0 && (
        // Fix 11 (2026-11-20): the same questions for every patient of a kind, a reminder (nothing to tick).
        <div className="small">
          <strong>Ask before approving</strong>
          <ul>
            {p.ask_first.map((q, i) => (
              <li key={i}>{q}</li>
            ))}
          </ul>
        </div>
      )}
      {p.source === "doctor" ? (
        <p className="small">No AI draft for this patient. Add exercises below and write the instructions.</p>
      ) : (
        // Fix 17 B (2026-12-01): the summary open, one bullet per line like "Ask before approving";
        // the full rule lines folded under "Details".
        <div className="small">
          <strong>Why this draft</strong>
          <Bullets text={p.reason} />
          {p.reason_details && (
            <details>
              <summary>Details</summary>
              <Bullets text={p.reason_details} />
            </details>
          )}
        </div>
      )}
      {p.changes.length > 0 && (
        <table className="small">
          <tbody>
            {p.changes.map((c, i) => (
              <tr key={i}>
                <td>{c.name}</td>
                <td>
                  {dose(c.from)} → {dose(c.to)}
                </td>
                <td className="muted">{c.note}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <div className="exercises">
        {exercises.map((e, i) => (
          <div key={e.activity_type} className="exercise">
            <div className="row-between">
              <strong className="small">{e.name}</strong>
              <button className="link danger small" onClick={() => remove(i)}>
                Remove
              </button>
            </div>
            <DoseRow e={e} info={verdictOf(e.activity_type)} update={(k, v) => update(i, k, v)} />
            {/* Fix 17 E (2026-12-01): no "How hard" on the doctor's card; the patient still sees it. */}
            {e.why && <div className="small muted why">Why: {e.why}</div>}
            <input className="small" value={e.notes} placeholder="Note for the patient (optional)"
                   onChange={(ev) => update(i, "notes", ev.target.value)} />
            {(warnings[e.activity_type] || []).map((w, j) => (
              <div key={j} className="warning">⚠ {w}</div>
            ))}
          </div>
        ))}
        {exercises.length === 0 && <div className="small muted">No exercises yet.</div>}
        {/* Fix 17 (2026-12-01): the weekly walking line is gone; "Dose" in "Why this draft" says it. */}
        <ConditionButtons buttons={buttons} assessment={assessment} onToggle={toggleCross} onMain={chooseMain} />
        <select className="small" value="" onChange={(ev) => add(ev.target.value)} disabled={!unused.length}>
          <option value="">+ Add an exercise…</option>
          {allowedToAdd.map((c) => (
            <option key={c.activity_type} value={c.activity_type}>
              {c.name}
              {c.verdict === "modify" && c.notes ? ` (${short(c.notes, 50)})` : ""}
            </option>
          ))}
          {otherToAdd.length > 0 && (
            <optgroup label="Other exercises (a warning if added)">
              {otherToAdd.map((c) => (
                <option key={c.activity_type} value={c.activity_type}>
                  {c.name} ({c.verdict})
                </option>
              ))}
            </optgroup>
          )}
        </select>
      </div>

      <label className="sub">
        Instructions for the patient
        <textarea rows={8} value={instructions} onChange={(e) => setInstructions(e.target.value)}
                  placeholder={p.source === "doctor" ? "Write the plan for the patient" : ""} />
      </label>
      {error && <p className="error small">{error}</p>}
      <div className="actions">
        <button className="primary" disabled={!instructions.trim()}
                onClick={() => act("approve", { instructions, exercises: exercises.map(payload), note: note || null })}>
          Approve
        </button>
        <input value={note} onChange={(e) => setNote(e.target.value)} placeholder="Note (required to reject)" />
        <button className="link danger" disabled={!note.trim()} onClick={() => act("reject", { note })}>
          Reject
        </button>
      </div>
    </div>
  );
}

const payload = (e) => ({ activity_type: e.activity_type, sets: e.sets, amount: e.amount, notes: e.notes || "",
                          ...(e.days_per_week ? { days_per_week: e.days_per_week } : {}) });
function CaseCard({ c, doctor, onChanged }) {
  const [note, setNote] = useState("");
  const [error, setError] = useState("");

  async function close() {
    setError("");
    try {
      await api("POST", `/cases/${c.id}/close`, { doctor_id: doctor.id, note: note || null });
      onChanged();
    } catch (e) {
      setError(e.message);
    }
  }

  return (
    <div className={`card notice ${c.urgency}`}>
      <div className="row-between">
        <strong>Open case</strong>
        <span className={`badge ${c.urgency}`}>{c.urgency}</span>
      </div>
      <div className="small">{c.reason}</div>
      <p className="small pre muted">{c.summary}</p>
      {error && <p className="error small">{error}</p>}
      <div className="actions">
        <input value={note} onChange={(e) => setNote(e.target.value)} placeholder="Note (optional)" />
        <button className="link" onClick={close}>
          Close case
        </button>
      </div>
    </div>
  );
}
