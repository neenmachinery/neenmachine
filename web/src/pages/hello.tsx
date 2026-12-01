import { type LoaderFunctionArgs, useLoaderData } from 'react-router'
import { readJson } from '../api'
import { Time } from '../Time'

export async function loader({ request }: LoaderFunctionArgs): Promise<{ server_time: string; last_run: string | null }> {
  const response = await fetch('/hello/api/status', { signal: request.signal, cache: 'no-store' })
  return readJson(response, (body) => typeof body?.server_time === 'string')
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
