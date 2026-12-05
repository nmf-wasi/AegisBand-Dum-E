const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const J = (u, o) => fetch(u, o).then(r => r.json());
const T = t => new Date(t * 1000).toLocaleString();
const KC = {"serious fall":"k-serious", "normal fall":"k-normal", "false alarm":"k-false"};
const OC = o => /OK|approved/.test(o) ? "k-ok" : /nurse/.test(o) ? "k-nurse" : "";
const kb = k => `<span class="b ${KC[k] || ""}">${esc(k)}</span>`;
const ob = o => `<span class="b ${OC(o)}">${esc(o)}</span>`;
const rows = (ev, who) => `<table><tr><th>Time</th>${who ? "<th>Patient</th>" : ""}<th>Type</th><th>Severity</th><th>Outcome</th></tr>` +
  ev.map(e => `<tr><td>${T(e.ts)}${e.source === "seed" ? " <small>demo</small>" : ""}</td>${who ? `<td><a href="/patient/${esc(e.patient_id)}">#${esc(e.patient_id)} ${esc(e.patient_name)}</a></td>` : ""}<td>${kb(e.kind)}</td><td>${esc(e.severity)}</td><td>${ob(e.outcome)}</td></tr>`).join("") + "</table>";
document.body.insertAdjacentHTML("afterbegin", '<nav class="nav"><a href="/">AegisBand</a><a href="/demo">Demo</a><a href="/patient">Patients</a><a href="/nurse">Nurses</a></nav>');
