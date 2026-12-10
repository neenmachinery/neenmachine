import { useEffect, useRef } from 'react'
import { UnknownWrite } from './api'
import { focusLanding } from './ui'

// A form write disables the form's fields (its fieldset). If focus is in one, its busy submit button holds focus
// instead, so focus does not drop to the page body. Call it as the write starts, before the fields disable.
export function holdFocusForWrite(form: HTMLFormElement | null) {
  if (form?.contains(document.activeElement)) form.querySelector<HTMLElement>('[type="submit"]')?.focus()
}

// A write result that disables the focused submit moves focus to the element this ref marks, not to the page body.
export function useFocusWhen<T extends HTMLElement>(when: boolean) {
  const ref = useRef<T>(null)
  useEffect(() => { if (when && ref.current) focusLanding(ref.current) }, [when])
  return ref
}

// An unknown result (`UnknownWrite`: a 5xx or no response) may have written: a retry could write twice (a second token,
// a second revoke). `blocked` disables the dialog's submit until a refresh (the dialog opens again); focus moves from the
// disabled submit to the error that says so, the element `errorRef` marks.
export function useUnknownResult<T extends HTMLElement>(error: unknown) {
  const blocked = error instanceof UnknownWrite
  return { blocked, errorRef: useFocusWhen<T>(blocked) }
}
