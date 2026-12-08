// Read a service API response. Throw, so the route ErrorBoundary shows, unless the
// response is OK and its body is JSON that the page can render.
export async function readJson<T>(response: Response, valid: (body: any) => boolean): Promise<T> {
  if (!response.ok) throw new Error(`request failed (${response.status})`)
  const body = await response.json()
  if (!valid(body)) throw new Error('unexpected response')
  return body
}

// A gateway or interrupted response cannot prove that a dispatched write failed.
export const isWriteRefusal = (status: number) => status >= 400 && status < 500 && status !== 408

export class UnknownWrite extends Error {
  constructor(cause: unknown) {
    const known = cause instanceof Error && !(cause instanceof TypeError) && !(cause instanceof SyntaxError)
    // The server's detail is its own sentence: `internal error. status unknown. …`.
    const detail = known ? `${cause.message}${/[.!?]$/.test(cause.message) ? '' : '.'} ` : ''
    super(`${detail}status unknown. refresh before retrying.`, { cause })
  }

  refreshed() {
    this.message = this.message.replace('status unknown. refresh before retrying.', 'write not confirmed. current state refreshed.')
  }
}
