// The agent emits LF or CRLF frames. Keep incomplete frames across transport chunks.
export function agentFrames() {
  let buffer = ''
  return (chunk: string) => {
    const frames = (buffer + chunk).split(/\r?\n\r?\n/)
    buffer = frames.pop()!
    return frames.flatMap((frame) => {
      let type = '', rawId = ''
      const data: string[] = []
      for (const line of frame.split(/\r?\n/)) {
        if (line.startsWith('event:')) type = line.slice(6).trimStart()
        if (line.startsWith('id:')) rawId = line.slice(3).trim()
        if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''))
      }
      const id = Number(rawId)
      return rawId && Number.isSafeInteger(id) && id >= 0 && data.length ? [{ id, type, data: data.join('\n') }] : []
    })
  }
}
