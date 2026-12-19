"use client"

import { useEffect, useState } from "react"
import { AlertTriangle, ChevronDown, ChevronUp, Download, X } from "lucide-react"
import { dismissVanished, getVanished } from "@/lib/api"
import { downloadText, rowsToCsv, type CsvColumns } from "@/lib/csv"
import type { ResultFile, VanishedRecord } from "@/lib/types"

// Files the previous scan saw that are gone now, and not through the app
// (trash/move from the app removes them from the result first). Red when some
// were not confirmed backed up: that is a possible loss to check right away.

const CSV: CsvColumns<VanishedRecord> = [
  ["status_at_last_scan", (r) => r.safe_to_delete],
  ["filename", (r) => r.filename],
  ["path", (r) => r.path],
  ["found_in", (r) => r.found_in],
  ["size_kb", (r) => r.size_kb],
  ["capture_date", (r) => r.datetime_original],
]

function frDate(iso: string): string {
  if (!iso) return "le scan précédent"
  const d = new Date(iso)
  return isNaN(d.getTime())
    ? iso
    : "le scan du " + d.toLocaleString("fr-CA", { dateStyle: "medium", timeStyle: "short" })
}

export default function VanishedBanner({
  result,
  onDismissed,
}: {
  result: ResultFile
  onDismissed: () => void
}) {
  const [open, setOpen] = useState(false)
  const [records, setRecords] = useState<VanishedRecord[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  const count = result.vanished ?? 0
  const unbacked = result.vanished_unbacked ?? 0

  useEffect(() => {
    setOpen(false)
    setRecords(null)
    setError(null)
  }, [result.slug, count])

  if (!count) return null

  async function load(): Promise<VanishedRecord[]> {
    if (records) return records
    const v = await getVanished(result.slug)
    // Not backed up first: those are the ones to look for.
    const order = { NO: 0, MAYBE: 1, YES: 2 } as const
    const sorted = [...v.records].sort(
      (a, b) => order[a.safe_to_delete] - order[b.safe_to_delete] || a.path.localeCompare(b.path)
    )
    setRecords(sorted)
    return sorted
  }

  async function toggle() {
    setError(null)
    try {
      if (!open) await load()
      setOpen(!open)
    } catch (e) {
      setError(e instanceof Error ? e.message : "Chargement impossible")
    }
  }

  async function exportCsv() {
    try {
      const rows = await load()
      const day = new Date().toISOString().slice(0, 10)
      downloadText(rowsToCsv(CSV, rows), `${result.slug}-disparus-${day}.csv`)
    } catch (e) {
      setError(e instanceof Error ? e.message : "Export impossible")
    }
  }

  async function dismiss() {
    try {
      await dismissVanished(result.slug)
      onDismissed()
    } catch (e) {
      setError(e instanceof Error ? e.message : "Échec")
    }
  }

  const danger = unbacked > 0
  const color = danger ? "#f43f5e" : "#f59e0b"

  return (
    <div
      className="mb-4 rounded-xl px-4 py-3 text-sm"
      style={{ background: danger ? "rgba(244,63,94,0.08)" : "rgba(245,158,11,0.08)", border: `1px solid ${color}55` }}
    >
      <div className="flex items-start gap-3">
        <AlertTriangle size={18} style={{ color, flexShrink: 0, marginTop: 2 }} />
        <div className="flex-1 min-w-0">
          <p style={{ color: "#e2e8f0" }}>
            <b>{count.toLocaleString()} fichier{count > 1 ? "s ont" : " a"} disparu</b> de ce dossier depuis{" "}
            {frDate(result.vanished_since ?? "")}, sans passer par Photo Checker.
          </p>
          <p className="mt-0.5 text-xs" style={{ color: danger ? "#fda4af" : "#94a3b8" }}>
            {danger
              ? <>{unbacked.toLocaleString()} n&apos;étai{unbacked > 1 ? "ent" : "t"} confirmé{unbacked > 1 ? "s" : ""} sauvegardé{unbacked > 1 ? "s" : ""} nulle part (NO ou MAYBE) : vérifiez la Corbeille, la corbeille OneDrive et vos sauvegardes.</>
              : <>Tous étaient sauvegardés (YES) lors du scan précédent.</>}
          </p>
          {error && <p className="mt-1 text-xs" style={{ color: "#f43f5e" }}>{error}</p>}
        </div>
        <div className="flex items-center gap-1 shrink-0">
          <button type="button" onClick={toggle}
            className="flex items-center gap-1 rounded-lg px-2 py-1 text-xs hover:bg-white/5" style={{ color: "#cbd5e1" }}>
            {open ? <ChevronUp size={13} /> : <ChevronDown size={13} />} {open ? "Masquer la liste" : "Voir la liste"}
          </button>
          <button type="button" onClick={exportCsv} title="Exporter la liste en CSV"
            className="flex items-center gap-1 rounded-lg px-2 py-1 text-xs hover:bg-white/5" style={{ color: "#cbd5e1" }}>
            <Download size={13} /> CSV
          </button>
          <button type="button" onClick={dismiss} title="J'ai vu : ne plus afficher (jusqu'au prochain scan)"
            className="flex items-center gap-1 rounded-lg px-2 py-1 text-xs hover:bg-white/5" style={{ color: "#94a3b8" }}>
            <X size={13} /> Vu
          </button>
        </div>
      </div>
      {open && records && (
        <div className="mt-3 max-h-64 overflow-y-auto rounded-lg" style={{ background: "#080e1a" }}>
          <table className="w-full text-xs">
            <tbody>
              {records.map((r) => (
                <tr key={r.path} style={{ borderBottom: "1px solid #1a2840" }}>
                  <td className="px-3 py-1.5 font-medium" style={{
                    color: r.safe_to_delete === "YES" ? "#10b981" : r.safe_to_delete === "MAYBE" ? "#f59e0b" : "#f43f5e",
                    width: "4.5rem",
                  }}>{r.safe_to_delete}</td>
                  <td className="px-3 py-1.5" style={{ color: "#e2e8f0" }}>{r.filename}</td>
                  <td className="px-3 py-1.5 truncate max-w-0 w-1/2" style={{ color: "#4a6080" }} title={r.path}>{r.path}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
