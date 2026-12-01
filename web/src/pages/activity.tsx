import { useLoaderData } from 'react-router'

export async function loader() {
  const response = await fetch('/activity/api/hello', { cache: 'no-store' })
  if (!response.ok) throw new Error('activity request failed')
  return (await response.json()) as { message: string }
}

export function Component() {
  const { message } = useLoaderData<typeof loader>()
  return <main><title>activity · neenmachine</title><h1>activity</h1><p>{message}</p></main>
}
