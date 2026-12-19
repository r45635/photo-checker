import type { ApplePhotoInfo, ExifInfo, PhotoRecord, ResultFile, VanishedRecord } from "./types"

// Production bundle is served by the FastAPI backend itself, so API calls are
// relative ("") and work on whatever host/port the backend picked. In `next dev`
// (UI on :3000), web/.env.development points NEXT_PUBLIC_API_URL at the backend.
// `||` not `??`: Next does not inline an empty variable, so it arrives undefined.
export const BASE = process.env.NEXT_PUBLIC_API_URL || ""

async function throwIfNotOk(res: Response): Promise<void> {
  if (!res.ok) {
    const text = await res.text()
    try {
      const json = JSON.parse(text)
      throw new Error(json.detail ?? text)
    } catch (e) {
      if (e instanceof SyntaxError) throw new Error(text)
      throw e
    }
  }
}

export async function listResults(): Promise<ResultFile[]> {
  const res = await fetch(`${BASE}/api/results`)
  await throwIfNotOk(res)
  return res.json()
}

export async function deleteResult(slug: string): Promise<void> {
  const res = await fetch(`${BASE}/api/results/${encodeURIComponent(slug)}`, { method: "DELETE" })
  await throwIfNotOk(res)
}

export async function getVanished(slug: string): Promise<{ since: string; records: VanishedRecord[] }> {
  const res = await fetch(`${BASE}/api/results/${encodeURIComponent(slug)}/vanished`)
  await throwIfNotOk(res)
  return res.json()
}

export async function dismissVanished(slug: string): Promise<void> {
  const res = await fetch(`${BASE}/api/results/${encodeURIComponent(slug)}/vanished/dismiss`, { method: "POST" })
  await throwIfNotOk(res)
}

export async function getResults(slug: string): Promise<PhotoRecord[]> {
  const res = await fetch(`${BASE}/api/results/${encodeURIComponent(slug)}`)
  await throwIfNotOk(res)
  return res.json()
}

// Bump when thumbnail rendering changes (e.g. EXIF orientation) to bust the
// browser's cached thumbnails, whose URL would otherwise stay identical.
const THUMB_VERSION = "2"

export function thumbnailUrl(path: string, size?: number): string {
  return BASE + "/api/thumbnail?path=" + encodeURIComponent(path) + "&size=" + (size ?? 400) + "&v=" + THUMB_VERSION
}

export function videoUrl(path: string): string {
  return BASE + "/api/video?path=" + encodeURIComponent(path)
}

export function appleThumbnailUrl(filename: string, backupPath?: string, size?: number): string {
  let url = BASE + "/api/apple-thumbnail?filename=" + encodeURIComponent(filename) + "&size=" + (size ?? 400)
  if (backupPath) url += "&path=" + encodeURIComponent(backupPath)
  return url + "&v=" + THUMB_VERSION
}

export async function getAppleInfo(filename: string, backupPath?: string): Promise<ApplePhotoInfo | null> {
  let url = `${BASE}/api/apple-info?filename=${encodeURIComponent(filename)}`
  if (backupPath) url += "&path=" + encodeURIComponent(backupPath)
  const res = await fetch(url)
  if (res.status === 404) return null
  await throwIfNotOk(res)
  return res.json()
}

export async function scanFolder(
  folder: string,
  recursive: boolean,
  onedrive: boolean = false,
  onProgress?: (current: number, total: number, file: string) => void,
  // undefined/null = automatic (server refreshes the OneDrive index when stale)
  refreshOnedrive: boolean | null = null
): Promise<{ slug: string; output: string }> {
  const res = await fetch(`${BASE}/api/scan`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ folder, recursive, onedrive, refresh_onedrive: refreshOnedrive }),
  })

  if (!res.ok) {
    const text = await res.text()
    try {
      const j = JSON.parse(text)
      throw new Error(j.detail ?? text)
    } catch (e) {
      if (e instanceof SyntaxError) throw new Error(text)
      throw e
    }
  }

  const reader = res.body!.getReader()
  const decoder = new TextDecoder()
  let buffer = ""

  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const lines = buffer.split("\n")
    buffer = lines.pop() ?? ""
    for (const line of lines) {
      if (!line.startsWith("data: ")) continue
      const data = JSON.parse(line.slice(6))
      if (data.type === "progress" && onProgress) {
        onProgress(data.current, data.total, data.file)
      } else if (data.type === "done") {
        return { slug: data.slug, output: data.output ?? "" }
      } else if (data.type === "error") {
        throw new Error(data.detail)
      }
    }
  }
  throw new Error("Scan stream ended unexpectedly")
}

export async function importPhoto(path: string): Promise<void> {
  const res = await fetch(`${BASE}/api/import`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path }),
  })
  await throwIfNotOk(res)
}

export async function patchRecord(slug: string, filename: string): Promise<void> {
  const res = await fetch(`${BASE}/api/patch`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ slug, filename }),
  })
  await throwIfNotOk(res)
}

// Persist an Apple-Photos import for one or more files, matched by path.
export async function patchImportedBatch(slug: string, paths: string[]): Promise<void> {
  const res = await fetch(`${BASE}/api/patch-imported`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ slug, paths }),
  })
  await throwIfNotOk(res)
}

// force: required by the server for any photo that is not YES; send it only
// after the user has explicitly confirmed (typed DELETE).
export async function deletePhotos(
  paths: string[],
  slug: string,
  force = false
): Promise<{ deleted: number; errors: any[] }> {
  const res = await fetch(`${BASE}/api/delete`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ paths, slug, force }),
  })
  await throwIfNotOk(res)
  return res.json()
}

export async function movePhotos(
  paths: string[],
  dest: string,
  slug: string
): Promise<{ moved: number; errors: any[] }> {
  const res = await fetch(`${BASE}/api/move`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ paths, dest, slug }),
  })
  await throwIfNotOk(res)
  return res.json()
}

export async function openInFinder(path: string): Promise<void> {
  const res = await fetch(`${BASE}/api/open-finder`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path }),
  })
  await throwIfNotOk(res)
}

export async function openInPhotos(uuid: string): Promise<void> {
  const res = await fetch(`${BASE}/api/open-photos`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ uuid }),
  })
  await throwIfNotOk(res)
}

export async function getExif(path: string): Promise<ExifInfo | null> {
  try {
    const r = await fetch(`${BASE}/api/exif?path=${encodeURIComponent(path)}`)
    return r.ok ? r.json() : null
  } catch {
    return null
  }
}

export async function pickFolder(): Promise<string> {
  const res = await fetch(`${BASE}/api/pick-folder`)
  if (!res.ok) return ""
  const data = await res.json()
  return data.path ?? ""
}

// ── OneDrive (via rclone) ─────────────────────────────────────────────────────

export interface OnedriveStatus {
  rclone_installed: boolean
  remotes: string[]
  remote: string | null
  path: string
  configured: boolean
  index: { fetched_at: string; age_hours: number; count: number; paths: string[] } | null
  auto_refresh_hours: number
}

export async function getNotificationsState(): Promise<string> {
  try {
    const res = await fetch(`${BASE}/api/notifications`)
    if (!res.ok) return "unknown"
    return (await res.json()).state ?? "unknown"
  } catch {
    return "unknown"
  }
}

export async function getOnedriveStatus(): Promise<OnedriveStatus> {
  const res = await fetch(`${BASE}/api/onedrive/status`)
  await throwIfNotOk(res)
  return res.json()
}

export async function saveOnedriveConfig(remote: string, path: string = ""): Promise<void> {
  const res = await fetch(`${BASE}/api/onedrive/config`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ remote, path }),
  })
  await throwIfNotOk(res)
}

export async function refreshOnedrive(): Promise<{ ok: boolean; count: number }> {
  const res = await fetch(`${BASE}/api/onedrive/refresh`, { method: "POST" })
  await throwIfNotOk(res)
  return res.json()
}

// One-time OneDrive login via the bundled/PATH rclone (opens the browser).
// Blocks until the login completes (or times out), so no per-request timeout.
export async function connectOnedrive(): Promise<{ status: string }> {
  const res = await fetch(`${BASE}/api/onedrive/connect`, { method: "POST" })
  await throwIfNotOk(res)
  return res.json()
}

export async function uploadToOnedrive(
  paths: string[],
  slug: string,
  onProgress?: (current: number, total: number, file: string) => void
): Promise<{ uploaded: string[]; errors: { path: string; error: string }[]; dest: string }> {
  const res = await fetch(`${BASE}/api/onedrive/upload`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ paths, slug }),
  })
  await throwIfNotOk(res)

  const reader = res.body!.getReader()
  const decoder = new TextDecoder()
  let buffer = ""

  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const lines = buffer.split("\n")
    buffer = lines.pop() ?? ""
    for (const line of lines) {
      if (!line.startsWith("data: ")) continue
      const data = JSON.parse(line.slice(6))
      if (data.type === "progress" && onProgress) {
        onProgress(data.current, data.total, data.file)
      } else if (data.type === "done") {
        return { uploaded: data.uploaded ?? [], errors: data.errors ?? [], dest: data.dest ?? "" }
      } else if (data.type === "error") {
        throw new Error(data.detail)
      }
    }
  }
  throw new Error("Upload stream ended unexpectedly")
}
