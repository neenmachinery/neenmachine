import { type ReactNode, type Ref, useCallback, useEffect, useId, useRef, useState } from 'react'
import { Dialog, openDialog } from '../../Dialog'
import { Time } from '../../Time'
import { Button, buttonStyle, Checkbox, type ChoiceOption, Facts, Input, NameField, Note, Segmented, Select } from '../../ui'
import { DocumentsApiError, documentRawUrl } from '../documentsApi'
import {
  DOCUMENT_CATEGORIES,
  MAX_DISPLAY_NAME_CHARS,
  TRASH_RETENTION_DAYS,
  type ConfirmableField,
  type DocumentCategory,
  type DocumentDetail,
  type DocumentListItem,
  type DocumentSummary,
  type PurgeReceipt,
  categoryLabel,
  documentTitle,
  errorMessageForCode,
  mimeLabel,
  purgeConfirmationToken,
  reasonLabel,
  supportsExpiry,
  supportsTaxYear,
} from '../documentsTypes'
import { DocumentPreview } from './DocumentPreview'
import { DocumentTextViewer } from './DocumentTextViewer'
import { type ActionProblem, type DocumentDraftStore, useDocumentDraft } from './useDocumentDraft'

const CATEGORY_OPTIONS: ChoiceOption[] = DOCUMENT_CATEGORIES.map((category) => ({
  value: category,
  label: categoryLabel(category),
}))

const CONFIRM_FIELD_LABELS: Record<ConfirmableField, string> = {
  category: 'category',
  issue_date: 'issue date',
  expiry_date: 'expiry date',
  tax_year: 'tax year',
}

type DetailsSection = 'edit' | 'text' | 'info'

// Where an action's problem shows: by the control that triggered it, or under the header when that control is hidden.
type ProblemSlot = 'top' | 'failed' | 'edit' | 'form' | 'details' | 'dialog'

function problemSlot(
  problem: ActionProblem,
  {
    detailsOpen,
    section,
    failedShown,
    purgeOpen,
  }: { detailsOpen: boolean; section: DetailsSection; failedShown: boolean; purgeOpen: boolean },
): ProblemSlot {
  if (problem.action === 'purge' && purgeOpen) return 'dialog'
  if (problem.action === 'reprocess' && failedShown) return 'failed'
  if (problem.action === 'restore' || !detailsOpen) return 'top'
  if (problem.action === 'confirm' && section === 'edit') return 'edit'
  if (problem.action === 'save' && section === 'edit') return 'form'
  return 'details'
}

const RETRY_NAMES: Record<ActionProblem['action'], string> = {
  reprocess: 'reprocess',
  trash: 'move to trash',
  restore: 'restore',
  confirm: 'confirm',
  save: 'save',
  purge: 'delete permanently',
}

// A local failure line with an optional Retry, shown by the control it belongs to.
function Problem({
  message,
  retry,
  focusRef,
  className = '',
}: {
  message: string
  retry?: ReactNode
  focusRef?: Ref<HTMLDivElement>
  className?: string
}) {
  return (
    <div
      ref={focusRef}
      tabIndex={focusRef ? -1 : undefined}
      className={`flex flex-wrap items-center gap-x-3 gap-y-1.5 focus-visible:focus-indicator ${className}`}
      role="alert"
    >
      <p className="m-0 min-w-0 font-mono text-xs text-danger wrap-anywhere">{message}</p>
      {retry}
    </div>
  )
}

const linkButton = `${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`

function unconfirmedFields(detail: DocumentDetail): ConfirmableField[] {
  const { metadata } = detail
  const list: ConfirmableField[] = []
  if (metadata.category && !metadata.confirmations.category) list.push('category')
  if (metadata.issue_date && !metadata.confirmations.issue_date) list.push('issue_date')
  if (metadata.expiry_date && !metadata.confirmations.expiry_date) list.push('expiry_date')
  if (metadata.tax_year !== null && !metadata.confirmations.tax_year) list.push('tax_year')
  return list
}

// The selected document: its original, with editing, text, facts, and lifecycle behind Details.
export function DocumentDetailPane({
  docId,
  listItem,
  draftStore,
  onChanged,
  onTrashed,
  onRestored,
  onPurged,
  onVaultNotReady,
}: {
  docId: string
  listItem?: DocumentListItem
  draftStore: DocumentDraftStore
  onChanged: () => void
  onTrashed: (summary: DocumentSummary) => void
  onRestored: (summary: DocumentSummary) => void
  onPurged: (receipt: PurgeReceipt) => void
  onVaultNotReady: (error: DocumentsApiError) => void
}) {
  const formId = useId()
  const detailsId = useId()
  const formRef = useRef<HTMLFormElement>(null)
  const conflictRef = useRef<HTMLDivElement>(null)
  const problemRef = useRef<HTMLDivElement>(null)
  const [purgeOpen, setPurgeOpen] = useState(false)
  const [purgeInput, setPurgeInput] = useState('')
  // A pinned draft from an earlier visit opens Details, so its edits stay in view.
  const [detailsOpen, setDetailsOpen] = useState(() => draftStore.get(docId) !== undefined)
  const [section, setSection] = useState<DetailsSection>('edit')
  const [previewVisible, setPreviewVisible] = useState(true)

  // A draft conflict opens Details on Edit and moves focus to its problem when the reload failed, else to the comparison.
  const [conflictFocusPending, setConflictFocusPending] = useState(false)
  const revealConflict = useCallback(() => {
    setDetailsOpen(true)
    setSection('edit')
    setConflictFocusPending(true)
  }, [])
  useEffect(() => {
    if (!conflictFocusPending) return
    const target = problemRef.current ?? conflictRef.current
    if (!target) return
    target.focus()
    setConflictFocusPending(false)
  })

  const controller = useDocumentDraft({
    docId,
    draftStore,
    onChanged,
    onTrashed,
    onRestored,
    onPurged,
    onVaultNotReady,
    onConflict: revealConflict,
  })

  // An action problem whose control went away (a busy or replaced button) takes focus, so it is not lost to the page.
  const { actionProblem } = controller
  useEffect(() => {
    if (actionProblem && (document.activeElement === null || document.activeElement === document.body)) {
      problemRef.current?.focus()
    }
  }, [actionProblem])

  if (controller.isLoading && !controller.detail) {
    return (
      <article className="min-w-0 wrap-anywhere">
        <h2 className="m-0 font-mono text-lg font-normal text-fg">{listItem ? documentTitle(listItem) : 'Document'}</h2>
        <div className="mt-4 h-[min(40dvh,20rem)] border border-line-soft bg-stripe" role="status" aria-busy="true">
          <span className="sr-only">Loading document</span>
        </div>
      </article>
    )
  }

  if (controller.isError && !controller.detail) {
    const err = controller.error
    const isMissing = err instanceof DocumentsApiError && err.status === 404
    return (
      <article className="min-w-0 wrap-anywhere">
        <h2 className="m-0 font-mono text-lg font-normal text-fg">{isMissing ? 'Document not found' : listItem ? documentTitle(listItem) : 'Document'}</h2>
        <div className="mt-3 flex flex-wrap items-center gap-x-3 gap-y-1.5" role="alert">
          <p className="m-0 min-w-0 font-mono text-xs text-danger wrap-anywhere">
            {err instanceof DocumentsApiError ? err.message : 'Could not load this document.'}
          </p>
          {!isMissing && <Button onClick={() => void controller.refetch()}>Retry</Button>}
        </div>
      </article>
    )
  }

  const { detail, baseDetail, draft, conflict, dirty, saving, actionBusy, purgeBusy, stale } = controller
  if (!detail || !baseDetail || !draft) return null

  const title = documentTitle(detail)
  const trashed = detail.deleted_at !== null
  const pendingConfirmations = unconfirmedFields(detail)
  const needsReview = !trashed && (detail.state === 'needs_review' || detail.metadata.needs_review)
  const effectiveCategory = draft.category || baseDetail.metadata.category
  const canHaveExpiry = supportsExpiry(effectiveCategory)
  const canHaveTaxYear = supportsTaxYear(effectiveCategory)
  const expectedPurgeToken = purgeConfirmationToken(detail.id)
  const purgeMatches = purgeInput.trim() === expectedPurgeToken
  const formDisabled = trashed || saving || actionBusy !== null
  const openDetails = (next: DetailsSection) => {
    setSection(next)
    setDetailsOpen(true)
  }
  const failedShown = !trashed && detail.state === 'failed'
  const slot = actionProblem ? problemSlot(actionProblem, { detailsOpen, section, failedShown, purgeOpen }) : null
  const problemAt = (at: ProblemSlot, className?: string) =>
    actionProblem && slot === at ? (
      <Problem
        className={className}
        focusRef={problemRef}
        message={actionProblem.message}
        retry={
          actionProblem.retry && (
            <Button
              aria-label={`Retry ${RETRY_NAMES[actionProblem.action]}`}
              busy={actionProblem.retry === 'read' ? controller.readFetching : actionBusy === actionProblem.action}
              disabled={saving || (actionBusy !== null && actionBusy !== actionProblem.action)}
              onClick={controller.retryProblem}
            >
              Retry
            </Button>
          )
        }
      />
    ) : null
  // A failed read of a document already on screen: its own Retry repeats only the read.
  const readError =
    controller.isError && actionProblem?.retry !== 'read' ? (
      <Problem
        message={
          controller.error instanceof DocumentsApiError ? controller.error.message : 'Could not refresh this document.'
        }
        retry={
          <Button aria-label="Retry loading document" busy={controller.readFetching} onClick={() => void controller.refetch()}>
            Retry
          </Button>
        }
      />
    ) : null
  const reprocessButton = (
    <Button
      busy={actionBusy === 'reprocess'}
      disabled={detail.state === 'processing' || saving || stale || (actionBusy !== null && actionBusy !== 'reprocess')}
      onClick={() => void controller.reprocess()}
    >
      {actionBusy === 'reprocess' ? 'Queuing…' : 'Reprocess'}
    </Button>
  )

  return (
    <article className="documents-detail min-w-0 wrap-anywhere">
      <header className="flex flex-wrap items-start justify-between gap-x-3 gap-y-2">
        <h2 className="m-0 min-w-0 wrap-anywhere font-mono text-lg font-normal text-fg">{title}</h2>
        <div className="flex flex-wrap items-center gap-2">
          {trashed && (
            <Button
              className="primary"
              busy={actionBusy === 'restore'}
              disabled={stale || (actionBusy !== null && actionBusy !== 'restore')}
              onClick={() => void controller.restore()}
            >
              {actionBusy === 'restore' ? 'Restoring…' : 'Restore'}
            </Button>
          )}
          <Button aria-expanded={detailsOpen} aria-controls={detailsId} onClick={() => setDetailsOpen((open) => !open)}>
            Details
          </Button>
          <a data-primitive="" data-ui="button" className={linkButton} href={documentRawUrl(detail.id)} download>
            Download
          </a>
        </div>
      </header>

      {readError && <div className="mt-3">{readError}</div>}
      {slot === 'top' && <div className="mt-3">{problemAt('top')}</div>}

      {failedShown && (
        <div className="mt-3 flex flex-col gap-1.5">
          <Problem
            message={errorMessageForCode(detail.last_error_code, 'Text could not be read from this document.')}
            retry={reprocessButton}
          />
          {problemAt('failed')}
        </div>
      )}

      {needsReview && !detailsOpen && (
        <div className="mt-3 flex flex-wrap items-center gap-x-3 gap-y-1.5">
          <p className="m-0 font-mono text-xs text-orange">Needs review</p>
          <Button onClick={() => openDetails('edit')}>Review</Button>
        </div>
      )}

      {detailsOpen && (
        <section id={detailsId} aria-label="Details" className="mt-3 flex flex-col gap-3 border-t border-line-soft pt-3">
          <Segmented
            label="Details section"
            name={`${detailsId}-section`}
            value={section}
            options={[
              { value: 'edit', label: 'Edit' },
              { value: 'text', label: 'Text' },
              { value: 'info', label: 'Info' },
            ]}
            onChange={setSection}
          />

          {section === 'edit' && (
            <div className="flex flex-col gap-3">
              {needsReview && detail.metadata.reasons.length > 0 && (
                <div className="flex flex-col gap-1.5 font-mono text-xs">
                  <ul className="m-0 list-disc pl-4 text-orange">
                    {detail.metadata.reasons.map((code) => (
                      <li key={code}>{reasonLabel(code)}</li>
                    ))}
                  </ul>
                  {detail.metadata.candidates.length > 0 && (
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="text-2xs text-muted">Suggested:</span>
                      {detail.metadata.candidates.slice(0, 3).map((candidate) => (
                        <Button
                          key={candidate.category}
                          className="ghost"
                          disabled={formDisabled}
                          onClick={() =>
                            controller.updateDraft((current) => ({
                              ...current,
                              category: candidate.category,
                              confirmations: { ...current.confirmations, category: true },
                            }))
                          }
                        >
                          {categoryLabel(candidate.category)}
                        </Button>
                      ))}
                    </div>
                  )}
                </div>
              )}

              {!trashed && pendingConfirmations.length > 0 && (
                <div className="flex flex-wrap gap-1.5" role="group" aria-label="Confirm extracted fields">
                  {pendingConfirmations.map((field) => (
                    <Button
                      key={field}
                      busy={actionBusy === 'confirm'}
                      disabled={saving || stale || (actionBusy !== null && actionBusy !== 'confirm')}
                      onClick={() => void controller.quickConfirm([field])}
                    >
                      Confirm {CONFIRM_FIELD_LABELS[field]}
                    </Button>
                  ))}
                  {pendingConfirmations.length > 1 && (
                    <Button
                      className="primary"
                      busy={actionBusy === 'confirm'}
                      disabled={saving || stale || (actionBusy !== null && actionBusy !== 'confirm')}
                      onClick={() => void controller.quickConfirm(pendingConfirmations)}
                    >
                      Confirm all
                    </Button>
                  )}
                </div>
              )}
              {problemAt('edit')}

              {conflict && (
                <div ref={conflictRef} tabIndex={-1} className="focus-visible:focus-indicator">
                  <Note tone="warn" role="alert" className="my-0!">
                    <p className="m-0 text-xs">
                      Changed to v{conflict.latest.version} while you edited
                      {conflict.changedFields.length > 0 ? ` (${conflict.changedFields.join(', ')})` : ''}. Your draft is
                      kept.
                    </p>
                    <div className="mt-2.5 flex flex-wrap gap-2">
                      <Button
                        className="primary"
                        busy={saving}
                        disabled={conflict.latest.deleted_at !== null || stale}
                        onClick={() =>
                          void controller.saveDraft({ targetOverride: conflict.latest, formElement: formRef.current })
                        }
                      >
                        {saving ? 'Saving…' : `Save my draft to v${conflict.latest.version}`}
                      </Button>
                      <Button className="ghost" disabled={saving} onClick={() => controller.resetDraftTo(conflict.latest)}>
                        Load latest v{conflict.latest.version}
                      </Button>
                    </div>
                  </Note>
                </div>
              )}

              <form
                ref={formRef}
                className="flex flex-col gap-3"
                onSubmit={(event) => {
                  event.preventDefault()
                  void controller.saveDraft({ formElement: formRef.current })
                }}
              >
                <fieldset className="m-0 flex flex-col gap-3 border-0 p-0" disabled={formDisabled}>
                  <div className="flex flex-col gap-1">
                    <label htmlFor={`${formId}-name`} className="font-mono text-2xs text-muted">
                      Display name
                    </label>
                    <NameField
                      id={`${formId}-name`}
                      name="display_name"
                      autoComplete="off"
                      maxLength={MAX_DISPLAY_NAME_CHARS}
                      placeholder="e.g. 2025 Passport…"
                      className="w-full border border-line-strong! bg-canvas!"
                      value={draft.displayName}
                      onChange={(event) =>
                        controller.updateDraft((current) => ({ ...current, displayName: event.target.value }))
                      }
                    />
                  </div>

                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <div className="flex min-w-0 flex-col gap-1">
                      <span className="flex items-center justify-between gap-2 font-mono text-2xs text-muted">
                        <span>Category</span>
                      </span>
                      <div className="[&_.choice-trigger]:w-full [&_.choice-trigger]:border [&_.choice-trigger]:border-line-strong [&_.choice-trigger-label]:sr-only [&_.choice-value]:flex-1 [&_.choice-value]:text-start">
                        <Select
                          label="Category"
                          value={draft.category}
                          placeholder="Choose category…"
                          options={CATEGORY_OPTIONS}
                          disabled={formDisabled}
                          onValueChange={(next) => {
                            const cat = next as DocumentCategory
                            controller.updateDraft((current) => ({
                              ...current,
                              category: cat,
                              expiryDate: supportsExpiry(cat) ? current.expiryDate : '',
                              taxYear: supportsTaxYear(cat) ? current.taxYear : '',
                              confirmations: { ...current.confirmations, category: true },
                            }))
                          }}
                        />
                      </div>
                    </div>

                    <div className="flex min-w-0 flex-col gap-1">
                      <label
                        htmlFor={`${formId}-issue`}
                        className="flex items-center justify-between gap-2 font-mono text-2xs text-muted"
                      >
                        <span>Issue date</span>
                      </label>
                      <Input
                        id={`${formId}-issue`}
                        name="issue_date"
                        autoComplete="off"
                        spellCheck={false}
                        placeholder="YYYY-MM-DD"
                        className="w-full border border-line-strong! bg-canvas!"
                        value={draft.issueDate}
                        onChange={(event) =>
                          controller.updateDraft((current) => ({ ...current, issueDate: event.target.value }))
                        }
                      />
                    </div>
                  </div>

                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <div className="flex min-w-0 flex-col gap-1">
                      <label
                        htmlFor={`${formId}-expiry`}
                        className="flex items-center justify-between gap-2 font-mono text-2xs text-muted"
                      >
                        <span>Expiry date</span>
                      </label>
                      <Input
                        id={`${formId}-expiry`}
                        name="expiry_date"
                        autoComplete="off"
                        spellCheck={false}
                        placeholder={canHaveExpiry ? 'YYYY-MM-DD' : 'Not used for this category'}
                        disabled={formDisabled || !canHaveExpiry}
                        className="w-full border border-line-strong! bg-canvas!"
                        value={canHaveExpiry ? draft.expiryDate : ''}
                        onChange={(event) =>
                          controller.updateDraft((current) => ({ ...current, expiryDate: event.target.value }))
                        }
                      />
                    </div>

                    <div className="flex min-w-0 flex-col gap-1">
                      <label
                        htmlFor={`${formId}-tax-year`}
                        className="flex items-center justify-between gap-2 font-mono text-2xs text-muted"
                      >
                        <span>Tax year</span>
                      </label>
                      <Input
                        id={`${formId}-tax-year`}
                        name="tax_year"
                        inputMode="numeric"
                        autoComplete="off"
                        spellCheck={false}
                        maxLength={4}
                        placeholder={canHaveTaxYear ? 'YYYY' : 'Tax receipts only'}
                        disabled={formDisabled || !canHaveTaxYear}
                        className="w-full border border-line-strong! bg-canvas!"
                        value={canHaveTaxYear ? draft.taxYear : ''}
                        onChange={(event) =>
                          controller.updateDraft((current) => ({ ...current, taxYear: event.target.value }))
                        }
                      />
                    </div>
                  </div>

                  <div className="flex flex-col gap-1">
                    <label htmlFor={`${formId}-tags`} className="font-mono text-2xs text-muted">
                      Tags
                    </label>
                    <Input
                      id={`${formId}-tags`}
                      name="tags"
                      autoComplete="off"
                      placeholder="comma separated"
                      className="w-full border border-line-strong! bg-canvas!"
                      value={draft.tagsInput}
                      onChange={(event) =>
                        controller.updateDraft((current) => ({ ...current, tagsInput: event.target.value }))
                      }
                    />
                  </div>

                  <Checkbox
                    checked={draft.remindersEnabled}
                    disabled={formDisabled}
                    label="Expiry reminders"
                    onCheckedChange={(checked) =>
                      controller.updateDraft((current) => ({ ...current, remindersEnabled: checked }))
                    }
                  />
                </fieldset>

                {controller.formError && (
                  <p className="m-0 font-mono text-xs text-danger" role="alert">
                    {controller.formError}
                  </p>
                )}
                {problemAt('form')}

                {!trashed && (
                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      type="submit"
                      className="primary"
                      busy={saving}
                      disabled={(!dirty && !conflict) || stale || actionBusy !== null}
                    >
                      {saving ? 'Saving…' : 'Save changes'}
                    </Button>
                    {dirty && (
                      <Button
                        className="ghost"
                        disabled={saving}
                        onClick={() => controller.resetDraftTo(conflict ? conflict.latest : detail)}
                      >
                        Reset draft
                      </Button>
                    )}
                  </div>
                )}
              </form>
            </div>
          )}

          {section === 'text' && (
            <DocumentTextViewer
              docId={detail.id}
              version={detail.version}
              docState={detail.state}
              hasText={detail.has_text}
              pageCountHint={detail.metadata.ocr?.page_count ?? listItem?.page_count ?? null}
            />
          )}

          {section === 'info' && (
            <Facts
              className="my-0!"
              rows={[
                ['type', mimeLabel(detail.mime)],
                ['source', detail.source_kind],
                ['added', <Time iso={detail.created_at} />],
                ['updated', <Time iso={detail.updated_at} />],
                ['pages', detail.metadata.ocr ? String(detail.metadata.ocr.page_count) : null],
                ['version', `v${detail.version}`],
                ['trashed', detail.deleted_at ? <Time iso={detail.deleted_at} /> : null],
                ['purged', trashed ? `${TRASH_RETENTION_DAYS} days after trashing` : null],
                ['id', <code>{detail.id}</code>],
              ]}
            />
          )}

          <div className="flex flex-wrap items-center gap-2 border-t border-line-soft pt-3">
            {!trashed ? (
              <>
                {detail.state !== 'failed' && reprocessButton}
                <Button
                  className="danger"
                  busy={actionBusy === 'trash'}
                  disabled={saving || stale || (actionBusy !== null && actionBusy !== 'trash')}
                  onClick={() => void controller.trash()}
                >
                  {actionBusy === 'trash' ? 'Moving to trash…' : 'Move to trash'}
                </Button>
              </>
            ) : (
              <Button
                className="danger"
                disabled={actionBusy !== null}
                onClick={(event) => {
                  setPurgeInput('')
                  controller.dismissProblem('purge')
                  openDialog(event, () => setPurgeOpen(true))
                }}
              >
                Delete permanently…
              </Button>
            )}
            <Button className="ghost" onClick={() => setPreviewVisible((shown) => !shown)}>
              {previewVisible ? 'Hide preview' : 'Show preview'}
            </Button>
          </div>
          {problemAt('details')}
        </section>
      )}

      <DocumentPreview
        docId={detail.id}
        mime={detail.mime}
        title={title}
        visible={previewVisible}
        onVaultNotReady={onVaultNotReady}
      />

      <Dialog
        open={purgeOpen}
        onOpenChange={(open) => {
          setPurgeOpen(open)
          if (!open) {
            setPurgeInput('')
            controller.dismissProblem('purge')
          }
        }}
        title="Delete document permanently?"
        intent="danger"
        busy={purgeBusy}
        description={
          <>
            <p>
              <strong>{title}</strong> and its text are deleted from the vault. This cannot be undone.
            </p>
            <p className="text-muted">Earlier encrypted backups keep it until they age out of the 30-set retention.</p>
          </>
        }
      >
        {(cancel, complete) => (
          <form
            onSubmit={(event) => {
              event.preventDefault()
              void controller.purge(purgeInput, complete)
            }}
            className="flex flex-col gap-3"
          >
            <div className="flex flex-col gap-1">
              <label htmlFor={`${formId}-purge-confirm`} className="font-mono text-2xs text-muted">
                Type <code>{expectedPurgeToken}</code> to confirm
              </label>
              <Input
                id={`${formId}-purge-confirm`}
                name="confirmation"
                autoComplete="off"
                spellCheck={false}
                placeholder={expectedPurgeToken}
                className="w-full border border-line-strong! bg-canvas!"
                value={purgeInput}
                disabled={purgeBusy}
                onChange={(event) => {
                  setPurgeInput(event.target.value)
                  controller.dismissProblem('purge')
                }}
              />
            </div>
            {problemAt('dialog', 'form-error')}
            <div className="actions flex flex-wrap justify-end gap-2">
              {cancel}
              <Button type="submit" className="danger" busy={purgeBusy} disabled={!purgeMatches || !trashed || stale}>
                {purgeBusy ? 'Deleting…' : 'Delete permanently'}
              </Button>
            </div>
          </form>
        )}
      </Dialog>
    </article>
  )
}
