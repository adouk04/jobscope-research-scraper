import { useState, useEffect, useMemo, useCallback } from 'react'
import './styles.css'

const PAGE_SIZE = 20
const EMPTY_FILTERS = {
  gender: '', industry: '', career: '', location: '', job_type: '',
  verified: '', days: '', search: '',
}
const COMPACT_COLUMNS = [
  ['title', 'Job'], ['company', 'Company'], ['location', 'Location'],
  ['gender_preference', 'Preference'], ['salary', 'Salary'],
  ['posted_date', 'Posted'], ['category', 'Category'],
]
const SORTABLE_COLUMNS = new Set([
  'title', 'company', 'location', 'category', 'industry',
  'gender_preference', 'salary', 'career_level', 'job_type',
  'posted_date', 'first_seen_at', 'times_seen',
])

function initialQueryState() {
  const p = new URLSearchParams(window.location.search)
  return {
    category: p.get('category') || '',
    filters: Object.fromEntries(Object.keys(EMPTY_FILTERS).map(k => [k, p.get(k) || ''])),
    view: ['collection', 'users'].includes(p.get('view')) ? p.get('view') : 'research',
  }
}

function requestJson(url, options) {
  return fetch(url, options).then(async response => {
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`)
    return data
  })
}

// Local YYYY-MM-DD; export filenames carry the date the data was extracted.
function todayIso() {
  const d = new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

function friendlyDate(value) {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return new Intl.DateTimeFormat(undefined, { year: 'numeric', month: 'short', day: 'numeric' }).format(date)
}

export default function App() {
  const [auth, setAuth] = useState({ loading: true, authenticated: false, configured: true, user: null })

  const refreshAuth = useCallback(() => {
    requestJson('/api/auth/status')
      .then(data => setAuth({ loading: false, ...data }))
      .catch(() => setAuth({ loading: false, authenticated: false, configured: true, user: null }))
  }, [])

  useEffect(() => { refreshAuth() }, [refreshAuth])

  const logout = async () => {
    await requestJson('/api/auth/logout', { method: 'POST' })
    setAuth(current => ({ ...current, authenticated: false, user: null }))
  }

  if (auth.loading) return <div className="auth-shell"><div className="auth-loading"><div className="spinner-border text-primary" /><span>Loading JobScope…</span></div></div>
  if (!auth.authenticated) return <LoginPage configured={auth.configured} onLogin={refreshAuth} />
  return <Dashboard user={auth.user} onLogout={logout} hosted={!!auth.hosted} />
}

function LoginPage({ configured, onLogin }) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)

  const submit = async event => {
    event.preventDefault()
    setBusy(true); setError(null)
    try {
      await requestJson('/api/auth/login', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username, password }),
      })
      onLogin()
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  return <div className="auth-shell"><div className="auth-panel"><div className="auth-brand"><span>Pakistan JobScope</span><small>Protected research workspace</small></div><div className="auth-copy"><span className="eyebrow">Authorized access</span><h1>Welcome back</h1><p>Sign in to explore the employment research dataset.</p></div>{configured ? <form onSubmit={submit}><label><span>Username</span><input autoFocus autoComplete="username" value={username} onChange={e => setUsername(e.target.value)} required /></label><label><span>Password</span><input type="password" autoComplete="current-password" value={password} onChange={e => setPassword(e.target.value)} required /></label>{error && <div className="alert alert-danger py-2 small" role="alert">{error}</div>}<button className="btn btn-primary w-100" disabled={busy}>{busy ? 'Signing in…' : 'Sign in'}</button></form> : <div className="setup-notice"><strong>Access has not been configured.</strong><p>Create the first administrator from the project folder:</p><code>python scripts/create_dashboard_user.py --username admin --role admin</code></div>}<div className="auth-footnote">Access is limited to approved researchers. Activity controls are available only to administrators.</div></div></div>
}

function VerifiedBadge({ val }) {
  if (val === 'True' || val === true)
    return <span className="badge" style={{ background: '#d1e7dd', color: '#0a3622' }}>Verified</span>
  if (val === 'False' || val === false)
    return <span className="badge" style={{ background: '#f8d7da', color: '#842029' }}>Unverified</span>
  return <span className="badge bg-secondary">Unknown</span>
}

function GenderBadge({ val }) {
  const v = (val || '').toLowerCase()
  if (v === 'female')
    return <span className="badge" style={{ background: '#f8d7da', color: '#842029' }}>Female</span>
  if (v === 'male')
    return <span className="badge" style={{ background: '#cfe2ff', color: '#084298' }}>Male</span>
  if (v.includes('no'))
    return <span className="badge" style={{ background: '#d1e7dd', color: '#0a3622' }}>No Preference</span>
  if (!val || val === '')
    return <span className="badge bg-secondary">Unknown</span>
  return <span className="badge bg-secondary">{val}</span>
}

function StatCard({ label, value, color }) {
  return (
    <div className="col-6 col-lg-2">
      <div className="card border-0 shadow-sm h-100">
        <div className="card-body" style={{ padding: '14px 16px' }}>
          <div className={`fs-3 fw-bold text-${color}`}>{Number(value || 0).toLocaleString()}</div>
          <div className="small text-muted mt-1">{label}</div>
        </div>
      </div>
    </div>
  )
}

const VIEW_TITLES = { collection: 'Data collection', users: 'Users' }

function Dashboard({ user, onLogout, hosted }) {
  const initial = useMemo(initialQueryState, [])
  const [categories, setCategories]     = useState([])   // [{name, count}]
  const [totalJobs, setTotalJobs]       = useState(0)
  const [activeCategory, setActiveCategory] = useState(initial.category)
  const [view, setView] = useState(
    user?.role !== 'admin' || (hosted && initial.view === 'collection') ? 'research' : initial.view
  )
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const [categoryQuery, setCategoryQuery] = useState('')
  const [showAllCategories, setShowAllCategories] = useState(false)

  const [industryOptions, setIndustryOptions] = useState([])
  const [careerOptions, setCareerOptions]     = useState([])
  const [jobTypeOptions, setJobTypeOptions]   = useState([])

  const [filters, setFilters] = useState(initial.filters)
  const [searchInput, setSearchInput] = useState(initial.filters.search)
  const [sort, setSort]       = useState({ col: 'first_seen_at', dir: 'desc' })
  const [page, setPage]       = useState(0)

  const [stats, setStats]   = useState(null)
  const [jobs, setJobs]     = useState([])
  const [total, setTotal]   = useState(0)
  const [loading, setLoading] = useState(false)
  const [error, setError]   = useState(null)
  const [selectedJob, setSelectedJob] = useState(null)

  const [showExportModal, setShowExportModal] = useState(false)

  useEffect(() => {
    const t = setTimeout(() => {
      setFilters(f => ({ ...f, search: searchInput }))
      setPage(0)
    }, 400)
    return () => clearTimeout(t)
  }, [searchInput])

  useEffect(() => {
    requestJson('/api/categories')
      .then(d => {
        setCategories(d.categories || [])
        setTotalJobs(d.total || 0)
      })
      .catch(() => setError('Cannot reach the dashboard API. Check that the Flask server is running.'))

    requestJson('/api/options')
      .then(d => {
        setIndustryOptions(d.industries || [])
        setCareerOptions(d.career_levels || [])
        setJobTypeOptions(d.job_types || [])
      })
      .catch(() => {})
  }, [])

  const filterParams = useMemo(() => {
    const p = new URLSearchParams()
    if (activeCategory) p.set('category', activeCategory)
    Object.entries(filters).forEach(([key, value]) => {
      if (value) p.set(key, value)
    })
    return p
  }, [activeCategory, filters])

  useEffect(() => {
    const params = new URLSearchParams(filterParams)
    if (view === 'collection') params.set('view', view)
    window.history.replaceState(null, '', `${window.location.pathname}${params.size ? `?${params}` : ''}`)
  }, [filterParams, view])

  useEffect(() => {
    if (view !== 'research') return undefined
    setLoading(true)
    setError(null)
    const controller = new AbortController()

    const statsParams = new URLSearchParams(filterParams)
    const jobsParams  = new URLSearchParams(filterParams)
    jobsParams.set('page',      page)
    jobsParams.set('page_size', PAGE_SIZE)
    jobsParams.set('sort_col',  sort.col)
    jobsParams.set('sort_dir',  sort.dir)

    Promise.all([
      requestJson(`/api/stats?${statsParams}`, { signal: controller.signal }),
      requestJson(`/api/jobs?${jobsParams}`, { signal: controller.signal }),
    ])
      .then(([statsData, jobsData]) => {
        if (statsData.error) throw new Error(statsData.error)
        if (jobsData.error)  throw new Error(jobsData.error)
        setStats(statsData)
        setJobs(jobsData.data || [])
        setTotal(jobsData.total || 0)
        setLoading(false)
      })
      .catch(err => {
        if (err.name === 'AbortError') return
        setError(err.message || 'Failed to load data.')
        setLoading(false)
      })
    return () => controller.abort()
  }, [filterParams, sort, page, view])

  // ── Handlers ──────────────────────────────────────────────────────────────
  const setFilter = useCallback((key, val) => {
    if (key === 'search') {
      setSearchInput(val)
    } else {
      setFilters(f => ({ ...f, [key]: val }))
      setPage(0)
    }
  }, [])

  const selectCategory = useCallback((name) => {
    setActiveCategory(name)
    setPage(0)
    setSidebarOpen(false)
  }, [])

  const clearFilters = useCallback(() => {
    setFilters(EMPTY_FILTERS)
    setSearchInput('')
    setPage(0)
  }, [])

  const toggleSort = useCallback((col) => {
    if (!SORTABLE_COLUMNS.has(col)) return
    setSort(s => ({
      col,
      dir: s.col === col && s.dir === 'asc' ? 'desc' : 'asc',
    }))
    setPage(0)
  }, [])

  // ── Pagination ────────────────────────────────────────────────────────────
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE))
  const pageNums = useMemo(() => {
    const start = Math.max(0, Math.min(page - 2, totalPages - 5))
    const end   = Math.min(totalPages - 1, start + 4)
    return Array.from({ length: end - start + 1 }, (_, i) => start + i)
  }, [page, totalPages])

  const dlParams = filterParams.toString()
  const activeFilterEntries = Object.entries(filters).filter(([, value]) => value)
  const visibleCategories = useMemo(() => {
    const query = categoryQuery.trim().toLowerCase()
    const matches = query
      ? categories.filter(c => c.name.toLowerCase().includes(query))
      : categories
    return showAllCategories || query ? matches : matches.slice(0, 24)
  }, [categories, categoryQuery, showAllCategories])

  return (
    <div className="app-shell">
      {sidebarOpen && <button className="sidebar-backdrop" aria-label="Close navigation" onClick={() => setSidebarOpen(false)} />}
      <aside className={`app-sidebar ${sidebarOpen ? 'is-open' : ''}`}>
        <div className="brand-block">
          <div className="brand-title">Pakistan JobScope</div>
          <div className="brand-subtitle">Employment research workspace</div>
        </div>
        <nav className="primary-nav" aria-label="Primary navigation">
          <button className={view === 'research' ? 'active' : ''} onClick={() => { setView('research'); setSidebarOpen(false) }}>Research</button>
          {user?.role === 'admin' && !hosted && <button className={view === 'collection' ? 'active' : ''} onClick={() => { setView('collection'); setSidebarOpen(false) }}>Data collection</button>}
          {user?.role === 'admin' && <button className={view === 'users' ? 'active' : ''} onClick={() => { setView('users'); setSidebarOpen(false) }}>Users</button>}
        </nav>
        {view === 'research' && <>
          <div className="sidebar-search">
            <label htmlFor="category-search">Find a category</label>
            <input id="category-search" value={categoryQuery} onChange={e => setCategoryQuery(e.target.value)} placeholder="Search categories…" />
          </div>
          <div className="category-list">
            <CategoryItem name="All jobs" count={totalJobs} active={!activeCategory} onClick={() => selectCategory('')} />
            {visibleCategories.map(c => <CategoryItem key={c.name} {...c} active={activeCategory === c.name} onClick={() => selectCategory(c.name)} />)}
            {!categoryQuery && categories.length > 24 && <button className="show-more" onClick={() => setShowAllCategories(v => !v)}>{showAllCategories ? 'Show top categories' : `View all ${categories.length} categories`}</button>}
          </div>
        </>}
      </aside>

      <main className="app-main">
        <header className="topbar">
          <button className="menu-button" onClick={() => setSidebarOpen(true)} aria-label="Open navigation">☰</button>
          <div>
            <div className="eyebrow">{view === 'research' ? 'Research dashboard' : 'Administration'}</div>
            <h1>{view === 'research' ? (activeCategory || 'All jobs') : VIEW_TITLES[view]}</h1>
          </div>
          <div className="header-actions">
          {view === 'research' && <>
            <button className="btn btn-sm btn-outline-primary" onClick={() => setShowExportModal(true)}>Build export</button>
            <div className="dropdown">
              <button className="btn btn-sm btn-success dropdown-toggle" data-bs-toggle="dropdown">Download</button>
              <div className="dropdown-menu dropdown-menu-end show-on-focus">
                <a href={`/download/csv?${dlParams}${dlParams ? '&' : ''}date=${todayIso()}`} className="dropdown-item">CSV</a>
                <a href={`/download/excel?${dlParams}${dlParams ? '&' : ''}date=${todayIso()}`} className="dropdown-item">Excel</a>
              </div>
            </div>
          </>}
            <div className="user-menu"><span>{user?.name || user?.username}<small>{user?.role}</small></span><button className="btn btn-sm btn-outline-secondary" onClick={onLogout}>Sign out</button></div>
          </div>
        </header>

        {error && <div className="alert alert-danger" role="alert">{error}</div>}
        {view === 'users' ? <div className="admin-grid"><UsersCard currentUser={user} /></div> :
         view === 'collection' ? <div className="admin-grid"><ScrapeControlCard /><ScheduleCard /></div> : <>
          {stats && <div className="row g-3 mb-3">
            <StatCard label="Matching jobs" value={stats.total} color="primary" />
            <StatCard label="Female-only preference" value={stats.female} color="danger" />
            <StatCard label="Male-only preference" value={stats.male} color="primary" />
            <StatCard label="No stated preference" value={stats.no_pref} color="success" />
            <StatCard label="Unknown preference" value={stats.unknown} color="secondary" />
            <StatCard label="Industries represented" value={stats.industries} color="warning" />
          </div>}

          <section className="card border-0 shadow-sm filter-card" aria-label="Job filters">
            <div className="card-body">
              <div className="filter-grid">
                <label className="search-field"><span>Search jobs</span><input className="form-control form-control-sm" placeholder="Title, company, skill…" value={searchInput} onChange={e => setFilter('search', e.target.value)} /></label>
                <FilterSelect label="Gender preference" value={filters.gender} onChange={v => setFilter('gender', v)} options={[['female','Female only'],['male','Male only'],['no preference','No preference'],['unknown','Unknown']]} />
                <FilterSelect label="Industry" value={filters.industry} onChange={v => setFilter('industry', v)} options={industryOptions.map(v => [v.toLowerCase(), v])} />
                <FilterSelect label="Career level" value={filters.career} onChange={v => setFilter('career', v)} options={careerOptions.map(v => [v.toLowerCase(), v])} />
                <label><span>Location</span><input className="form-control form-control-sm" placeholder="City or region" value={filters.location} onChange={e => setFilter('location', e.target.value)} /></label>
                <FilterSelect label="Job type" value={filters.job_type} onChange={v => setFilter('job_type', v)} options={jobTypeOptions.map(v => [v.toLowerCase(), v])} />
                <FilterSelect label="Posted" value={filters.days} onChange={v => setFilter('days', v)} options={[[7,'Past 7 days'],[30,'Past 30 days'],[90,'Past 90 days'],[365,'Past year']]} />
                <FilterSelect label="Verification" value={filters.verified} onChange={v => setFilter('verified', v)} options={[['true','Verified'],['false','Unverified']]} />
              </div>
              {(activeCategory || activeFilterEntries.length > 0) && <div className="active-filters">
                {activeCategory && <button onClick={() => selectCategory('')}>Category: {activeCategory} ×</button>}
                {activeFilterEntries.map(([key, value]) => <button key={key} onClick={() => setFilter(key, '')}>{key.replace('_', ' ')}: {value} ×</button>)}
                <button className="clear-all" onClick={() => { selectCategory(''); clearFilters() }}>Clear all</button>
              </div>}
            </div>
          </section>

          <div className="results-toolbar"><span>{loading ? 'Loading jobs…' : `${total.toLocaleString()} matching jobs`}</span><span>{!loading && total > 0 ? `Showing ${page * PAGE_SIZE + 1}–${Math.min((page + 1) * PAGE_SIZE, total)}` : ''}</span></div>
          <div className="card border-0 shadow-sm results-card">
            {loading ? <div className="loading-state"><div className="spinner-border text-primary" /><span>Loading results…</span></div> :
              <div className="table-responsive"><table className="table table-hover align-middle mb-0 job-table">
                <thead><tr>{COMPACT_COLUMNS.map(([col, label]) => <th key={col} aria-sort={sort.col === col ? (sort.dir === 'asc' ? 'ascending' : 'descending') : 'none'}><button disabled={!SORTABLE_COLUMNS.has(col)} onClick={() => toggleSort(col)}>{label}{sort.col === col ? (sort.dir === 'asc' ? ' ↑' : ' ↓') : ''}</button></th>)}<th><span className="visually-hidden">Actions</span></th></tr></thead>
                <tbody>{jobs.length === 0 ? <tr><td colSpan={8}><div className="empty-state"><strong>No matching jobs</strong><span>Try removing a filter or using a broader search.</span><button className="btn btn-sm btn-outline-primary" onClick={clearFilters}>Clear filters</button></div></td></tr> : jobs.map((row, i) => <tr key={row.url || i}>
                  {COMPACT_COLUMNS.map(([col]) => <td key={col}>{col === 'title' ? <button className="job-link" onClick={() => setSelectedJob(row)}>{row[col] || 'Untitled role'}</button> : col === 'gender_preference' ? <GenderBadge val={row[col]} /> : col === 'posted_date' ? friendlyDate(row[col]) : (row[col] || '—')}</td>)}
                  <td><button className="btn btn-sm btn-outline-secondary" onClick={() => setSelectedJob(row)} aria-label={`View details for ${row.title}`}>View</button></td>
                </tr>)}</tbody>
              </table></div>}
          </div>

          {totalPages > 1 && <nav className="pagination-bar" aria-label="Results pages"><span>Page {page + 1} of {totalPages.toLocaleString()}</span><div><button disabled={page === 0} onClick={() => setPage(0)}>First</button><button disabled={page === 0} onClick={() => setPage(p => p - 1)}>Previous</button>{pageNums.map(n => <button key={n} className={n === page ? 'active' : ''} aria-current={n === page ? 'page' : undefined} onClick={() => setPage(n)}>{n + 1}</button>)}<button disabled={page === totalPages - 1} onClick={() => setPage(p => p + 1)}>Next</button><button disabled={page === totalPages - 1} onClick={() => setPage(totalPages - 1)}>Last</button></div></nav>}
        </>}
      </main>

      {showExportModal && <ExportModal categories={categories} careerOptions={careerOptions} onClose={() => setShowExportModal(false)} />}
      {selectedJob && <JobDrawer job={selectedJob} onClose={() => setSelectedJob(null)} />}
    </div>
  )
}

function FilterSelect({ label, value, onChange, options }) {
  return <label><span>{label}</span><select className="form-select form-select-sm" value={value} onChange={e => onChange(e.target.value)}><option value="">All</option>{options.map(([v, text]) => <option key={v} value={v}>{text}</option>)}</select></label>
}

function JobDrawer({ job, onClose }) {
  const fields = [
    ['Company', job.company], ['Location', job.location], ['Salary', job.salary],
    ['Job type', job.job_type], ['Career level', job.career_level],
    ['Experience', job.experience_required], ['Education', job.education_required],
    ['Posted', friendlyDate(job.posted_date)], ['Apply before', friendlyDate(job.apply_before)],
    ['Industry', job.industry], ['Functional area', job.functional_area],
  ]
  return <div className="drawer-layer" role="dialog" aria-modal="true" aria-label="Job details"><button className="drawer-backdrop" onClick={onClose} aria-label="Close job details" /><aside className="job-drawer"><div className="drawer-header"><div><span className="eyebrow">Job details</span><h2>{job.title || 'Untitled role'}</h2><p>{job.company || 'Unknown company'}</p></div><button onClick={onClose} aria-label="Close">×</button></div><div className="drawer-body"><div className="detail-grid">{fields.map(([label, value]) => value && <div key={label}><span>{label}</span><strong>{value}</strong></div>)}</div>{job.gender_preference && <section><h3>Gender preference</h3><GenderBadge val={job.gender_preference} /></section>}{job.skills && <section><h3>Skills</h3><p>{job.skills}</p></section>}{job.description && <section><h3>Description</h3><p className="description-copy">{job.description}</p></section>}<div className="drawer-actions">{job.url && <a className="btn btn-primary" href={job.url} target="_blank" rel="noopener noreferrer">Open original listing</a>}<button className="btn btn-outline-secondary" onClick={onClose}>Close</button></div></div></aside></div>
}

// ---------------------------------------------------------------------------
// Export Modal
// ---------------------------------------------------------------------------

function ExportModal({ categories, careerOptions, onClose }) {
  const [selected, setSelected]         = useState(new Set())
  const [showFilters, setShowFilters]   = useState(false)
  const [gender, setGender]             = useState('')
  const [career, setCareer]             = useState('')
  const [search, setSearch]             = useState('')
  const [estimate, setEstimate]         = useState(null)    // real unique-job count from API
  const [estimateError, setEstimateError] = useState(false)
  const [estimating, setEstimating]     = useState(false)

  const toggleAll = () => {
    if (selected.size === categories.length) {
      setSelected(new Set())
    } else {
      setSelected(new Set(categories.map(c => c.name)))
    }
  }

  const toggleOne = (name) => {
    setSelected(prev => {
      const next = new Set(prev)
      next.has(name) ? next.delete(name) : next.add(name)
      return next
    })
  }

  // Inflated sum of category memberships (jobs in N categories counted N times)
  const inflatedCount = useMemo(() =>
    categories
      .filter(c => selected.has(c.name))
      .reduce((sum, c) => sum + c.count, 0)
  , [selected, categories])

  const allSelected = selected.size === categories.length && categories.length > 0

  // Every category's name in the URL is too long for the server, so the
  // whole list is sent as a single flag.
  const categoryParams = () => {
    const p = new URLSearchParams()
    if (allSelected) p.set('all', '1')
    else selected.forEach(cat => p.append('categories', cat))
    return p
  }

  // Fetch the REAL de-duplicated count whenever the selection or filters change
  useEffect(() => {
    if (selected.size === 0) {
      setEstimate(0)
      return
    }
    setEstimating(true)
    setEstimateError(false)
    const params = categoryParams()
    if (gender) params.set('gender', gender)
    if (career) params.set('career', career)
    if (search) params.set('search', search)

    const controller = new AbortController()
    const timer = setTimeout(() => {
      fetch(`/api/estimate?${params}`, { signal: controller.signal })
        .then(r => r.json())
        .then(d => {
          if (d.error) throw new Error(d.error)
          setEstimate(d.count)
          setEstimating(false)
        })
        .catch(err => {
          if (err.name !== 'AbortError') { setEstimate(null); setEstimateError(true); setEstimating(false) }
        })
    }, 300)

    return () => { clearTimeout(timer); controller.abort() }
  }, [selected, allSelected, gender, career, search])

  const hasFilters = gender || career || search

  const buildDownloadUrl = () => {
    const p = categoryParams()
    if (gender) p.set('gender', gender)
    if (career) p.set('career', career)
    if (search) p.set('search', search)
    p.set('date', todayIso())
    return `/download/excel/custom?${p.toString()}`
  }

  return (
    <>
      {/* Backdrop */}
      <div
        onClick={onClose}
        style={{
          position: 'fixed', inset: 0,
          background: 'rgba(0,0,0,0.45)',
          zIndex: 1040,
        }}
      />

      {/* Modal */}
      <div style={{
        position: 'fixed', top: '50%', left: '50%',
        transform: 'translate(-50%, -50%)',
        background: '#fff', borderRadius: 10,
        width: 'min(500px, calc(100vw - 24px))', maxHeight: '82vh',
        display: 'flex', flexDirection: 'column',
        zIndex: 1050,
        boxShadow: '0 8px 32px rgba(0,0,0,0.22)',
      }}>

        {/* Header */}
        <div style={{
          padding: '16px 20px', borderBottom: '1px solid #dee2e6',
          display: 'flex', justifyContent: 'space-between', alignItems: 'center',
        }}>
          <div>
            <div style={{ fontWeight: 700, fontSize: '1rem' }}>Build Excel Export</div>
            <div style={{ fontSize: '.75rem', color: '#6c757d', marginTop: 2 }}>
              Select categories to include in one combined sheet
            </div>
          </div>
          <button
            onClick={onClose}
            style={{ background: 'none', border: 'none', fontSize: '1.3rem',
                     cursor: 'pointer', color: '#6c757d', lineHeight: 1 }}
          >×</button>
        </div>

        {/* Select all / clear */}
        <div style={{
          padding: '10px 20px', borderBottom: '1px solid #f0f0f0',
          display: 'flex', gap: 8,
        }}>
          <button
            className="btn btn-sm btn-outline-secondary"
            onClick={toggleAll}
          >
            {allSelected ? 'Deselect All' : 'Select All'}
          </button>
          {selected.size > 0 && (
            <button
              className="btn btn-sm btn-outline-danger"
              onClick={() => setSelected(new Set())}
            >
              Clear ({selected.size})
            </button>
          )}
        </div>

        {/* Category list */}
        <div style={{ overflowY: 'auto', flex: 1, padding: '8px 0' }}>
          {categories.length === 0 ? (
            <div style={{ padding: '20px', color: '#6c757d', fontSize: '.85rem', textAlign: 'center' }}>
              No categories yet — run the scraper first.
            </div>
          ) : categories.map(c => (
            <label
              key={c.name}
              style={{
                display: 'flex', alignItems: 'center',
                padding: '8px 20px', cursor: 'pointer', gap: 10,
                background: selected.has(c.name) ? '#f0f7ff' : 'transparent',
                borderBottom: '1px solid #f8f9fa',
                transition: 'background .1s',
              }}
            >
              <input
                type="checkbox"
                checked={selected.has(c.name)}
                onChange={() => toggleOne(c.name)}
                style={{ width: 16, height: 16, cursor: 'pointer', flexShrink: 0 }}
              />
              <span style={{ flex: 1, fontSize: '.87rem', fontWeight: selected.has(c.name) ? 600 : 400 }}>
                {c.name}
              </span>
              <span style={{
                fontSize: '.75rem', color: '#6c757d',
                background: '#f0f0f0', borderRadius: 10,
                padding: '2px 8px', whiteSpace: 'nowrap',
              }}>
                {Number(c.count).toLocaleString()} jobs
              </span>
            </label>
          ))}
        </div>

        {/* Optional filters (collapsible) */}
        <div style={{ borderTop: '1px solid #dee2e6' }}>
          <button
            onClick={() => setShowFilters(v => !v)}
            style={{
              width: '100%', padding: '10px 20px',
              background: '#f8f9fa', border: 'none',
              textAlign: 'left', cursor: 'pointer',
              fontSize: '.82rem', color: '#495057', fontWeight: 500,
              display: 'flex', justifyContent: 'space-between',
            }}
          >
            <span>Optional Filters {hasFilters && <span style={{ color: '#0d6efd' }}>●</span>}</span>
            <span>{showFilters ? '▲' : '▼'}</span>
          </button>

          {showFilters && (
            <div style={{ padding: '12px 20px 16px', background: '#f8f9fa' }}>
              <div className="row g-2">
                <div className="col-6">
                  <label className="form-label small fw-semibold mb-1">Gender</label>
                  <select className="form-select form-select-sm" value={gender}
                          onChange={e => setGender(e.target.value)}>
                    <option value="">All</option>
                    <option value="female">Female</option>
                    <option value="male">Male</option>
                    <option value="no preference">No Preference</option>
                    <option value="unknown">Unknown</option>
                  </select>
                </div>
                <div className="col-6">
                  <label className="form-label small fw-semibold mb-1">Career Level</label>
                  <select className="form-select form-select-sm" value={career}
                          onChange={e => setCareer(e.target.value)}>
                    <option value="">All Levels</option>
                    {careerOptions.map(v => (
                      <option key={v} value={v.toLowerCase()}>{v}</option>
                    ))}
                  </select>
                </div>
                <div className="col-12">
                  <label className="form-label small fw-semibold mb-1">Search (title / company)</label>
                  <input className="form-control form-control-sm"
                         placeholder="e.g. Manager, Lahore, Unilever…"
                         value={search}
                         onChange={e => setSearch(e.target.value)} />
                </div>
              </div>
              {hasFilters && (
                <div style={{ marginTop: 8, fontSize: '.75rem', color: '#6c757d' }}>
                  Note: job count shown below is estimated before filters are applied.
                </div>
              )}
            </div>
          )}
        </div>

        {/* Footer */}
        <div style={{
          padding: '14px 20px', borderTop: '1px solid #dee2e6',
          display: 'flex', justifyContent: 'space-between', alignItems: 'center',
          background: '#fff', borderRadius: '0 0 10px 10px',
        }}>
          <div style={{ fontSize: '.82rem', color: '#495057' }}>
            {selected.size === 0 ? (
              <span style={{ color: '#adb5bd' }}>No categories selected</span>
            ) : (
              <>
                <span style={{ fontWeight: 600, color: '#0d6efd' }}>
                  {estimating
                    ? '…'
                    : estimateError
                      ? "Couldn't count jobs"
                      : estimate === null
                        ? '…'
                        : `${Number(estimate).toLocaleString()} unique jobs`}
                </span>
                <span style={{ color: '#6c757d' }}>
                  {' '}across {selected.size} {selected.size === 1 ? 'category' : 'categories'}
                </span>
                {estimate !== null && !estimating && inflatedCount !== estimate && (
                  <div style={{ fontSize: '.7rem', color: '#6c757d', marginTop: 2 }}>
                    ({Number(inflatedCount).toLocaleString()} category memberships —
                    jobs in multiple categories counted once)
                  </div>
                )}
              </>
            )}
          </div>
          <a
            href={selected.size > 0 ? buildDownloadUrl() : undefined}
            className={`btn btn-sm ${selected.size > 0 ? 'btn-success' : 'btn-secondary disabled'}`}
            onClick={selected.size > 0 ? onClose : e => e.preventDefault()}
          >
            ⬇ Generate Excel
          </a>
        </div>
      </div>
    </>
  )
}


// ---------------------------------------------------------------------------
// Schedule Card — control Windows Task Scheduler from the dashboard
// ---------------------------------------------------------------------------

const DAYS_OF_WEEK = [
  'Monday', 'Tuesday', 'Wednesday', 'Thursday',
  'Friday', 'Saturday', 'Sunday',
]

function ScheduleCard() {
  const [info, setInfo]         = useState(null)    // response from /api/schedule
  const [loading, setLoading]   = useState(true)
  const [saving, setSaving]     = useState(false)
  const [error, setError]       = useState(null)
  const [expanded, setExpanded] = useState(false)
  const [flash, setFlash]       = useState(null)    // success toast

  // Editable form state (falls back to sensible defaults when no task exists)
  const [form, setForm] = useState({
    day_of_week:    'Wednesday',
    time:           '02:00',
    weeks_interval: 2,
    enabled:        true,
  })

  const loadSchedule = useCallback(() => {
    setLoading(true)
    fetch('/api/schedule')
      .then(r => r.json())
      .then(data => {
        setInfo(data)
        if (data.exists) {
          setForm({
            day_of_week:    data.day_of_week || 'Wednesday',
            time:           data.time || '02:00',
            weeks_interval: data.weeks_interval || 2,
            enabled:        data.enabled !== false,
          })
        }
        setLoading(false)
      })
      .catch(e => {
        setError(e.message || 'Could not reach schedule API')
        setLoading(false)
      })
  }, [])

  useEffect(() => { loadSchedule() }, [loadSchedule])

  const showFlash = (msg) => {
    setFlash(msg)
    setTimeout(() => setFlash(null), 3000)
  }

  const save = async () => {
    setSaving(true); setError(null)
    try {
      const r = await fetch('/api/schedule', {
        method:  'POST',
        headers: { 'Content-Type': 'application/json' },
        body:    JSON.stringify(form),
      })
      const data = await r.json()
      if (!r.ok) throw new Error(data.error || 'Failed to save')
      setInfo(data)
      showFlash('Schedule saved')
      setExpanded(false)
    } catch (e) {
      setError(e.message)
    } finally {
      setSaving(false)
    }
  }

  const toggleEnabled = async () => {
    if (!info?.exists) return
    setSaving(true); setError(null)
    try {
      const newForm = { ...form, enabled: !form.enabled }
      const r = await fetch('/api/schedule', {
        method:  'POST',
        headers: { 'Content-Type': 'application/json' },
        body:    JSON.stringify(newForm),
      })
      const data = await r.json()
      if (!r.ok) throw new Error(data.error || 'Failed to update')
      setForm(newForm)
      setInfo(data)
      showFlash(newForm.enabled ? 'Schedule enabled' : 'Schedule disabled')
    } catch (e) {
      setError(e.message)
    } finally {
      setSaving(false)
    }
  }

  const removeSchedule = async () => {
    if (!confirm('Remove the scheduled scrape? The scraper will not run automatically until you re-enable it.')) return
    setSaving(true); setError(null)
    try {
      const r = await fetch('/api/schedule', { method: 'DELETE' })
      const data = await r.json()
      if (!r.ok) throw new Error(data.error || 'Failed to delete')
      setInfo({ exists: false })
      showFlash('Schedule removed')
      setExpanded(false)
    } catch (e) {
      setError(e.message)
    } finally {
      setSaving(false)
    }
  }

  const runNow = async () => {
    if (!confirm('Run the scraper right now? It will run in the background and take several hours.')) return
    setSaving(true); setError(null)
    try {
      const r = await fetch('/api/schedule/run-now', { method: 'POST' })
      const data = await r.json()
      if (!r.ok) throw new Error(data.error || 'Failed to start')
      showFlash('Scraper started — check scheduled_scrape.log for output')
      setTimeout(loadSchedule, 1500)
    } catch (e) {
      setError(e.message)
    } finally {
      setSaving(false)
    }
  }

  // --- Render states ------------------------------------------------------

  if (loading) {
    return (
      <div className="card border-0 shadow-sm mb-3">
        <div className="card-body py-2 text-muted small">Loading schedule…</div>
      </div>
    )
  }

  const exists  = info?.exists === true
  const enabled = exists && form.enabled
  const statusColor = !exists ? 'secondary' : enabled ? 'success' : 'warning'
  const statusText  = !exists ? 'Not scheduled' : enabled ? 'Scheduled' : 'Paused'

  const resultBadge = () => {
    if (!exists || info.last_result === null || info.last_result === undefined) return null
    const ok = info.last_result === 0
    return (
      <span className={`badge ${ok ? 'bg-success' : 'bg-danger'} ms-2`}>
        {ok ? 'Last run: OK' : `Last run: exit ${info.last_result}`}
      </span>
    )
  }

  return (
    <div className="card border-0 shadow-sm mb-3">
      <div className="card-body py-2">
        {/* Collapsed summary row */}
        <div className="d-flex flex-wrap align-items-center gap-2">
          <span className="fw-semibold">Scheduler</span>
          <span className={`badge bg-${statusColor}`}>{statusText}</span>
          {exists && (
            <span className="small text-muted">
              {form.weeks_interval === 1 ? 'Every week' :
               form.weeks_interval === 2 ? 'Every 2 weeks' :
               form.weeks_interval === 4 ? 'Every 4 weeks' :
               `Every ${form.weeks_interval} weeks`}
              {' '}on {form.day_of_week} at {form.time}
            </span>
          )}
          {exists && info.next_run && info.next_run !== 'N/A' && (
            <span className="small text-muted">• Next: {info.next_run}</span>
          )}
          {resultBadge()}

          <div className="ms-auto d-flex gap-2">
            {exists && (
              <button className="btn btn-sm btn-outline-secondary"
                      onClick={toggleEnabled} disabled={saving}>
                {enabled ? 'Pause' : 'Resume'}
              </button>
            )}
            {exists && (
              <button className="btn btn-sm btn-outline-primary"
                      onClick={runNow} disabled={saving}>
                ▶ Run now
              </button>
            )}
            <button className="btn btn-sm btn-outline-dark"
                    onClick={() => setExpanded(v => !v)}>
              {expanded ? '▲ Close' : exists ? '✎ Edit' : '+ Set schedule'}
            </button>
          </div>
        </div>

        {flash && (
          <div className="alert alert-success py-1 px-2 mb-0 mt-2 small">{flash}</div>
        )}
        {error && (
          <div className="alert alert-danger py-1 px-2 mb-0 mt-2 small">{error}</div>
        )}

        {/* Expanded editor */}
        {expanded && (
          <div className="mt-3 pt-3 border-top">
            <div className="row g-2 align-items-end">
              <div className="col-md-3">
                <label className="form-label small fw-semibold mb-1">Frequency</label>
                <select className="form-select form-select-sm"
                        value={form.weeks_interval}
                        onChange={e => setForm(f => ({ ...f, weeks_interval: Number(e.target.value) }))}>
                  <option value={1}>Every week</option>
                  <option value={2}>Every 2 weeks</option>
                  <option value={3}>Every 3 weeks</option>
                  <option value={4}>Every 4 weeks</option>
                </select>
              </div>
              <div className="col-md-3">
                <label className="form-label small fw-semibold mb-1">Day of week</label>
                <select className="form-select form-select-sm"
                        value={form.day_of_week}
                        onChange={e => setForm(f => ({ ...f, day_of_week: e.target.value }))}>
                  {DAYS_OF_WEEK.map(d => <option key={d} value={d}>{d}</option>)}
                </select>
              </div>
              <div className="col-md-2">
                <label className="form-label small fw-semibold mb-1">Time (24h)</label>
                <input type="time" className="form-control form-control-sm"
                       value={form.time}
                       onChange={e => setForm(f => ({ ...f, time: e.target.value }))} />
              </div>
              <div className="col-md-2">
                <label className="form-label small fw-semibold mb-1 d-block">Enabled</label>
                <div className="form-check form-switch">
                  <input className="form-check-input" type="checkbox"
                         checked={form.enabled}
                         onChange={e => setForm(f => ({ ...f, enabled: e.target.checked }))} />
                  <label className="form-check-label small">
                    {form.enabled ? 'Yes' : 'No'}
                  </label>
                </div>
              </div>
              <div className="col-md-2 d-flex gap-2">
                <button className="btn btn-sm btn-primary flex-fill"
                        onClick={save} disabled={saving}>
                  {saving ? '…' : 'Save'}
                </button>
                {exists && (
                  <button className="btn btn-sm btn-outline-danger"
                          onClick={removeSchedule} disabled={saving}
                          title="Remove schedule">
                    🗑
                  </button>
                )}
              </div>
            </div>

            <div className="small text-muted mt-2">
              {exists
                ? `The scraper runs at the scheduled time via Windows Task Scheduler. PC must be on or in sleep mode (wake-to-run is enabled).`
                : `Save to create a Windows scheduled task. PC needs to be on or in sleep at that time.`}
            </div>

            {exists && info.last_run && info.last_run !== 'N/A' && (
              <div className="small text-muted mt-1">
                Last run: {info.last_run}
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  )
}


function CategoryItem({ name, count, active, onClick }) {
  return (
    <button
      type="button"
      className={`category-item ${active ? 'active' : ''}`}
      onClick={onClick}
      aria-current={active ? 'page' : undefined}
    >
      <span>{name}</span>
      <small>{Number(count).toLocaleString()}</small>
    </button>
  )
}


// ---------------------------------------------------------------------------
// Scrape Control Card — start / stop the parallel orchestrator
// ---------------------------------------------------------------------------

function ScrapeControlCard() {
  const [status, setStatus]   = useState(null)
  const [workers, setWorkers] = useState(3)
  const [busy, setBusy]       = useState(false)
  const [error, setError]     = useState(null)

  const refresh = useCallback(() => {
    fetch('/api/scrape/status')
      .then(r => r.json())
      .then(d => { setStatus(d); setError(null) })
      .catch(e => setError(e.message))
  }, [])

  // Initial load + 5s polling whenever the orchestrator is running so the
  // active-categories list and counts stay live during a scrape.
  useEffect(() => {
    refresh()
    const interval = setInterval(refresh, 5000)
    return () => clearInterval(interval)
  }, [refresh])

  const start = async ({ fresh }) => {
    if (fresh) {
      const msg = `Start FRESH? This will:\n` +
        `  • Re-discover all industries from rozee.pk (opens a temp browser)\n` +
        `  • Reset progress — the ${status?.completed || 0} completed and ${status?.pending || 0} pending will be wiped\n` +
        `  • Already-scraped jobs stay in the database (Supabase dedup handles re-scrapes)\n\n` +
        `Continue?`
      if (!confirm(msg)) return
    }
    setBusy(true); setError(null)
    try {
      const res = await fetch('/api/scrape/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ workers, fresh: !!fresh }),
      })
      const data = await res.json()
      if (!res.ok) throw new Error(data.error || 'Failed to start')
      refresh()
    } catch (e) {
      setError(e.message)
    } finally {
      setBusy(false)
    }
  }

  const stop = async () => {
    if (!confirm('Stop all workers? In-progress categories will resume on the next run.')) return
    setBusy(true); setError(null)
    try {
      const res = await fetch('/api/scrape/stop', { method: 'POST' })
      const data = await res.json()
      if (!res.ok) throw new Error(data.error || 'Failed to stop')
      refresh()
    } catch (e) {
      setError(e.message)
    } finally {
      setBusy(false)
    }
  }

  const retryFailed = async () => {
    setBusy(true); setError(null)
    try {
      const data = await requestJson('/api/scrape/retry-failed', { method: 'POST' })
      refresh()
      if (!data.requeued) setError('There were no failed categories to requeue.')
    } catch (e) {
      setError(e.message)
    } finally {
      setBusy(false)
    }
  }

  if (!status) {
    return (
      <div className="card border-0 shadow-sm mb-3">
        <div className="card-body" style={{ padding: '12px 16px', fontSize: '.85rem', color: '#6c757d' }}>
          Loading scrape status…
        </div>
      </div>
    )
  }

  const running       = status.running
  const stopRequested = status.stop_requested
  const failedCount   = status.failed?.length || 0
  const total         = (status.pending || 0) + (status.completed || 0) + (status.in_progress?.length || 0) + failedCount
  const pct           = total > 0 ? Math.round((status.completed / total) * 100) : 0
  const failedPct     = total > 0 ? (failedCount / total) * 100 : 0

  return (
    <div className="card border-0 shadow-sm mb-3">
      <div className="card-body" style={{ padding: '14px 18px' }}>
        <div className="d-flex align-items-center justify-content-between flex-wrap gap-2">
          <div>
            <div style={{ fontSize: '.95rem', fontWeight: 600 }}>
              Parallel Scrape
              {running ? (
                <span className="badge bg-success ms-2">Running (PID {status.pid})</span>
              ) : (
                <span className="badge bg-secondary ms-2">Idle</span>
              )}
              {stopRequested && (
                <span className="badge bg-warning text-dark ms-1">Stop requested…</span>
              )}
            </div>
            <div style={{ fontSize: '.78rem', color: '#6c757d', marginTop: 2 }}>
              {status.completed} done · {status.pending} pending · {status.in_progress?.length || 0} in progress
              {failedCount > 0 && (
                <span style={{ color: '#b94a48', marginLeft: 6 }}>
                  · {failedCount} failed
                </span>
              )}
              {total > 0 && <span style={{ marginLeft: 8 }}>({pct}%)</span>}
            </div>
          </div>

          <div className="d-flex align-items-center gap-2">
            {!running && (
              <>
                <label style={{ fontSize: '.8rem', color: '#495057' }}>
                  Workers:&nbsp;
                  <select
                    className="form-select form-select-sm d-inline-block"
                    style={{ width: 70 }}
                    value={workers}
                    onChange={e => setWorkers(parseInt(e.target.value, 10))}
                  >
                    {[1, 2, 3, 4].map(n => <option key={n} value={n}>{n}</option>)}
                  </select>
                </label>
                <button
                  className="btn btn-primary btn-sm"
                  onClick={() => start({ fresh: false })}
                  disabled={busy || (status?.pending === 0 && (status?.in_progress?.length || 0) === 0)}
                  title="Continue from where the last run stopped"
                >
                  {busy ? 'Starting…' : 'Resume'}
                </button>
                {failedCount > 0 && (
                  <button className="btn btn-outline-danger btn-sm" onClick={retryFailed} disabled={busy}>
                    Retry failed
                  </button>
                )}
                <button
                  className="btn btn-outline-warning btn-sm"
                  onClick={() => start({ fresh: true })}
                  disabled={busy}
                  title="Re-discover industries and reset progress (does NOT delete jobs from database)"
                >
                  Start fresh
                </button>
              </>
            )}
            {running && (
              <button
                className="btn btn-outline-danger btn-sm"
                onClick={stop}
                disabled={busy || stopRequested}
              >
                {stopRequested ? 'Stopping…' : 'Stop all'}
              </button>
            )}
          </div>
        </div>

        {/* Progress bar */}
        {total > 0 && (
          <div className="progress mt-2" style={{ height: 8 }} aria-label={`${pct}% completed, ${failedCount} failed`}>
            <div
              className="progress-bar bg-success"
              style={{ width: `${pct}%` }}
            />
            <div className="progress-bar bg-danger" style={{ width: `${failedPct}%` }} />
          </div>
        )}

        {/* In-progress categories */}
        {running && status.in_progress?.length > 0 && (
          <div style={{ fontSize: '.78rem', color: '#495057', marginTop: 8 }}>
            <strong>Active:</strong>{' '}
            {status.in_progress.map(c => (
              <span key={c.url} className="badge bg-light text-dark me-1" style={{ fontWeight: 400 }}>
                w{c.worker_id}: {c.name}
              </span>
            ))}
          </div>
        )}

        {/* Failed categories */}
        {status.failed?.length > 0 && (
          <details style={{ fontSize: '.78rem', color: '#842029', marginTop: 6 }}>
            <summary style={{ cursor: 'pointer' }}>
              {status.failed.length} failed {status.failed.length === 1 ? 'category' : 'categories'}
            </summary>
            <ul style={{ marginBottom: 0, paddingLeft: 20 }}>
              {status.failed.map(f => (
                <li key={f.url}><strong>{f.name}</strong> — {f.reason}</li>
              ))}
            </ul>
          </details>
        )}

        {error && (
          <div className="alert alert-danger py-1 px-2 mb-0 mt-2" style={{ fontSize: '.78rem' }}>
            {error}
          </div>
        )}
      </div>
    </div>
  )
}

// ─────────────────────────────────────────────────────────────────────────────
// Users (admins create and remove dashboard logins; stored in Supabase)
// ─────────────────────────────────────────────────────────────────────────────

const EMPTY_ACCOUNT = { username: '', name: '', role: 'viewer', password: '' }

function UsersCard({ currentUser }) {
  const [users, setUsers]     = useState(null)
  const [form, setForm]       = useState(EMPTY_ACCOUNT)
  const [editing, setEditing] = useState(false)
  const [busy, setBusy]       = useState(false)
  const [error, setError]     = useState(null)
  const [flash, setFlash]     = useState(null)

  const refresh = useCallback(() => {
    requestJson('/api/admin/users')
      .then(d => { setUsers(d.users); setError(null) })
      .catch(e => setError(e.message))
  }, [])

  useEffect(() => { refresh() }, [refresh])

  const setField = (key, value) => setForm(current => ({ ...current, [key]: value }))
  const reset = () => { setForm(EMPTY_ACCOUNT); setEditing(false) }

  const save = async event => {
    event.preventDefault()
    setBusy(true); setError(null); setFlash(null)
    try {
      const data = await requestJson('/api/admin/users', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(form),
      })
      setFlash(data.created ? `Created ${data.user.username}. Share the password with them privately.` : `Updated ${data.user.username}.`)
      reset(); refresh()
    } catch (e) {
      setError(e.message)
    } finally {
      setBusy(false)
    }
  }

  const remove = async username => {
    if (!confirm(`Remove ${username}? They will be signed out and can no longer log in.`)) return
    setBusy(true); setError(null); setFlash(null)
    try {
      await requestJson(`/api/admin/users/${encodeURIComponent(username)}`, { method: 'DELETE' })
      setFlash(`Removed ${username}.`)
      if (form.username === username) reset()
      refresh()
    } catch (e) {
      setError(e.message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="card border-0 shadow-sm">
      <div className="card-body">
        <h2 className="h6 mb-1">Dashboard logins</h2>
        <p className="text-muted small mb-3">Viewers can browse and download the dataset. Admins can also manage logins.</p>
        {error && <div className="alert alert-danger py-2 small" role="alert">{error}</div>}
        {flash && <div className="alert alert-success py-2 small" role="status">{flash}</div>}

        {users === null ? <div className="text-muted small">Loading accounts…</div> :
          <div className="table-responsive mb-3"><table className="table table-sm align-middle mb-0">
            <thead><tr><th>Username</th><th>Name</th><th>Role</th><th><span className="visually-hidden">Actions</span></th></tr></thead>
            <tbody>{users.map(u => <tr key={u.username}>
              <td>{u.username}{u.username === currentUser?.username && <span className="badge bg-light text-secondary ms-2">you</span>}</td>
              <td>{u.name}</td>
              <td><span className={`badge ${u.role === 'admin' ? 'bg-primary' : 'bg-secondary'}`}>{u.role}</span></td>
              <td className="text-end">{u.source === 'file'
                ? <span className="text-muted small">local file only</span>
                : <>
                  <button className="btn btn-sm btn-outline-secondary me-2" disabled={busy} onClick={() => { setForm({ username: u.username, name: u.name, role: u.role, password: '' }); setEditing(true) }}>Edit</button>
                  {u.username !== currentUser?.username && <button className="btn btn-sm btn-outline-danger" disabled={busy} onClick={() => remove(u.username)}>Remove</button>}
                </>}</td>
            </tr>)}</tbody>
          </table></div>}

        <form onSubmit={save} className="row g-2 align-items-end">
          <div className="col-12"><strong className="small">{editing ? `Edit ${form.username}` : 'Add a login'}</strong></div>
          <label className="col-sm-6 col-lg-3"><span className="small text-muted">Username</span><input className="form-control form-control-sm" value={form.username} disabled={editing} onChange={e => setField('username', e.target.value)} autoComplete="off" required /></label>
          <label className="col-sm-6 col-lg-3"><span className="small text-muted">Name</span><input className="form-control form-control-sm" value={form.name} onChange={e => setField('name', e.target.value)} autoComplete="off" /></label>
          <label className="col-sm-6 col-lg-2"><span className="small text-muted">Role</span><select className="form-select form-select-sm" value={form.role} onChange={e => setField('role', e.target.value)}><option value="viewer">Viewer</option><option value="admin">Admin</option></select></label>
          <label className="col-sm-6 col-lg-2"><span className="small text-muted">{editing ? 'New password (optional)' : 'Password'}</span><input type="password" className="form-control form-control-sm" value={form.password} minLength={10} onChange={e => setField('password', e.target.value)} autoComplete="new-password" required={!editing} /></label>
          <div className="col-lg-2 d-flex gap-2">
            <button className="btn btn-sm btn-primary flex-grow-1" disabled={busy}>{busy ? 'Saving…' : editing ? 'Save' : 'Add'}</button>
            {editing && <button type="button" className="btn btn-sm btn-outline-secondary" onClick={reset}>Cancel</button>}
          </div>
          <div className="col-12 text-muted small">Passwords need at least 10 characters. Logins are stored hashed in Supabase and work on every copy of the dashboard.</div>
        </form>
      </div>
    </div>
  )
}
