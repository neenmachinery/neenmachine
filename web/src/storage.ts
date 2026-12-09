// Web storage that may throw (blocked site data): reads give null, writes are skipped. `session`: this tab only.
const area = (session: boolean) => session ? sessionStorage : localStorage
export const stored = (key: string, session = false) => {
  try {
    return area(session).getItem(key)
  } catch {
    return null
  }
}
export const store = (key: string, value: string | null, session = false) => {
  try {
    if (value === null) area(session).removeItem(key)
    else area(session).setItem(key, value)
  } catch {
    // The setting lasts until a reload.
  }
}
