export type DraftFields = {
  kind: '' | 'upload' | 'artifact' | 'folder'
  source: string
  name: string
  title: string
  step: 1 | 2 | 3
  awaitingResult?: boolean
}
export type SavedDraft = DraftFields & { version: string; savedAt: number }
const week = 7 * 24 * 60 * 60 * 1000

export function publicationDraftStorage(storage: Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>, route: string, entity: string) {
  // One slot per entity; keep the server version in the record so a stale draft is discoverable.
  const key = `nm:publication:${JSON.stringify([route, entity])}`
  return {
    read(now = Date.now()): SavedDraft | undefined {
      try {
        const raw = storage.getItem(key)
        if (!raw) return
        const d = JSON.parse(raw)
        if (d && typeof d.savedAt === 'number' && d.savedAt <= now && now - d.savedAt < week &&
          typeof d.version === 'string' && ['', 'upload', 'artifact', 'folder'].includes(d.kind) &&
          typeof d.source === 'string' && typeof d.name === 'string' && typeof d.title === 'string' &&
          [1, 2, 3].includes(d.step) && (d.awaitingResult === undefined || typeof d.awaitingResult === 'boolean')) return d
        storage.removeItem(key)
      } catch { /* Storage may be unavailable; the in-memory draft remains editable. */ }
    },
    save({ version, savedAt, kind, source, name, title, step, awaitingResult }: SavedDraft) {
      try { storage.setItem(key, JSON.stringify({ version, savedAt, kind, source, name, title, step, awaitingResult })) } catch {}
    },
    clear() { try { storage.removeItem(key) } catch {} },
  }
}
