// app/app.js — shared API layer. Backend stays untouched; we map here.

const BASE = ""; // same origin
const ms = (t) =>
    typeof t === "number" && t < 1e12 ? Math.round(t * 1000) : t;

// cloud.py stores kind as "serious fall" / "normal fall" / "false alarm"
const KIND = {
    "serious fall": "serious",
    "normal fall": "normal",
    "false alarm": "false",
};
const TYPE = { serious: "serious", normal: "normal", false: "false" }; // alias

async function jget(path) {
    const r = await fetch(BASE + path, {
        headers: { accept: "application/json" },
    });
    if (!r.ok) throw new Error(path + " → " + r.status);
    return r.json();
}

// ---- mappers (the whole point of this file) ----

function mapPatient(p) {
    return {
        id: p.id,
        name: p.name,
        age: p.age,
        livesAlone: p.lives_alone,
        nurseId: p.nurse_id,
        nurseName: p.nurse, // "nurse" → "nurseName"
        // per-patient aggregates (present in /patients, absent in /api/nurse)
        serious: p.serious ?? 0,
        normal: p.normal ?? 0,
        falseAlarms: p.false ?? 0,
        lastTs: p.last_ts ? ms(p.last_ts) : 0,
    };
}

// /api/nurse/{nid}.patients → includes nurse_id/nurse; same shape otherwise
function mapNursePatient(p) {
    return mapPatient(p);
}

// /api/nurse/{nid}.recent[] → event VM
function mapEvent(e) {
    return {
        id: e.event_id,
        patientId: e.patient_id,
        patientName: e.patient_name,
        time: ms(e.ts),
        type: KIND[e.kind] || e.kind,
        action: e.outcome || "",
        severity: e.severity, // "high" | "medium"
    };
}

// /api/nurse/{nid}.open[] + recent lookup → alert VM
// open entries only carry: {event_id, patient_id, state, patient_name}
// we enrich from `recent` (matching event_id) for severity/time/outcome.
function mapAlerts(open, recent, allPatients) {
    const byId = new Map(allPatients.map((p) => [String(p.id), p]));
    const recentById = new Map(recent.map((r) => [r.event_id, r]));
    return (open || []).map((o) => {
        const r = recentById.get(o.event_id) || {};
        const pt = byId.get(String(o.patient_id));
        const state = o.state; // "awaiting_reply" | "awaiting_approval"
        const sev = (r.severity || "medium").toLowerCase();
        const level =
            sev === "high" ? "high" : sev === "medium" ? "medium" : "low";
        return {
            id: o.event_id, // event_id → id
            patientId: o.patient_id,
            patientName: o.patient_name || (pt && pt.name) || "",
            severity: {
                label:
                    level === "high"
                        ? "High severity"
                        : level === "medium"
                          ? "Medium severity"
                          : "Low severity",
                level,
            },
            time: r.ts ? ms(r.ts) : Date.now(),
            decision:
                r.outcome ||
                (state === "awaiting_reply"
                    ? "waiting for patient"
                    : "needs approval"),
            reason: r.outcome || "",
            // awaiting_approval → "pending"; else "none". "approved" is set locally after POST /approve.
            approval: state === "awaiting_approval" ? "pending" : "none",
            active: true,
            _state: state, // internal — do not touch
        };
    });
}

// /stats/{pid} → patient VM + stats VM + history VM
function mapStatsResponse(pid, resp) {
    const p = resp.patient;
    return {
        patient: {
            id: p.id,
            name: p.name,
            age: p.age,
            nurseId: p.nurse_id, // → nurseId
            nurseName: p.nurse, // → nurseName
        },
        windows: resp.windows, // {"7":{serious_falls,...},"30":{...}}
        recent: resp.recent || [],
    };
}

// stats window → VM (per days)
function statsVM(resp, days) {
    const w = (resp.windows || {})[String(days)] || {};
    return {
        serious: w.serious_falls ?? 0,
        normal: w.normal_falls ?? 0,
        falseAlarms: w.false_alarms ?? 0,
        // no daily[] from backend → patient.html's fromHistory() builds the chart.
        daily: undefined,
    };
}

// history rows → event VM (also feeds fromHistory chart fallback)
function historyVM(rows) {
    return (rows || []).map((r) => ({
        time: ms(r.ts),
        type: KIND[r.kind] || r.kind,
        action: r.outcome || "",
    }));
}

// patients list → patients.html VM
// alertActive + seriousFalls7d don't exist in /patients (only 30-day counts).
// We compute alertActive client-side from a second call per nurse, and
// repurpose "serious" (30-day) — the UI label already says "last 7 days",
// so we relabel it in the DOM after mapping. See patients.html patch.
function patientsListVM(rows) {
    return (rows || []).map((p) => ({
        ...mapPatient(p),
        alertActive: null, // filled by patients.html live poll
        seriousFalls7d: p.serious ?? 0, // NOTE: 30-day count; relabel in UI
    }));
}

// nurses list → nurses.html VM
// /api/nurses has "patients" (count) but NO alertCount.
// We compute alertCount client-side by hitting /api/nurse/{id} for each.
function nursesListVM(rows) {
    return (rows || []).map((n) => ({
        id: n.id,
        name: n.name,
        patientCount: n.patients, // "patients" → "patientCount"
        alertCount: null, // filled by nurses.html live poll
        serious: n.serious,
        normal: n.normal,
        falseAlarms: n.false,
    }));
}

async function fetchOpenAlertsPerNurse() {
    // GET /api/nurses then GET /api/nurse/{id} → count of open[]
    const nurses = await jget("/api/nurses");
    const out = await Promise.all(
        nurses.map(async (n) => {
            const d = await jget("/api/nurse/" + encodeURIComponent(n.id));
            return { id: n.id, alertCount: (d.open || []).length };
        }),
    );
    return out;
}

// One pass over every nurse: how many open alerts each has, and which patients have one.
async function fetchOpenAlerts() {
    const nurses = await jget("/api/nurses");
    const ds = await Promise.all(
        nurses.map((n) => jget("/api/nurse/" + encodeURIComponent(n.id))),
    );
    const counts = {},
        patients = new Set();
    ds.forEach((d, i) => {
        counts[nurses[i].id] = (d.open || []).length;
        (d.open || []).forEach((o) => patients.add(String(o.patient_id)));
    });
    return { counts, patients };
}

// /api/nurse only knows the DB outcome. The agent's real action + reason live in /decisions.
async function enrichAlerts(alerts) {
    if (!alerts.length) return alerts;
    try {
        const rows = await jget("/decisions?n=300"); // newest first
        const last = new Map();
        for (const r of rows) {
            if (!r.event_id || r.action === "notification") continue;
            if (!last.has(r.event_id)) last.set(r.event_id, r);
        }
        return alerts.map((a) => {
            const r = last.get(a.id);
            if (!r) return a;
            const label =
                r.action === "escalate" && r.status === "pending_approval"
                    ? "escalate (waiting for nurse approval)"
                    : String(r.action).replace(/_/g, " ");
            return { ...a, decision: label, reason: r.reason || a.reason };
        });
    } catch (e) {
        return alerts;
    }
}

// expose for pages
window.AegisAPI = {
    jget,
    ms,
    mapPatient,
    mapNursePatient,
    mapEvent,
    mapAlerts,
    mapStatsResponse,
    statsVM,
    historyVM,
    patientsListVM,
    nursesListVM,
    fetchOpenAlertsPerNurse,
    fetchOpenAlerts,
    enrichAlerts,
    KIND,
    TYPE,
};
