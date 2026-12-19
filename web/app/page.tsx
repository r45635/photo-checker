"use client"

import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { Download, Loader2 } from "lucide-react"
import { downloadCsv } from "@/lib/csv"
import Sidebar from "@/components/Sidebar"
import PhotoCard from "@/components/PhotoCard"
import DetailPanel from "@/components/DetailPanel"
import BatchBar from "@/components/BatchBar"
import ScanDialog from "@/components/ScanDialog"
import Toast from "@/components/Toast"
import LogPanel from "@/components/LogPanel"
import Lightbox from "@/components/Lightbox"
import AdvancedFilterModal from "@/components/AdvancedFilterModal"
import VanishedBanner from "@/components/VanishedBanner"
import { listResults, getResults, deleteResult, thumbnailUrl, openInFinder, scanFolder } from "@/lib/api"
import type { AdvancedFilters, FilterStatus, PhotoRecord, ResultFile, SortBy, SourceFilter } from "@/lib/types"
import { DEFAULT_ADVANCED_FILTERS } from "@/lib/types"

export default function HomePage() {
  // ── Core state ─────────────────────────────────────────────────────────────
  const [results, setResults] = useState<ResultFile[]>([])
  const [selectedSlug, setSelectedSlug] = useState<string | null>(null)
  const [records, setRecords] = useState<PhotoRecord[]>([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  // ── UI state ───────────────────────────────────────────────────────────────
  const [filterStatus, setFilterStatus] = useState<FilterStatus>("YES")
  const [sourceFilter, setSourceFilter] = useState<SourceFilter>("all")
  const [search, setSearch] = useState("")
  const [selectedSubfolder, setSelectedSubfolder] = useState<string | null>(null)
  const [sortBy, setSortBy] = useState<SortBy>("name")
  const [sortDesc, setSortDesc] = useState(false)
  const [groupByFolder, setGroupByFolder] = useState(false)
  const [batch, setBatch] = useState<Set<string>>(new Set())
  const [detail, setDetail] = useState<PhotoRecord | null>(null)
  const [scanOpen, setScanOpen] = useState(false)
  const [rescanLoading, setRescanLoading] = useState(false)
  const [visibleCount, setVisibleCount] = useState(32)
  const [toast, setToast] = useState<string | null>(null)
  const [showLogs, setShowLogs] = useState(false)
  const [lightboxIndex, setLightboxIndex] = useState<number | null>(null)
  const [advFilters, setAdvFilters] = useState<AdvancedFilters>(DEFAULT_ADVANCED_FILTERS)
  const [showAdvFilters, setShowAdvFilters] = useState(false)

  // ── Infinite scroll sentinel & shift-click tracking ───────────────────────
  const sentinelRef = useRef<HTMLDivElement>(null)
  const lastSelectedIndex = useRef<number>(-1)

  // ── On mount: load result list ─────────────────────────────────────────────
  useEffect(() => {
    listResults()
      .then((res) => {
        setResults(res)
        // ?result=<slug>: opened from the end-of-scan notification
        const wanted = new URLSearchParams(window.location.search).get("result")
        if (wanted && res.some((r) => r.slug === wanted)) {
          setSelectedSlug(wanted)
          setFilterStatus("ALL")
          window.history.replaceState(null, "", window.location.pathname)
        } else if (res.length === 1) {
          setSelectedSlug(res[0].slug)
        }
      })
      .catch((e) => {
        setError(e instanceof Error ? e.message : "Failed to load results")
      })
  }, [])

  // ── Load records when selectedSlug changes ─────────────────────────────────
  useEffect(() => {
    if (!selectedSlug) {
      setRecords([])
      return
    }
    setLoading(true)
    setError(null)
    setVisibleCount(32)
    setBatch(new Set())
    setDetail(null)
    setSelectedSubfolder(null)

    getResults(selectedSlug)
      .then((recs) => setRecords(recs))
      .catch((e) => {
        setError(e instanceof Error ? e.message : "Failed to load results")
      })
      .finally(() => setLoading(false))
  }, [selectedSlug])

  // ── Derived: was a 2nd repository (OneDrive) part of this scan? ────────────
  const hasOnedrive = useMemo(
    () => records.some((r) => r.onedrive !== "skipped"),
    [records]
  )

  // ── Derived: pre-subfolder filtered (status + source + search + advanced) ──
  const preSubfiltered = useMemo<PhotoRecord[]>(() => {
    const SIZE_RANGES: Record<string, [number, number]> = {
      xs: [0, 500],
      sm: [500, 5000],
      md: [5000, 25000],
      lg: [25000, Infinity],
    }
    return records.filter((r) => {
      if (filterStatus !== "ALL" && r.safe_to_delete !== filterStatus) return false
      // Source partition (Apple Photos vs OneDrive) — only when OneDrive was scanned
      if (hasOnedrive && sourceFilter !== "all") {
        const a = r.apple_photos === "yes"
        const o = r.onedrive === "yes"
        if (sourceFilter === "both" && !(a && o)) return false
        if (sourceFilter === "apple" && !(a && !o)) return false
        if (sourceFilter === "onedrive" && !(o && !a)) return false
        if (sourceFilter === "neither" && (a || o)) return false
      }
      if (search.trim()) {
        const lower = search.trim().toLowerCase()
        if (!r.filename.toLowerCase().includes(lower)) return false
      }
      // Date range
      if (advFilters.dateFrom && r.datetime_original) {
        if (r.datetime_original < advFilters.dateFrom) return false
      }
      if (advFilters.dateTo && r.datetime_original) {
        if (r.datetime_original > advFilters.dateTo) return false
      }
      // GPS
      if (advFilters.gps === "with" && !r.has_gps) return false
      if (advFilters.gps === "without" && r.has_gps) return false
      // Camera
      if (advFilters.camera === "with" && !r.has_camera) return false
      if (advFilters.camera === "without" && r.has_camera) return false
      // Size
      if (advFilters.sizeRange !== "all") {
        const [lo, hi] = SIZE_RANGES[advFilters.sizeRange]
        if (r.size_kb < lo || r.size_kb >= hi) return false
      }
      // Resolution
      if (advFilters.resolution !== "all" && r.width && r.height) {
        const mp = (r.width * r.height) / 1_000_000
        if (advFilters.resolution === "low" && mp >= 2) return false
        if (advFilters.resolution === "hd" && (mp < 2 || mp >= 8)) return false
        if (advFilters.resolution === "4k" && mp < 8) return false
      }
      return true
    })
  }, [records, filterStatus, sourceFilter, hasOnedrive, search, advFilters])

  // ── Derived: subfolderMap (counts reflect current status+search filter) ────
  const subfolderMap = useMemo<Map<string, number>>(() => {
    const m = new Map<string, number>()
    for (const r of preSubfiltered) {
      const sf = r._subfolder ?? ""
      m.set(sf, (m.get(sf) ?? 0) + 1)
    }
    return m
  }, [preSubfiltered])

  // ── Derived: stats ─────────────────────────────────────────────────────────
  const stats = useMemo(() => {
    let yes = 0
    let no = 0
    let maybe = 0
    let yesSizeKb = 0
    for (const r of records) {
      if (r.safe_to_delete === "YES") {
        yes++
        yesSizeKb += r.size_kb
      } else if (r.safe_to_delete === "NO") {
        no++
      } else {
        maybe++
      }
    }
    return {
      total: records.length,
      yes,
      no,
      maybe,
      yesGB: yesSizeKb / 1024 / 1024,
      yesMB: yesSizeKb / 1024,
    }
  }, [records])

  // ── Derived: source partition counts (for the Source filter pills) ─────────
  const sourceCounts = useMemo(() => {
    let both = 0
    let apple = 0
    let onedrive = 0
    let neither = 0
    for (const r of records) {
      const a = r.apple_photos === "yes"
      const o = r.onedrive === "yes"
      if (a && o) both++
      else if (a) apple++
      else if (o) onedrive++
      else neither++
    }
    return { all: records.length, both, apple, onedrive, neither }
  }, [records])

  // ── Derived: filtered & sorted ─────────────────────────────────────────────
  const filtered = useMemo<PhotoRecord[]>(() => {
    // Start from pre-subfolder filtered list (status + search already applied)
    let list = preSubfiltered

    // Filter by subfolder
    if (selectedSubfolder !== null) {
      list = list.filter((r) => r._subfolder === selectedSubfolder)
    }

    // Sort
    list = [...list].sort((a, b) => {
      // Folder grouping: sort by full subfolder path first (same direction as primary)
      if (groupByFolder) {
        const folderCmp = (a._subfolder ?? "").localeCompare(b._subfolder ?? "")
        if (folderCmp !== 0) return sortDesc ? -folderCmp : folderCmp
      }
      let cmp = 0
      if (sortBy === "name") {
        cmp = a.filename.toLowerCase().localeCompare(b.filename.toLowerCase())
      } else if (sortBy === "date") {
        const extractDate = (r: PhotoRecord) => {
          const m = r.filename.match(/(\d{8})/)
          return m ? m[1] : r.filename
        }
        cmp = extractDate(a).localeCompare(extractDate(b))
      } else if (sortBy === "size") {
        cmp = a.size_kb - b.size_kb
      } else {
        // type: sort by extension, then by name within same extension
        const extA = a.filename.includes(".") ? a.filename.split(".").pop()!.toLowerCase() : ""
        const extB = b.filename.includes(".") ? b.filename.split(".").pop()!.toLowerCase() : ""
        cmp = extA.localeCompare(extB)
        if (cmp === 0) cmp = a.filename.toLowerCase().localeCompare(b.filename.toLowerCase())
      }
      return sortDesc ? -cmp : cmp
    })

    return list
  }, [preSubfiltered, selectedSubfolder, sortBy, sortDesc, groupByFolder])

  // ── Derived: visible slice ─────────────────────────────────────────────────
  const visible = useMemo(() => filtered.slice(0, visibleCount), [filtered, visibleCount])

  // ── Derived: path → index in filtered (for shift-click) ──────────────────
  const filteredIndexMap = useMemo<Map<string, number>>(() => {
    const m = new Map<string, number>()
    filtered.forEach((r, i) => m.set(r.path, i))
    return m
  }, [filtered])

  // ── Active advanced filter count (for badge) ──────────────────────────────
  const activeAdvFilterCount = [
    advFilters.dateFrom !== null,
    advFilters.dateTo !== null,
    advFilters.gps !== "all",
    advFilters.camera !== "all",
    advFilters.sizeRange !== "all",
    advFilters.resolution !== "all",
  ].filter(Boolean).length

  // ── Reset visibleCount only when filter/sort params change (not on import/delete) ──
  const filterKey = filterStatus + sourceFilter + search + (selectedSubfolder ?? "") + sortBy + String(sortDesc) + String(groupByFolder) + JSON.stringify(advFilters)
  const prevFilterKey = useRef(filterKey)
  if (prevFilterKey.current !== filterKey) {
    prevFilterKey.current = filterKey
    setVisibleCount(32)
  }

  // ── Infinite scroll ────────────────────────────────────────────────────────
  useEffect(() => {
    const sentinel = sentinelRef.current
    if (!sentinel) return

    const observer = new IntersectionObserver(
      (entries) => {
        if (entries[0].isIntersecting && visibleCount < filtered.length) {
          setVisibleCount((c) => c + 32)
        }
      },
      { rootMargin: "400px" }
    )
    observer.observe(sentinel)
    return () => observer.disconnect()
  }, [visibleCount, filtered.length])

  // ── Keyboard shortcuts ─────────────────────────────────────────────────────
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      const tag = (e.target as HTMLElement).tagName
      if (tag === "INPUT" || tag === "TEXTAREA") return
      if (lightboxIndex !== null) return   // lightbox handles its own keys

      if (e.key === "Escape") {
        if (detail) { setDetail(null); return }
        if (batch.size > 0) { setBatch(new Set()); return }
      }

      if ((e.metaKey || e.ctrlKey) && e.key === "a") {
        e.preventDefault()
        handleSelectAll()
        return
      }

      if (e.key === "j" || e.key === "ArrowDown") {
        e.preventDefault()
        const idx = detail ? (filteredIndexMap.get(detail.path) ?? -1) : -1
        const next = filtered[Math.min(idx + 1, filtered.length - 1)]
        if (next) setDetail(next)
        return
      }

      if (e.key === "k" || e.key === "ArrowUp") {
        e.preventDefault()
        const idx = detail ? (filteredIndexMap.get(detail.path) ?? 0) : 0
        const prev = filtered[Math.max(idx - 1, 0)]
        if (prev) setDetail(prev)
        return
      }

      if (e.key === " " && detail) {
        e.preventDefault()
        handleSelect(detail.path)
        return
      }
    }
    window.addEventListener("keydown", onKey)
    return () => window.removeEventListener("keydown", onKey)
  }, [detail, filtered, filteredIndexMap, batch, lightboxIndex])

  // ── Lightbox ───────────────────────────────────────────────────────────────
  const lightboxPaths = useMemo(() => filtered.map((r) => r.path), [filtered])

  // ── Handlers (memoized so PhotoCard's React.memo skips re-renders on scroll) ──
  const handleOpenLightbox = useCallback((path: string) => {
    const idx = filteredIndexMap.get(path)
    if (idx !== undefined) setLightboxIndex(idx)
  }, [filteredIndexMap])

  const handleSelect = useCallback((path: string) => {
    const idx = filteredIndexMap.get(path) ?? -1
    if (idx >= 0) lastSelectedIndex.current = idx
    setBatch((prev) => {
      const next = new Set(prev)
      if (next.has(path)) {
        next.delete(path)
      } else {
        next.add(path)
      }
      return next
    })
  }, [filteredIndexMap])

  const handleShiftSelect = useCallback((index: number) => {
    const anchor = lastSelectedIndex.current
    if (anchor < 0) {
      const r = filtered[index]
      if (r) handleSelect(r.path)
      return
    }
    const start = Math.min(anchor, index)
    const end = Math.max(anchor, index)
    const toAdd = filtered.slice(start, end + 1).map((r) => r.path)
    lastSelectedIndex.current = index
    setBatch((prev) => {
      const next = new Set(prev)
      toAdd.forEach((p) => next.add(p))
      return next
    })
  }, [filtered, handleSelect])

  function handleSelectAll() {
    setBatch(new Set(filtered.map((r) => r.path)))
  }

  const handleView = useCallback((record: PhotoRecord) => {
    setDetail(record)
  }, [])

  function handleClose() {
    setDetail(null)
  }

  function addApplePhotos(r: PhotoRecord): PhotoRecord {
    const found_in = r.found_in && r.found_in !== "—" && !r.found_in.includes("apple_photos")
      ? `apple_photos, ${r.found_in}`
      : r.found_in && r.found_in !== "—"
      ? r.found_in
      : "apple_photos"
    return { ...r, apple_photos: "yes", found_in, safe_to_delete: "YES" }
  }

  function handleImported(path: string) {
    setRecords((prev) => prev.map((r) => (r.path === path ? addApplePhotos(r) : r)))
    setBatch((prev) => {
      const next = new Set(prev)
      next.delete(path)
      return next
    })
  }

  function handleImportedBatch(paths: string[]) {
    const set = new Set(paths)

    // If the detail panel is showing an imported photo, advance to the next
    // remaining photo so the user keeps their place in the list.
    if (detail && set.has(detail.path)) {
      const currentIdx = filteredIndexMap.get(detail.path) ?? -1
      const nextPhoto =
        filtered.slice(currentIdx + 1).find((r) => !set.has(r.path)) ??
        filtered.slice(0, currentIdx).reverse().find((r) => !set.has(r.path)) ??
        null
      setDetail(nextPhoto)
    }

    setRecords((prev) => prev.map((r) => (set.has(r.path) ? addApplePhotos(r) : r)))
    setBatch((prev) => {
      const next = new Set(prev)
      paths.forEach((p) => next.delete(p))
      return next
    })
  }

  function handleUploadedOnedrive(paths: string | string[]) {
    const list = Array.isArray(paths) ? paths : [paths]
    const set = new Set(list)

    // Advance the detail panel to the next non-uploaded photo (like import).
    if (detail && set.has(detail.path)) {
      const currentIdx = filteredIndexMap.get(detail.path) ?? -1
      const nextPhoto =
        filtered.slice(currentIdx + 1).find((r) => !set.has(r.path)) ??
        filtered.slice(0, currentIdx).reverse().find((r) => !set.has(r.path)) ??
        null
      setDetail(nextPhoto)
    }

    // onedrive → yes ⇒ found somewhere ⇒ safe to delete (no error case here).
    setRecords((prev) =>
      prev.map((r) =>
        set.has(r.path)
          ? { ...r, onedrive: "yes", found_in: r.found_in && r.found_in !== "—" ? `${r.found_in}, onedrive` : "onedrive", safe_to_delete: "YES" }
          : r
      )
    )
    setBatch((prev) => {
      const next = new Set(prev)
      list.forEach((p) => next.delete(p))
      return next
    })
    setToast(`${list.length} photo${list.length !== 1 ? "s" : ""} uploaded to OneDrive`)
  }

  function handleDeleted(paths: string[], message?: string) {
    const set = new Set(paths)
    setRecords((prev) => prev.filter((r) => !set.has(r.path)))
    setBatch((prev) => {
      const next = new Set(prev)
      paths.forEach((p) => next.delete(p))
      return next
    })
    if (message) setToast(message)
  }

  async function handleScanned(slug: string) {
    setScanOpen(false)
    setLoading(true)
    setError(null)
    try {
      const res = await listResults()
      setResults(res)
      setSelectedSlug(slug)
      const recs = await getResults(slug)
      setRecords(recs)
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load scan results")
    } finally {
      setLoading(false)
    }
  }

  async function handleOpenFinderResult(folder: string) {
    if (!folder) return
    try { await openInFinder(folder) } catch { /* best-effort */ }
  }

  async function handleRescanResult(slug: string, folder: string) {
    if (!folder) return
    setRescanLoading(true)
    setError(null)
    try {
      // Same options as the last scan of this folder. Old results (no stored
      // options): recursive, and OneDrive if the loaded records used it.
      const prev = results.find((r) => r.slug === slug)
      const recursive = prev?.recursive ?? true
      const onedrive = prev?.onedrive ?? (slug === selectedSlug && hasOnedrive)
      const result = await scanFolder(folder, recursive, onedrive)
      const recs = await getResults(result.slug)
      const res = await listResults()
      setResults(res)
      setSelectedSlug(result.slug)
      setRecords(recs)
    } catch (e) {
      setError(e instanceof Error ? e.message : "Re-scan failed")
    } finally {
      setRescanLoading(false)
    }
  }

  async function handleDeleteResult(slug: string) {
    try {
      await deleteResult(slug)
      const res = await listResults()
      setResults(res)
      if (slug === selectedSlug) {
        setSelectedSlug(res[0]?.slug ?? null)
        if (res[0]) {
          const recs = await getResults(res[0].slug)
          setRecords(recs)
        } else {
          setRecords([])
        }
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Delete failed")
    }
  }

  // ── Subfolder grouping for grid header injection ───────────────────────────
  type GridItem =
    | { type: "header"; subfolder: string; count: number }
    | { type: "record"; record: PhotoRecord }

  const gridItems = useMemo<GridItem[]>(() => {
    if (!groupByFolder) {
      return visible.map((r) => ({ type: "record" as const, record: r }))
    }
    const items: GridItem[] = []
    let lastSf: string | undefined = undefined
    for (const r of visible) {
      const sf = r._subfolder ?? ""
      if (sf !== lastSf) {
        lastSf = sf
        const count = subfolderMap.get(sf) ?? 0
        items.push({ type: "header", subfolder: sf, count })
      }
      items.push({ type: "record", record: r })
    }
    return items
  }, [visible, groupByFolder, subfolderMap])

  // ── Metric cards ───────────────────────────────────────────────────────────
  const topbarMetrics = [
    {
      label: "total",
      value: stats.total.toLocaleString(),
      color: "#e2e8f0",
    },
    {
      label: "safe to delete",
      value: `${stats.yes.toLocaleString()} · ${stats.yesGB.toFixed(2)} GB`,
      color: "#10b981",
    },
    {
      label: "keep",
      value: stats.no.toLocaleString(),
      color: "#f43f5e",
    },
    {
      label: "check",
      value: stats.maybe.toLocaleString(),
      color: "#f59e0b",
    },
  ]

  // ── Render ─────────────────────────────────────────────────────────────────
  return (
    <div className="flex h-screen overflow-hidden" style={{ background: "#060a10", color: "#e2e8f0", fontFamily: "-apple-system, 'SF Pro Text', system-ui, sans-serif" }}>
      {/* Sidebar */}
      <Sidebar
        results={results}
        selectedSlug={selectedSlug}
        onSelectSlug={(slug) => setSelectedSlug(slug)}
        filterStatus={filterStatus}
        onFilterStatus={setFilterStatus}
        sourceFilter={sourceFilter}
        onSourceFilter={setSourceFilter}
        showSourceFilter={hasOnedrive}
        sourceCounts={sourceCounts}
        search={search}
        onSearch={setSearch}
        sortBy={sortBy}
        onSortBy={setSortBy}
        sortDesc={sortDesc}
        onSortDesc={setSortDesc}
        groupByFolder={groupByFolder}
        onGroupByFolder={setGroupByFolder}
        subfolders={subfolderMap}
        selectedSubfolder={selectedSubfolder}
        onSelectSubfolder={setSelectedSubfolder}
        onScanClick={() => setScanOpen(true)}
        onRescanResult={handleRescanResult}
        onOpenFinderResult={handleOpenFinderResult}
        onDeleteResult={handleDeleteResult}
        onShowLogs={() => setShowLogs(true)}
        onOpenAdvFilters={() => setShowAdvFilters(true)}
        activeAdvFilterCount={activeAdvFilterCount}
        stats={stats}
      />

      {/* Main area */}
      <div className="flex-1 flex flex-col overflow-hidden ml-[260px]">

        {/* Topbar */}
        <div
          className="px-6 py-4 flex items-center gap-4 shrink-0"
          style={{ borderBottom: "1px solid #1a2840" }}
        >
          {/* Metric cards */}
          <div className="flex items-center gap-3 flex-1 min-w-0">
            {topbarMetrics.map((m) => (
              <div
                key={m.label}
                className="flex flex-col rounded-lg px-3 py-2"
                style={{ background: "#0d1625" }}
              >
                <span className="text-base font-semibold leading-tight" style={{ color: m.color }}>
                  {m.value}
                </span>
                <span className="text-xs leading-tight" style={{ color: "#4a6080" }}>
                  {m.label}
                </span>
              </div>
            ))}
          </div>

          {/* Right: export / loading / error */}
          <div className="shrink-0 flex items-center gap-2">
            {selectedSlug && filtered.length > 0 && (
              <button
                type="button"
                onClick={() => {
                  const tag = filterStatus === "ALL" ? "all" : filterStatus.toLowerCase()
                  const day = new Date().toISOString().slice(0, 10)
                  downloadCsv(filtered, `${selectedSlug}-${tag}-${day}.csv`)
                }}
                title={`Export the ${filtered.length.toLocaleString()} file(s) currently shown (filters applied) as CSV`}
                className="flex items-center gap-1.5 rounded-lg px-3 py-2 text-xs font-medium transition-colors duration-150 hover:bg-[#13203a]"
                style={{ background: "#0d1625", color: "#94a3b8" }}
              >
                <Download size={13} />
                Export CSV ({filtered.length.toLocaleString()})
              </button>
            )}
            {loading && (
              <div className="flex items-center gap-1.5" style={{ color: "#4a6080" }}>
                <Loader2 size={14} className="animate-spin" />
                <span className="text-xs">Loading…</span>
              </div>
            )}
            {error && (
              <span className="text-xs" style={{ color: "#f43f5e" }}>
                {error}
              </span>
            )}
          </div>
        </div>

        {/* Grid area */}
        <div className="flex-1 overflow-y-auto px-6 py-4 relative">

          {/* Loading state */}
          {loading && (
            <div className="flex flex-col items-center justify-center h-64 gap-3">
              <Loader2 size={36} className="animate-spin" style={{ color: "#3b82f6" }} />
              <span className="text-sm" style={{ color: "#4a6080" }}>Loading…</span>
            </div>
          )}

          {/* Rescan overlay — fixed so it covers the whole main area regardless of scroll */}
          {rescanLoading && (
            <div
              className="fixed inset-y-0 left-[260px] right-0 z-20 flex flex-col items-center justify-center gap-4"
              style={{ background: "rgba(6,10,16,0.85)", backdropFilter: "blur(4px)" }}
            >
              <div
                className="flex flex-col items-center gap-4 rounded-2xl px-10 py-8"
                style={{ background: "#0d1625", border: "1px solid #1a2840" }}
              >
                <Loader2 size={40} className="animate-spin" style={{ color: "#3b82f6" }} />
                <span className="text-sm font-medium" style={{ color: "#94a3b8" }}>
                  Re-scanning folder…
                </span>
                <span className="text-xs" style={{ color: "#4a6080" }}>
                  This may take a minute for large libraries
                </span>
              </div>
            </div>
          )}

          {/* Files gone since the previous scan, outside the app */}
          {!loading && selectedSlug && (() => {
            const current = results.find((r) => r.slug === selectedSlug)
            return current ? (
              <VanishedBanner
                result={current}
                onDismissed={() => { listResults().then(setResults).catch(() => {}) }}
              />
            ) : null
          })()}

          {/* Scanned folder now holds no photo at all */}
          {!loading && selectedSlug && records.length === 0 && !error && (
            <div className="flex flex-col items-center justify-center h-48 gap-3">
              <span className="text-3xl" aria-hidden>🗂️</span>
              <p style={{ color: "#4a6080" }} className="text-sm">
                Ce dossier ne contient plus aucune photo.
              </p>
            </div>
          )}

          {/* No slug selected */}
          {!loading && !selectedSlug && (
            <div className="flex flex-col items-center justify-center h-64 gap-3">
              <span className="text-3xl" aria-hidden>📁</span>
              <p style={{ color: "#4a6080" }} className="text-sm">
                Select a result file or scan a folder
              </p>
            </div>
          )}

          {/* Slug selected but no results for current filter */}
          {!loading && selectedSlug && filtered.length === 0 && records.length > 0 && (
            <div className="flex flex-col items-center justify-center h-64 gap-3">
              <span className="text-3xl" aria-hidden>🔍</span>
              <p style={{ color: "#4a6080" }} className="text-sm">
                No photos match the current filter
              </p>
            </div>
          )}

          {/* Slug selected, records loaded, show grid */}
          {!loading && selectedSlug && filtered.length > 0 && (
            <>
              <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 xl:grid-cols-6 gap-3">
                {gridItems.map((item, idx) => {
                  if (item.type === "header") {
                    return (
                      <div
                        key={`header-${item.subfolder}-${idx}`}
                        className="col-span-full flex items-center gap-2 pt-2 pb-1"
                      >
                        <span style={{ color: "#4a6080" }}>📁</span>
                        <span className="text-sm font-medium" style={{ color: "#94a3b8" }}>
                          {item.subfolder || "Root"}
                        </span>
                        <span
                          className="text-xs rounded px-1.5 py-0.5"
                          style={{ background: "#1a2840", color: "#4a6080" }}
                        >
                          {item.count}
                        </span>
                        <div className="flex-1 h-px" style={{ background: "#1a2840" }} />
                      </div>
                    )
                  }
                  const r = item.record
                  return (
                    <PhotoCard
                      key={r.path}
                      record={r}
                      index={filteredIndexMap.get(r.path) ?? -1}
                      selected={batch.has(r.path)}
                      onSelect={handleSelect}
                      onShiftSelect={handleShiftSelect}
                      onView={handleView}
                      onOpenLightbox={handleOpenLightbox}
                      thumbnailUrl={thumbnailUrl(r.path)}
                      showSource={hasOnedrive}
                    />
                  )
                })}
              </div>

              {/* Infinite scroll sentinel */}
              <div ref={sentinelRef} className="h-4" />

              {/* Footer when all loaded */}
              {visibleCount >= filtered.length && (
                <p
                  className="text-center text-xs py-6"
                  style={{ color: "#4a6080" }}
                >
                  — {filtered.length} photos —
                </p>
              )}
            </>
          )}
        </div>
      </div>

      {/* Detail panel */}
      <DetailPanel
        record={detail}
        slug={selectedSlug ?? ""}
        onClose={handleClose}
        onImported={handleImported}
        onUploadedOnedrive={handleUploadedOnedrive}
        onOpenLightbox={handleOpenLightbox}
      />

      {/* Batch bar */}
      {batch.size > 0 && (
        <BatchBar
          batch={batch}
          records={records}
          slug={selectedSlug ?? ""}
          onClear={() => setBatch(new Set())}
          onDeleted={handleDeleted}
          onImported={handleImportedBatch}
          onUploadedOnedrive={handleUploadedOnedrive}
          onSelectAll={handleSelectAll}
        />
      )}

      {/* Scan dialog */}
      <ScanDialog
        open={scanOpen}
        onClose={() => setScanOpen(false)}
        onScanned={handleScanned}
      />

      {/* Toast */}
      {toast && <Toast message={toast} onDismiss={() => setToast(null)} />}

      {/* Advanced filter modal */}
      {showAdvFilters && (
        <AdvancedFilterModal
          filters={advFilters}
          onChange={setAdvFilters}
          onClose={() => setShowAdvFilters(false)}
        />
      )}

      {/* Log panel */}
      {showLogs && <LogPanel onClose={() => setShowLogs(false)} />}

      {/* Lightbox */}
      {lightboxIndex !== null && (
        <Lightbox
          paths={lightboxPaths}
          index={lightboxIndex}
          onChangeIndex={setLightboxIndex}
          onClose={() => setLightboxIndex(null)}
        />
      )}
    </div>
  )
}
