// Only used on the isolated synthetic server. Never log request headers or bodies.
export function unhandledFixtureRequest(method, url, { step, requests, uploads }) {
  const evidence = { step, method, path: url.pathname + url.search, lastListing: requests.at(-1), posts: uploads }
  console.error('unhandled fixture request', JSON.stringify(evidence))
  return evidence
}
