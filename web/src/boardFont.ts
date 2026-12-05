// Read cmap and hmtx from the same pinned TrueType file used for PNG export.
export const BOARD_FONT_FAMILY = 4
export const boardFont = new URL('../../services/board/src/nm_svc_board/assets/fonts/NotoSans-Regular-v2.015.ttf', import.meta.url)
declare const Bun: { file(url: URL): { arrayBuffer(): Promise<ArrayBuffer> } }

async function loadAdvances() {
  const bytes = await Bun.file(boardFont).arrayBuffer()
  const digest = [...new Uint8Array(await crypto.subtle.digest('SHA-256', bytes))].map(byte => byte.toString(16).padStart(2, '0')).join('')
  if (digest !== '478c558ea716033cd60c03438f628dfa75694dcf6b5f6d505a2f05fd2b4f3823') throw new Error('pinned board font checksum mismatch')
  const view = new DataView(bytes)
  const u16 = (at: number) => view.getUint16(at)
  const u32 = (at: number) => view.getUint32(at)
  const tables = new Map<string, number>()
  for (let i = 0; i < u16(4); i++) {
    const at = 12 + 16 * i
    tables.set(String.fromCharCode(...new Uint8Array(bytes, at, 4)), u32(at + 8))
  }
  const cmap = tables.get('cmap')!
  const offsets = Array.from({ length: u16(cmap + 2) }, (_, i) => cmap + u32(cmap + 8 + 8 * i))
  const format12 = offsets.find(at => u16(at) === 12)
  const format4 = offsets.find(at => u16(at) === 4)!
  const metrics = u16(tables.get('hhea')! + 34)
  const units = u16(tables.get('head')! + 18)
  const glyph = (cp: number) => {
    if (format12 !== undefined) {
      for (let i = 0; i < u32(format12 + 12); i++) {
        const at = format12 + 16 + 12 * i
        if (cp < u32(at)) break
        if (cp <= u32(at + 4)) return u32(at + 8) + cp - u32(at)
      }
      return 0
    }
    const count = u16(format4 + 6) / 2
    for (let i = 0; i < count; i++) {
      if (cp > u16(format4 + 14 + 2 * i)) continue
      const start = u16(format4 + 16 + 2 * (count + i))
      if (cp < start) break
      const delta = u16(format4 + 16 + 2 * (2 * count + i))
      const at = format4 + 16 + 2 * (3 * count + i)
      const relative = u16(at)
      const index = relative ? u16(at + relative + 2 * (cp - start)) : cp
      return index ? (index + delta) & 0xffff : 0
    }
    return 0
  }
  const cache = new Map<number, number>()
  return (line: string, size: number) => Math.ceil([...line].reduce((width, char) => {
    const cp = char.codePointAt(0)!
    let advance = cache.get(cp)
    if (advance === undefined) {
      const index = glyph(cp) || glyph(0xfffd)
      advance = u16(tables.get('hmtx')! + 4 * Math.min(metrics - 1, index))
      cache.set(cp, advance)
    }
    return width + advance
  }, 0) * size / units)
}

let advances: ReturnType<typeof loadAdvances> | undefined
export const pinnedAdvances = () => advances ??= loadAdvances()
