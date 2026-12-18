import { useState, useEffect } from "react";

const API_BASE = (import.meta.env.VITE_API_BASE_URL || "").replace(/\/$/, "");

async function apiFetch(path, options = {}, token = null) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (token) headers.Authorization = `Bearer ${token}`;
  const res = await fetch(`${API_BASE}${path}`, { ...options, headers });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
  return data;
}

function TierBadge({ tier }) {
  const map = {
    "Strong Match": "bg-emerald-100 text-emerald-800 border-emerald-200",
    "Good Fit": "bg-blue-100 text-blue-800 border-blue-200",
    Potential: "bg-amber-100 text-amber-800 border-amber-200",
    "Needs Review": "bg-rose-100 text-rose-800 border-rose-200",
  };
  return (
    <span className={`px-2.5 py-0.5 rounded-full text-xs font-semibold border ${map[tier] || "bg-slate-100 text-slate-700"}`}>
      {tier}
    </span>
  );
}

export default function App() {
  const [token, setToken] = useState(() => localStorage.getItem("rr_jwt") || "");
  const [user, setUser] = useState(null);
  const [authMode, setAuthMode] = useState("login");
  const [authForm, setAuthForm] = useState({ full_name: "", email: "", password: "" });
  const [authError, setAuthError] = useState("");
  const [authBusy, setAuthBusy] = useState(false);

  const [rolesAvailable, setRolesAvailable] = useState(["Full-Stack Cloud Developer"]);
  const [skillCatalog, setSkillCatalog] = useState([]);
  const [targetRole, setTargetRole] = useState("Full-Stack Cloud Developer");
  const [candidates, setCandidates] = useState([]);
  const [totalCount, setTotalCount] = useState(0);
  const [history, setHistory] = useState([]);
  const [activeTab, setActiveTab] = useState("dashboard");

  const [filters, setFilters] = useState({ q: "", skill: "", tier: "", min_score: "" });
  const [uploadLogs, setUploadLogs] = useState([]);
  const [uploading, setUploading] = useState(false);
  const [banner, setBanner] = useState(null);

  const [chatInput, setChatInput] = useState("");
  const [chatMessages, setChatMessages] = useState([
    {
      role: "assistant",
      text: "Hi! Ask me to filter or rank candidates — e.g. 'Top 3 candidates', 'Who knows Python and AWS?', or 'Summary'.",
    },
  ]);
  const [chatBusy, setChatBusy] = useState(false);

  useEffect(() => {
    if (!token) return;
    apiFetch("/api/me", {}, token)
      .then((data) => {
        setUser(data.user);
        setRolesAvailable(data.roles_available || []);
        setSkillCatalog(data.skill_catalog || []);
        loadCandidates(token, filters);
      })
      .catch(() => {
        localStorage.removeItem("rr_jwt");
        setToken("");
        setUser(null);
      });
  }, [token]);

  async function loadCandidates(jwtToken = token, activeFilters = filters) {
    const params = new URLSearchParams();
    if (activeFilters.q) params.set("q", activeFilters.q);
    if (activeFilters.skill) params.set("skill", activeFilters.skill);
    if (activeFilters.tier) params.set("tier", activeFilters.tier);
    if (activeFilters.min_score) params.set("min_score", activeFilters.min_score);
    try {
      const data = await apiFetch(`/api/candidates?${params.toString()}`, {}, jwtToken);
      setCandidates(data.candidates || []);
      setTotalCount(data.total_count || 0);
      setHistory(data.history || []);
    } catch (err) {
      setBanner({ type: "error", text: err.message });
    }
  }

  async function handleAuthSubmit(e) {
    e.preventDefault();
    setAuthError("");
    setAuthBusy(true);
    try {
      const endpoint = authMode === "register" ? "/api/register" : "/api/login";
      const data = await apiFetch(endpoint, { method: "POST", body: JSON.stringify(authForm) });
      localStorage.setItem("rr_jwt", data.token);
      setToken(data.token);
      setUser(data.user);
    } catch (err) {
      setAuthError(err.message);
    } finally {
      setAuthBusy(false);
    }
  }

  function handleLogout() {
    localStorage.removeItem("rr_jwt");
    setToken("");
    setUser(null);
    setCandidates([]);
    setHistory([]);
  }

  async function handleFileUpload(e) {
    const files = Array.from(e.target.files || []);
    if (!files.length) return;
    setUploading(true);
    setBanner(null);
    const logs = [];

    for (const file of files) {
      try {
        logs.push(`1/3 Requesting S3 pre-signed URL for ${file.name}...`);
        setUploadLogs([...logs]);
        const presign = await apiFetch(
          "/api/presign-upload",
          {
            method: "POST",
            body: JSON.stringify({
              filename: file.name,
              content_type: file.type,
              size_bytes: file.size,
            }),
          },
          token
        );

        logs.push(`2/3 Uploading ${file.name} directly to Amazon S3...`);
        setUploadLogs([...logs]);
        const s3Res = await fetch(presign.upload_url, {
          method: "PUT",
          headers: { "Content-Type": presign.content_type },
          body: file,
        });
        if (!s3Res.ok) throw new Error(`S3 pre-signed upload failed (${s3Res.status}). Check S3 CORS settings.`);

        logs.push(`3/3 Triggering Lambda resume parser & ranking for ${file.name}...`);
        setUploadLogs([...logs]);
        const processed = await apiFetch(
          "/api/process-resume",
          {
            method: "POST",
            body: JSON.stringify({
              candidate_id: presign.candidate_id,
              s3_key: presign.s3_key,
              original_filename: presign.original_filename,
              target_role: targetRole,
            }),
          },
          token
        );

        const cand = processed.candidate;
        logs.push(`Done: ${cand.candidate_name} scored ${cand.overall_rank_score}/100 (${cand.recommendation_tier})`);
        setUploadLogs([...logs]);
      } catch (err) {
        logs.push(`Error (${file.name}): ${err.message}`);
        setUploadLogs([...logs]);
      }
    }

    setUploading(false);
    e.target.value = "";
    await loadCandidates(token, filters);
  }

  async function handleDelete(candidateId) {
    if (!confirm("Delete this candidate and S3 resume file?")) return;
    try {
      await apiFetch(`/api/candidates/${candidateId}`, { method: "DELETE" }, token);
      setBanner({ type: "success", text: "Candidate removed from DynamoDB and S3." });
      loadCandidates(token, filters);
    } catch (err) {
      setBanner({ type: "error", text: err.message });
    }
  }

  async function handleDownload(candidateId) {
    try {
      const data = await apiFetch(`/api/candidates/${candidateId}/download`, {}, token);
      window.open(data.download_url, "_blank", "noopener,noreferrer");
    } catch (err) {
      setBanner({ type: "error", text: err.message });
    }
  }

  async function sendChat(questionText) {
    const q = (questionText ?? chatInput).trim();
    if (!q || chatBusy) return;
    setChatInput("");
    setChatMessages((prev) => [...prev, { role: "user", text: q }]);
    setChatBusy(true);
    try {
      const data = await apiFetch("/api/chatbot", { method: "POST", body: JSON.stringify({ question: q }) }, token);
      setChatMessages((prev) => [...prev, { role: "assistant", text: data.reply }]);
    } catch (err) {
      setChatMessages((prev) => [...prev, { role: "assistant", text: `Error: ${err.message}` }]);
    } finally {
      setChatBusy(false);
    }
  }

  if (!token || !user) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-gradient-to-br from-slate-900 via-indigo-950 to-slate-900 px-4">
        <div className="w-full max-w-md bg-white rounded-2xl shadow-xl p-7 border border-slate-200">
          <div className="flex items-center justify-between mb-4">
            <div>
              <span className="text-xs font-bold uppercase tracking-wider text-indigo-600">AWS Serverless + S3 Pre-Signed</span>
              <h1 className="text-2xl font-bold text-slate-900 mt-1">ResumeRankingAI</h1>
            </div>
            <span className="px-2.5 py-1 text-xs font-semibold rounded-full bg-indigo-50 text-indigo-700 border border-indigo-200">
              JWT + bcrypt
            </span>
          </div>
          <div className="grid grid-cols-2 gap-2 bg-slate-100 p-1 rounded-lg mb-5">
            <button
              type="button"
              onClick={() => { setAuthMode("login"); setAuthError(""); }}
              className={`py-2 text-sm font-semibold rounded-md ${authMode === "login" ? "bg-white shadow text-slate-900" : "text-slate-600"}`}
            >
              Sign In
            </button>
            <button
              type="button"
              onClick={() => { setAuthMode("register"); setAuthError(""); }}
              className={`py-2 text-sm font-semibold rounded-md ${authMode === "register" ? "bg-white shadow text-slate-900" : "text-slate-600"}`}
            >
              Register
            </button>
          </div>
          {authError && <div className="mb-4 p-3 rounded-lg bg-rose-50 border border-rose-200 text-rose-700 text-sm">{authError}</div>}
          <form onSubmit={handleAuthSubmit} className="space-y-4">
            {authMode === "register" && (
              <div>
                <label className="block text-sm font-semibold text-slate-700 mb-1">Full Name</label>
                <input
                  type="text"
                  required
                  value={authForm.full_name}
                  onChange={(e) => setAuthForm({ ...authForm, full_name: e.target.value })}
                  className="w-full px-3 py-2 border border-slate-300 rounded-lg text-sm"
                  placeholder="Jordan Patel"
                />
              </div>
            )}
            <div>
              <label className="block text-sm font-semibold text-slate-700 mb-1">Email Address</label>
              <input
                type="email"
                required
                value={authForm.email}
                onChange={(e) => setAuthForm({ ...authForm, email: e.target.value })}
                className="w-full px-3 py-2 border border-slate-300 rounded-lg text-sm"
                placeholder="recruiter@example.com"
              />
            </div>
            <div>
              <label className="block text-sm font-semibold text-slate-700 mb-1">Password (8+ chars)</label>
              <input
                type="password"
                required
                minLength={8}
                value={authForm.password}
                onChange={(e) => setAuthForm({ ...authForm, password: e.target.value })}
                className="w-full px-3 py-2 border border-slate-300 rounded-lg text-sm"
                placeholder="••••••••"
              />
            </div>
            <button type="submit" disabled={authBusy} className="w-full py-2.5 bg-indigo-600 hover:bg-indigo-700 text-white font-semibold rounded-lg text-sm">
              {authBusy ? "Authenticating..." : authMode === "register" ? "Create Account" : "Sign In with JWT"}
            </button>
          </form>
        </div>
      </div>
    );
  }

  const avgScore = candidates.length
    ? (candidates.reduce((sum, c) => sum + Number(c.overall_rank_score || 0), 0) / candidates.length).toFixed(1)
    : 0;
  const strongMatches = candidates.filter((c) => Number(c.overall_rank_score || 0) >= 80).length;

  return (
    <div className="min-h-screen flex flex-col">
      <header className="bg-slate-900 text-white border-b border-slate-800 px-6 py-3.5">
        <div className="max-w-7xl mx-auto flex flex-wrap items-center justify-between gap-4">
          <div className="flex items-center gap-3">
            <span className="font-bold text-lg">ResumeRankingAI</span>
            <span className="text-xs px-2 py-0.5 rounded bg-indigo-600 font-semibold">Vite + React + S3 Pre-Signed</span>
          </div>
          <div className="flex items-center gap-3">
            <button onClick={() => setActiveTab("dashboard")} className={`px-3 py-1.5 rounded-lg text-sm font-medium ${activeTab === "dashboard" ? "bg-slate-800 text-white" : "text-slate-300"}`}>
              Ranked Candidates
            </button>
            <button onClick={() => setActiveTab("history")} className={`px-3 py-1.5 rounded-lg text-sm font-medium ${activeTab === "history" ? "bg-slate-800 text-white" : "text-slate-300"}`}>
              Upload History ({history.length})
            </button>
            <span className="text-xs px-2.5 py-1 rounded-full bg-slate-800 border border-slate-700 text-indigo-300">
              {user.full_name} ({user.role})
            </span>
            <button onClick={handleLogout} className="px-3 py-1.5 rounded-lg text-xs font-semibold bg-white text-slate-900">
              Log out
            </button>
          </div>
        </div>
      </header>

      <main className="max-w-7xl w-full mx-auto px-4 sm:px-6 py-6 flex-1 space-y-6">
        {banner && (
          <div className={`p-3.5 rounded-xl border text-sm flex justify-between ${banner.type === "error" ? "bg-rose-50 border-rose-200 text-rose-800" : "bg-emerald-50 border-emerald-200 text-emerald-800"}`}>
            <span>{banner.text}</span>
            <button onClick={() => setBanner(null)} className="font-bold ml-4">&times;</button>
          </div>
        )}

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
          <div className="lg:col-span-2 bg-white rounded-2xl border border-slate-200 shadow-sm p-5">
            <h2 className="font-bold text-base text-slate-900">Direct-to-S3 Pre-Signed Resume Upload</h2>
            <p className="text-xs text-slate-500 mb-3">Select one or multiple PDF, DOCX, or TXT resumes; browser uploads directly to S3, then Lambda extracts &amp; ranks.</p>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 mb-3">
              <div>
                <label className="block text-xs font-semibold text-slate-600 mb-1">Target Role Benchmark</label>
                <select value={targetRole} onChange={(e) => setTargetRole(e.target.value)} className="w-full px-3 py-2 border border-slate-300 rounded-lg text-sm bg-white">
                  {rolesAvailable.map((r) => <option key={r} value={r}>{r}</option>)}
                </select>
              </div>
              <div>
                <label className="block text-xs font-semibold text-slate-600 mb-1">Choose Resume File(s)</label>
                <input type="file" multiple accept=".pdf,.docx,.txt" disabled={uploading} onChange={handleFileUpload} className="w-full text-sm border border-dashed border-slate-300 rounded-lg p-1" />
              </div>
            </div>
            {uploadLogs.length > 0 && (
              <div className="bg-slate-900 text-slate-100 rounded-xl p-3 text-xs font-mono space-y-1 max-h-36 overflow-y-auto">
                {uploadLogs.map((ln, idx) => <div key={idx}>{ln}</div>)}
              </div>
            )}
          </div>

          <div className="grid grid-cols-3 lg:grid-cols-1 gap-3">
            <div className="bg-white rounded-2xl border border-slate-200 p-4 shadow-sm">
              <div className="text-xs font-semibold uppercase text-slate-500">Ranked Candidates</div>
              <div className="text-2xl font-bold text-slate-900 mt-1">{totalCount}</div>
            </div>
            <div className="bg-white rounded-2xl border border-slate-200 p-4 shadow-sm">
              <div className="text-xs font-semibold uppercase text-slate-500">Avg Rank Score</div>
              <div className="text-2xl font-bold text-indigo-600 mt-1">{avgScore}/100</div>
            </div>
            <div className="bg-white rounded-2xl border border-slate-200 p-4 shadow-sm">
              <div className="text-xs font-semibold uppercase text-slate-500">Strong Matches (&ge;80)</div>
              <div className="text-2xl font-bold text-emerald-600 mt-1">{strongMatches}</div>
            </div>
          </div>
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-6 items-start">
          <div className="lg:col-span-2 space-y-4">
            {activeTab === "dashboard" ? (
              <>
                <div className="bg-white rounded-2xl border border-slate-200 shadow-sm p-4 grid grid-cols-1 sm:grid-cols-4 gap-3">
                  <input type="text" placeholder="Search name, email, skill..." value={filters.q} onChange={(e) => setFilters({ ...filters, q: e.target.value })} className="px-3 py-2 border border-slate-300 rounded-lg text-sm" />
                  <select value={filters.skill} onChange={(e) => setFilters({ ...filters, skill: e.target.value })} className="px-3 py-2 border border-slate-300 rounded-lg text-sm bg-white">
                    <option value="">All Skills</option>
                    {skillCatalog.map((sk) => <option key={sk} value={sk}>{sk}</option>)}
                  </select>
                  <select value={filters.tier} onChange={(e) => setFilters({ ...filters, tier: e.target.value })} className="px-3 py-2 border border-slate-300 rounded-lg text-sm bg-white">
                    <option value="">All Tiers</option>
                    <option value="Strong Match">Strong Match</option>
                    <option value="Good Fit">Good Fit</option>
                    <option value="Potential">Potential</option>
                    <option value="Needs Review">Needs Review</option>
                  </select>
                  <div className="flex gap-2">
                    <input type="number" min="0" max="100" placeholder="Min Score" value={filters.min_score} onChange={(e) => setFilters({ ...filters, min_score: e.target.value })} className="w-full px-3 py-2 border border-slate-300 rounded-lg text-sm" />
                    <button onClick={() => loadCandidates(token, filters)} className="px-4 py-2 bg-indigo-600 text-white text-sm font-semibold rounded-lg">Filter</button>
                  </div>
                </div>

                {candidates.map((c, index) => (
                  <div key={c.candidate_id} className="bg-white rounded-2xl border border-slate-200 shadow-sm p-5">
                    <div className="flex justify-between items-start gap-3">
                      <div>
                        <div className="flex items-center gap-2 flex-wrap">
                          <span className="text-xs font-bold px-2 py-0.5 rounded bg-slate-100">#{index + 1}</span>
                          <h3 className="font-bold text-lg">{c.candidate_name}</h3>
                          <TierBadge tier={c.recommendation_tier} />
                        </div>
                        <p className="text-xs text-slate-500 mt-0.5">{c.candidate_email} &middot; {c.candidate_phone} &middot; Target: <strong>{c.target_role}</strong></p>
                      </div>
                      <div className="text-2xl font-extrabold text-indigo-600">{c.overall_rank_score}/100</div>
                    </div>
                    <p className="text-sm text-slate-700 mt-3">{c.ai_summary}</p>
                    <div className="flex flex-wrap gap-1.5 mt-3">
                      {(c.skills || []).map((sk) => (
                        <span key={sk} className="px-2 py-0.5 rounded-full text-xs font-medium bg-indigo-50 text-indigo-700">{sk}</span>
                      ))}
                    </div>
                    <div className="flex justify-between items-center mt-4 pt-3 border-t border-slate-100 text-xs text-slate-500">
                      <span>{c.original_filename} ({c.file_type})</span>
                      <div className="flex gap-2">
                        <button onClick={() => handleDownload(c.candidate_id)} className="px-3 py-1 rounded-lg bg-teal-600 text-white font-semibold">S3 Download</button>
                        <button onClick={() => handleDelete(c.candidate_id)} className="px-3 py-1 rounded-lg bg-rose-600 text-white font-semibold">Delete</button>
                      </div>
                    </div>
                  </div>
                ))}
              </>
            ) : (
              <div className="bg-white rounded-2xl border border-slate-200 shadow-sm overflow-x-auto">
                <table className="w-full text-left text-sm">
                  <thead className="bg-slate-50 text-xs uppercase text-slate-500 border-b">
                    <tr><th className="px-4 py-3">File</th><th className="px-4 py-3">Status</th><th className="px-4 py-3">Score</th><th className="px-4 py-3">Detail</th></tr>
                  </thead>
                  <tbody className="divide-y">
                    {history.map((h, i) => (
                      <tr key={i}>
                        <td className="px-4 py-3 font-medium">{h.original_filename}</td>
                        <td className="px-4 py-3">{h.status}</td>
                        <td className="px-4 py-3">{h.overall_rank_score ?? "-"}</td>
                        <td className="px-4 py-3 text-xs text-slate-600">{h.detail}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <aside className="bg-white rounded-2xl border border-slate-200 shadow-sm flex flex-col h-[560px]">
            <div className="px-4 py-3 border-b bg-slate-900 text-white rounded-t-2xl">
              <h2 className="font-bold text-sm">Candidate Filtering Chatbot</h2>
            </div>
            <div className="px-3 py-2 border-b flex flex-wrap gap-1.5 bg-slate-50">
              {["Top 3 candidates", "Who knows Python and AWS?", "Summary", "Missing skills"].map((chip) => (
                <button key={chip} onClick={() => sendChat(chip)} className="text-[11px] px-2.5 py-1 rounded-full bg-white border border-slate-200">{chip}</button>
              ))}
            </div>
            <div className="flex-1 overflow-y-auto p-3 space-y-3 text-sm">
              {chatMessages.map((m, idx) => (
                <div key={idx} className={`flex ${m.role === "user" ? "justify-end" : "justify-start"}`}>
                  <div className={`max-w-[90%] rounded-xl px-3.5 py-2.5 whitespace-pre-line ${m.role === "user" ? "bg-indigo-600 text-white" : "bg-slate-100 text-slate-800"}`}>
                    {m.text}
                  </div>
                </div>
              ))}
            </div>
            <form onSubmit={(e) => { e.preventDefault(); sendChat(); }} className="p-3 border-t flex gap-2">
              <input type="text" value={chatInput} onChange={(e) => setChatInput(e.target.value)} placeholder="Ask about skills or scores..." className="flex-1 px-3 py-2 border border-slate-300 rounded-lg text-sm" />
              <button type="submit" disabled={chatBusy} className="px-4 py-2 bg-indigo-600 text-white text-sm font-semibold rounded-lg">Ask</button>
            </form>
          </aside>
        </div>
      </main>
    </div>
  );
}
