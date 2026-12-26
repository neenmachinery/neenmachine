import { readJson } from '../api'

// The artifacts service's data: types, checks and URLs, shared by the artifacts pages and previews elsewhere.

export type Crumb = { id: string; name: string }
// `folder_path` is attached only on everywhere search matches: the folders that hold this folder, top first.
export type Folder = Crumb & { parent_id: string | null; created_at: string; folder_path?: Crumb[] }
type InertKind = 'image' | 'audio' | 'video' | 'pdf' | 'text' | 'markdown' | 'json' | 'csv' | 'other'

export type Artifact = ({ kind: InertKind } | { kind: 'html'; preview_url: string }) & {
  id: string
  name: string
  mime: string
  size: number
  sha256: string
  created_at: string
  folder_id: string | null
  // Only on results of a search everywhere: the folders that hold the file, top first.
  folder_path?: Crumb[]
  raw_url: string
  download_url: string
}

// A search pages its folders like its files (folder_total of them); a folder listing has all its child folders.
export type Listing = { folders: Folder[]; folder_total: number; path: Crumb[]; items: Artifact[]; total: number }

export const api = '/artifacts/api'
export const pageSize = 50

const isCrumbs = (body: any) => Array.isArray(body) && body.every((crumb) => typeof crumb?.id === 'string' && typeof crumb?.name === 'string')
const isFolder = (body: any) => typeof body?.id === 'string' && typeof body?.name === 'string' &&
  (body.folder_path === undefined || isCrumbs(body.folder_path))
export const isArtifact = (body: any) => typeof body?.id === 'string' && typeof body?.name === 'string' && typeof body?.raw_url === 'string' && typeof body?.size === 'number' && typeof body?.sha256 === 'string' &&
  (body.kind !== 'html' || typeof body.preview_url === 'string')
const isListing = (body: any) => Array.isArray(body?.items) && body.items.every(isArtifact) && typeof body?.total === 'number' &&
  Array.isArray(body?.folders) && body.folders.every(isFolder) && Number.isSafeInteger(body.folder_total) && isCrumbs(body?.path)

// The listing of one folder ('' is the root). A search everywhere looks in every folder instead.
// null when the folder does not exist.
// `publishable` keeps only the files a page can be published from (HTML, ZIP).
export async function list(folder: string, q: string, everywhere: boolean, offset: number, limit = pageSize, signal?: AbortSignal, publishable = false): Promise<Listing | null> {
  const params = new URLSearchParams({ folder, q, limit: String(limit), offset: String(offset) })
  if (everywhere) params.set('everywhere', '1')
  if (publishable) params.set('publishable', '1')
  const response = await fetch(`${api}/files?${params}`, { signal, cache: 'no-store' })
  return response.status === 404 ? null : readJson(response, isListing)
}

// One delete: a file, or a folder with what was active inside it. Earlier deletes inside stay their own entries.
export type TrashEntry = {
  id: string; root_type: 'file' | 'folder'; root_id: string; name: string; kind?: Artifact['kind']
  deleted_at: string; path: Crumb[]; folders: number; files: number; size: number
}
// Where a restore put its file or folder; a folder is renamed only when its name was taken there.
export type Restored = { root_type: 'file' | 'folder'; id: string; name: string; renamed_from: string | null; parent_id: string | null; path: Crumb[] }

export const isTrashEntry = (body: any): body is TrashEntry => typeof body?.id === 'string' && ['file', 'folder'].includes(body.root_type) &&
  typeof body.root_id === 'string' && typeof body.name === 'string' && typeof body.deleted_at === 'string' &&
  isCrumbs(body.path) && [body.folders, body.files, body.size].every(Number.isSafeInteger)
export const isRestored = (body: any): body is Restored => typeof body?.id === 'string' && ['file', 'folder'].includes(body.root_type) &&
  typeof body.name === 'string' && (body.renamed_from === null || typeof body.renamed_from === 'string') &&
  (body.parent_id === null || typeof body.parent_id === 'string') && isCrumbs(body.path)

export const trashUrl = '/artifacts?view=trash'
export const folderUrl = (id: string | null | undefined) => (id ? `/artifacts?folder=${encodeURIComponent(id)}` : '/artifacts')
// A folder's list with one row selected: the file or folder the user came from.
export const selectIn = (folder: string | null | undefined, row: string) => `${folderUrl(folder)}${folder ? '&' : '?'}id=${encodeURIComponent(row)}`
export const restoredUrl = ({ root_type, id, parent_id }: Restored) => selectIn(parent_id, root_type === 'folder' ? `folder-${id}` : id)

type Typed = Pick<Artifact, 'name' | 'mime' | 'kind'>
export const isTsv = ({ name, mime }: Typed) => /\.tsv$/i.test(name) || mime === 'text/tab-separated-values'

// A file's kind from its name alone, for a file not loaded yet (an activity row). The service decides from the
// stored type, so a file with an unusual extension can show another kind once it loads.
const kinds: [Artifact['kind'], string][] = [
  ['image', 'png jpg jpeg gif webp avif svg heic bmp ico'], ['audio', 'mp3 wav m4a aac ogg oga flac opus'], ['video', 'mp4 m4v mov webm mkv'],
  ['pdf', 'pdf'], ['html', 'html htm'], ['markdown', 'md markdown'], ['json', 'json'], ['csv', 'csv'],
  ['text', 'txt log text tsv yaml yml toml ini cfg conf sh py ts tsx js jsx mjs css sql go rs rb java c h cpp swift kt lua diff patch xml tex'],
]
const kindOf = new Map(kinds.flatMap(([kind, extensions]) => extensions.split(' ').map((extension) => [extension, kind] as const)))
export const kindOfName = (name: string) => kindOf.get(/\.(\w{1,8})$/.exec(name)?.[1].toLowerCase() ?? '') ?? 'other'

// The type label of a file: its kind, or the extension for other files.
export const kindLabel = (item: Typed) => (isTsv(item) ? 'tsv' : item.kind === 'other' ? /\.(\w{1,8})$/.exec(item.name)?.[1].toLowerCase() ?? 'file' : item.kind)
