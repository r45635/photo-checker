export interface PhotoRecord {
  filename: string
  path: string
  size_kb: number
  apple_photos: string      // "yes" | "no" | "error" | "skipped"
  google_photos: string
  onedrive: string
  found_in: string          // "apple_photos" | "google_photos" | "onedrive" | ""
  safe_to_delete: "YES" | "NO" | "MAYBE"
  _subfolder: string        // "" for root level files
  width?: number | null
  height?: number | null
  match_confidence?: "high" | "medium" | "low" | "none" | "unknown"
  match_reason?: string
  onedrive_match?: "size" | "name" | "unknown" | null  // how a OneDrive name hit was confirmed
  status_reason?: string    // why YES / MAYBE / NO (server-side rule)
  apple_name?: string | null  // name it has in Photos when found renamed (size + capture time)
  is_cloud_only?: boolean
  datetime_original?: string | null
  has_gps?: boolean
  has_camera?: boolean
}

export interface ResultFile {
  slug: string
  name: string
  mtime: number        // Unix timestamp
  scan_date: string    // ISO datetime of the last scan, empty string if unknown
  folder: string       // actual folder that was scanned
  total: number
  yes: number
  no: number
  maybe: number
  size_yes_mb: number
  recursive?: boolean | null       // options of the last scan (null for old results)
  onedrive?: boolean | null
  onedrive_index_at?: string | null
  vanished?: number                // files of the previous scan gone outside the app
  vanished_unbacked?: number       // … of which NO / MAYBE (not confirmed backed up)
  vanished_since?: string          // ISO date of the scan they were last seen in
}

export interface VanishedRecord {
  filename: string
  path: string
  size_kb: number
  safe_to_delete: "YES" | "NO" | "MAYBE"
  found_in: string
  datetime_original?: string | null
}

export interface ApplePhotoInfo {
  uuid: string | null
  date: string | null
  albums: string[]
  keywords: string[]
  favorite: boolean
  ismissing: boolean
  iscloudasset: boolean
  has_local_copy: boolean
}

export interface ExifInfo {
  width: number | null
  height: number | null
  datetime_original: string | null
  make: string | null
  model: string | null
  lens_make: string | null
  lens_model: string | null
  f_number: number | null
  exposure_time: string | null
  iso: number | null
  focal_length: number | null
  focal_length_35mm: number | null
  flash: boolean | null
  gps_lat: number | null
  gps_lon: number | null
  gps_alt: number | null
  duration_sec: number | null
  codec: string | null
}

export type FilterStatus = "ALL" | "YES" | "NO" | "MAYBE"
export type SourceFilter = "all" | "both" | "apple" | "onedrive" | "neither"
export type SortBy = "name" | "date" | "size" | "type"

export interface AdvancedFilters {
  dateFrom: string | null
  dateTo: string | null
  gps: "all" | "with" | "without"
  camera: "all" | "with" | "without"
  sizeRange: "all" | "xs" | "sm" | "md" | "lg"
  resolution: "all" | "low" | "hd" | "4k"
}

export const DEFAULT_ADVANCED_FILTERS: AdvancedFilters = {
  dateFrom: null,
  dateTo: null,
  gps: "all",
  camera: "all",
  sizeRange: "all",
  resolution: "all",
}

export interface BatchAction {
  type: "delete" | "import" | "force_delete" | "move"
  step: 1 | 2
  destFolder?: string
}

/** Why a record is MAYBE — shown as a tooltip on the badge/card. */
export function maybeReason(r: PhotoRecord): string | undefined {
  if (r.safe_to_delete !== "MAYBE") return undefined
  if (r.status_reason) return r.status_reason
  if (r.match_confidence === "low") return `${r.match_reason ?? "Same name, different photo"} — verify before deleting`
  return "Found in at least one source, but a check errored — verify before deleting"
}

/** Uploadable to OneDrive: absent there, or only a same-name file of another size. */
export function canUploadToOneDrive(r: PhotoRecord): boolean {
  return r.onedrive === "no" || (r.onedrive === "yes" && r.onedrive_match === "name")
}
