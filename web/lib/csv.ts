import type { PhotoRecord } from "./types"

const COLUMNS: [header: string, get: (r: PhotoRecord) => unknown][] = [
  ["status", (r) => r.safe_to_delete],
  ["filename", (r) => r.filename],
  ["subfolder", (r) => r._subfolder],
  ["path", (r) => r.path],
  ["apple_photos", (r) => r.apple_photos],
  ["onedrive", (r) => r.onedrive],
  ["match_confidence", (r) => r.match_confidence],
  ["match_reason", (r) => r.match_reason],
  ["size_kb", (r) => r.size_kb],
  ["capture_date", (r) => r.datetime_original],
  ["width", (r) => r.width],
  ["height", (r) => r.height],
]

function cell(v: unknown): string {
  let s = v === null || v === undefined ? "" : String(v)
  // Neutralise spreadsheet formulas (CSV injection) in file names.
  if (/^[=+@\t\r]/.test(s)) s = "'" + s
  return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
}

export type CsvColumns<T> = [header: string, get: (r: T) => unknown][]

export function rowsToCsv<T>(columns: CsvColumns<T>, rows: T[]): string {
  const lines = [columns.map(([h]) => h).join(",")]
  for (const r of rows) lines.push(columns.map(([, get]) => cell(get(r))).join(","))
  return lines.join("\r\n") + "\r\n"
}

export function recordsToCsv(records: PhotoRecord[]): string {
  return rowsToCsv(COLUMNS, records)
}

/** Download as a file. UTF-8 BOM so Excel/Numbers keep accents (é, ü). */
export function downloadCsv(records: PhotoRecord[], filename: string): void {
  downloadText(recordsToCsv(records), filename)
}

export function downloadText(csv: string, filename: string): void {
  const blob = new Blob(["﻿" + csv], { type: "text/csv;charset=utf-8" })
  const url = URL.createObjectURL(blob)
  const a = document.createElement("a")
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
