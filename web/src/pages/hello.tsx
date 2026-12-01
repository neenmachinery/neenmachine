import { type LoaderFunctionArgs, useLoaderData } from 'react-router'
import { Time } from '../Time'

export async function loader({ request }: LoaderFunctionArgs): Promise<{ server_time: string; last_run: string | null }> {
  const response = await fetch('/hello/api/status', { signal: request.signal, cache: 'no-store' })
  if (!response.ok) throw new Error('hello request failed')
  return response.json()
}

export function Component() {
  const { server_time, last_run } = useLoaderData<typeof loader>()
  return (
    <main>
      <title>hello · neenmachine</title>
      <h1>hello from neenmachine</h1>
      <dl>
        <div><dt>server time</dt><dd><Time iso={server_time} /></dd></div>
        <div><dt>last successful scheduled run</dt><dd>{last_run ? <Time iso={last_run} /> : 'not yet run'}</dd></div>
      </dl>
    </main>
  )
}
