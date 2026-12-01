// Read a service API response. Throw, so the route ErrorBoundary shows, unless the
// response is OK and its body is JSON that the page can render.
export async function readJson<T>(response: Response, valid: (body: any) => boolean): Promise<T> {
  if (!response.ok) throw new Error(`request failed (${response.status})`)
  const body = await response.json()
  if (!valid(body)) throw new Error('unexpected response')
  return body
}
