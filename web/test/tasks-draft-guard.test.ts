import { expect, test } from 'bun:test'
import { nextTaskDraftGuardAttempt, taskDraftGuardMode, type TaskDraftGuardAttempt } from '../src/pages/tasksForms'

function makeSlot(dirty = false) {
  let isDirty = dirty
  const slot = { dirty: () => isDirty }
  return {
    slot,
    setDirty: (next: boolean) => { isDirty = next },
  }
}

test('held navigation captures saving owners and opens dialog when only an unrelated draft remains dirty', () => {
  const ticket = makeSlot(true)
  const comment = makeSlot(false)
  const slots = new Set([ticket.slot, comment.slot])
  const saving = new Set([ticket.slot.dirty])
  const isSaving = (fn: () => boolean) => saving.has(fn)

  // Navigation is blocked while ticket save is in flight -> silently held with ticket as owner.
  let state: TaskDraftGuardAttempt = nextTaskDraftGuardAttempt({ kind: 'idle' }, true, slots, isSaving)
  expect(state).toEqual({ kind: 'held', owners: [ticket.slot] })

  // Comment becomes dirty while ticket save is still pending -> stays held until saving owner settles.
  comment.setDirty(true)
  state = nextTaskDraftGuardAttempt(state, true, slots, isSaving)
  expect(state).toEqual({ kind: 'held', owners: [ticket.slot] })

  // Ticket save succeeds and clears its owned draft -> unrelated comment remains dirty -> open dialog.
  ticket.setDirty(false)
  saving.delete(ticket.slot.dirty)
  state = nextTaskDraftGuardAttempt(state, true, slots, isSaving)
  expect(state).toEqual({ kind: 'dialog' })

  // StrictMode second render in dialog stays idempotent while comment is dirty.
  expect(nextTaskDraftGuardAttempt(state, true, slots, isSaving)).toEqual({ kind: 'dialog' })

  // Once the comment clears, dialog settles to proceed.
  comment.setDirty(false)
  state = nextTaskDraftGuardAttempt(state, true, slots, isSaving)
  expect(state).toEqual({ kind: 'settle', action: 'proceed' })
  // StrictMode second render stays in settle without reopening dialog.
  expect(nextTaskDraftGuardAttempt(state, true, slots, isSaving)).toEqual({ kind: 'settle', action: 'proceed' })
})

test('held navigation cancels only when a captured saving owner remains dirty after settlement', () => {
  const ticket = makeSlot(true)
  const comment = makeSlot(false)
  const slots = new Set([ticket.slot, comment.slot])
  const saving = new Set([ticket.slot.dirty])
  const isSaving = (fn: () => boolean) => saving.has(fn)

  let state: TaskDraftGuardAttempt = nextTaskDraftGuardAttempt({ kind: 'idle' }, true, slots, isSaving)
  expect(state).toEqual({ kind: 'held', owners: [ticket.slot] })

  // Comment also becomes dirty while pending, then ticket save fails (stays dirty).
  comment.setDirty(true)
  saving.delete(ticket.slot.dirty)
  state = nextTaskDraftGuardAttempt(state, true, slots, isSaving)
  expect(state).toEqual({ kind: 'settle', action: 'cancel' })
  // StrictMode double render stays cancel instead of popping dialog.
  expect(nextTaskDraftGuardAttempt(state, true, slots, isSaving)).toEqual({ kind: 'settle', action: 'cancel' })

  // Unblocking resets to idle so a later navigation opens the dialog normally.
  state = nextTaskDraftGuardAttempt(state, false, slots, isSaving)
  expect(state).toEqual({ kind: 'idle' })
  expect(nextTaskDraftGuardAttempt(state, true, slots, isSaving)).toEqual({ kind: 'dialog' })
})

test('held navigation proceeds when all drafts clear and closing state is preserved until unblocked', () => {
  const ticket = makeSlot(true)
  const slots = new Set([ticket.slot])
  const saving = new Set([ticket.slot.dirty])
  const isSaving = (fn: () => boolean) => saving.has(fn)

  let state: TaskDraftGuardAttempt = nextTaskDraftGuardAttempt({ kind: 'idle' }, true, slots, isSaving)
  expect(state).toEqual({ kind: 'held', owners: [ticket.slot] })

  ticket.setDirty(false)
  saving.delete(ticket.slot.dirty)
  state = nextTaskDraftGuardAttempt(state, true, slots, isSaving)
  expect(state).toEqual({ kind: 'settle', action: 'proceed' })

  // A dialog already closing stays closing even if drafts clear during exit animation.
  expect(nextTaskDraftGuardAttempt({ kind: 'closing' }, true, slots, isSaving)).toEqual({ kind: 'closing' })
  expect(nextTaskDraftGuardAttempt({ kind: 'closing' }, false, slots, isSaving)).toEqual({ kind: 'idle' })
})

test('taskDraftGuardMode distinguishes editable draft, in-flight comment sends only, and mixed draft plus sends', () => {
  const ticket = makeSlot(false)
  const comment = makeSlot(true)
  const slots = new Set([ticket.slot, comment.slot])
  let pendingSends = true
  let editableComment = false
  const outboxes = new Map([[comment.slot.dirty, {
    hasPendingSends: () => pendingSends,
    hasEditableDraft: () => editableComment,
  }]])

  // Only in-flight comment sends -> 'sending' (no discard button).
  expect(taskDraftGuardMode(slots, outboxes)).toBe('sending')

  // In-flight comment sends + typed comment text -> 'mixed' (discard clears only editable text).
  editableComment = true
  expect(taskDraftGuardMode(slots, outboxes)).toBe('mixed')

  // In-flight comment sends + unrelated ticket form draft (comment box empty) -> 'mixed'.
  editableComment = false
  ticket.setDirty(true)
  expect(taskDraftGuardMode(slots, outboxes)).toBe('mixed')

  // No pending sends, only editable draft -> 'draft'.
  pendingSends = false
  expect(taskDraftGuardMode(slots, outboxes)).toBe('draft')
})
