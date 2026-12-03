export function httpErrorMessage(status: number) {
  if (status === 401) return 'this request needs authentication (401). sign in and try again.'
  if (status === 403) return 'this request is not allowed (403). check your access and try again.'
  if (status === 404) return 'the requested item was not found (404). check the address and try again.'
  if (status === 409) return 'the request conflicts with a newer change (409). refresh and try again.'
  if (status === 422) return 'the request contains invalid information (422). check it and try again.'
  if (status === 429) return 'too many requests were sent (429). wait, then try again.'
  if (status >= 400 && status < 500) return `the request was rejected (${status}). check it and try again.`
  return `the service could not complete the request (${status}). try again.`
}

export class HttpError extends Error {
  constructor(readonly status: number, message = httpErrorMessage(status)) {
    super(message)
  }
}

export function routeErrorMessage(error: unknown) {
  if (error instanceof HttpError) return httpErrorMessage(error.status)
  if (typeof error === 'object' && error && 'status' in error && typeof error.status === 'number') return httpErrorMessage(error.status)
  if (error instanceof TypeError && /failed to fetch|load failed|networkerror/i.test(error.message)) {
    return 'cannot reach this service. check the connection, then retry.'
  }
  return 'this page hit an unexpected error. retry, or return later.'
}

// Read a service API response. Throw, so the route ErrorBoundary shows, unless the
// response is OK and its body is JSON that the page can render.
export async function readJson<T>(response: Response, valid: (body: any) => boolean): Promise<T> {
  if (!response.ok) throw new HttpError(response.status)
  const body = await response.json()
  if (!valid(body)) throw new Error('unexpected response')
  return body
}
