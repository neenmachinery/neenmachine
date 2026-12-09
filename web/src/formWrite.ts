// A form write disables the form's fields (its fieldset). If focus is in one, its busy submit button holds focus
// instead, so focus does not drop to the page body. Call it as the write starts, before the fields disable.
export function holdFocusForWrite(form: HTMLFormElement | null) {
  if (form?.contains(document.activeElement)) form.querySelector<HTMLElement>('[type="submit"]')?.focus()
}
