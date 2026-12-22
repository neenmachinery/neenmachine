import { useCallback, useId, useRef, useState } from 'react'
import { Dialog, openDialog } from '../../Dialog'
import { size } from '../../size'
import { Time } from '../../Time'
import { Button, Checkbox, type ChoiceOption, Facts, Input, NameField, Note, Select, StatusBadge } from '../../ui'
import { DocumentsApiError } from '../documentsApi'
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
  stateLabel,
  stateTone,
  supportsExpiry,
  supportsTaxYear,
} from '../documentsTypes'
import { DocumentPreview } from './DocumentPreview'
import { DocumentTextViewer } from './DocumentTextViewer'
import { type DocumentDraftStore, useDocumentDraft } from './useDocumentDraft'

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

function unconfirmedFields(detail: DocumentDetail): ConfirmableField[] {
  const { metadata } = detail
  const list: ConfirmableField[] = []
  if (metadata.category && !metadata.confirmations.category) list.push('category')
  if (metadata.issue_date && !metadata.confirmations.issue_date) list.push('issue_date')
  if (metadata.expiry_date && !metadata.confirmations.expiry_date) list.push('expiry_date')
  if (metadata.tax_year !== null && !metadata.confirmations.tax_year) list.push('tax_year')
  return list
}

function formatConfidence(value: number | null): string | null {
  if (value === null) return null
  return `${Math.round(value * 100)}%`
}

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
  const formRef = useRef<HTMLFormElement>(null)
  const conflictRef = useRef<HTMLDivElement>(null)
  const [purgeOpen, setPurgeOpen] = useState(false)
  const [purgeInput, setPurgeInput] = useState('')

  const focusConflict = useCallback(() => {
    conflictRef.current?.focus()
  }, [])

  const controller = useDocumentDraft({
    docId,
    draftStore,
    onChanged,
    onTrashed,
    onRestored,
    onPurged,
    onVaultNotReady,
    onConflictFocus: focusConflict,
  })

  if (controller.isLoading && !controller.detail) {
    return (
      <article className="min-w-0 wrap-anywhere">
        <h2>{listItem ? documentTitle(listItem) : 'Document'}</h2>
        <p className="font-mono text-xs text-muted" role="status">
          Loading document details…
        </p>
      </article>
    )
  }

  if (controller.isError && !controller.detail) {
    const err = controller.error
    const isMissing = err instanceof DocumentsApiError && err.status === 404
    return (
      <article className="min-w-0 wrap-anywhere">
        <h2>{isMissing ? 'Document not found' : 'Document unavailable'}</h2>
        <Note tone={isMissing ? 'neutral' : 'danger'} role="alert">
          <p className="m-0 text-xs">
            {err instanceof DocumentsApiError ? err.message : 'Could not load document details.'}
          </p>
        </Note>
        {!isMissing && <Button onClick={() => void controller.refetch()}>Retry</Button>}
      </article>
    )
  }

  const { detail, baseDetail, draft, conflict, dirty, saving, actionBusy, purgeBusy } = controller
  if (!detail || !baseDetail || !draft) return null

  const title = documentTitle(detail)
  const trashed = detail.deleted_at !== null
  const pendingConfirmations = unconfirmedFields(detail)
  const effectiveCategory = draft.category || baseDetail.metadata.category
  const canHaveExpiry = supportsExpiry(effectiveCategory)
  const canHaveTaxYear = supportsTaxYear(effectiveCategory)
  const expectedPurgeToken = purgeConfirmationToken(detail.id)
  const purgeMatches = purgeInput.trim() === expectedPurgeToken
  const formDisabled = trashed || saving || actionBusy !== null

  return (
    <article className="documents-detail min-w-0 wrap-anywhere">
      {/* 1. Status & review summary first */}
      <header className="mb-4">
        <h2 className="m-0 mb-2 wrap-anywhere font-mono text-lg font-normal text-fg">{title}</h2>
        <div className="flex flex-wrap items-center gap-1.5">
          <StatusBadge tone={stateTone(detail.state)}>{stateLabel(detail.state)}</StatusBadge>
          {detail.review_state === 'reviewed' && <StatusBadge tone="good">reviewed</StatusBadge>}
          {detail.review_state === 'pending' && detail.state !== 'needs_review' && (
            <StatusBadge tone="warn">review pending</StatusBadge>
          )}
          {trashed && <StatusBadge tone="bad">in trash</StatusBadge>}
          <span className="font-mono text-2xs text-muted tabular-nums">v{detail.version}</span>
          <span className="font-mono text-2xs text-muted">{mimeLabel(detail.mime)}</span>
          <span className="font-mono text-2xs text-muted">{detail.source_kind}</span>
        </div>
      </header>

      {trashed && (
        <Note tone="warn" label="in trash" className="my-3!">
          <p className="m-0 text-xs">
            Moved to encrypted trash on <Time iso={detail.deleted_at!} />. Trashed documents stay recoverable for{' '}
            {TRASH_RETENTION_DAYS} days before automatic purge. Restore to edit or reprocess.
          </p>
        </Note>
      )}

      {detail.state === 'processing' && (
        <Note tone="neutral" label="processing locally" role="status" className="my-3!">
          <p className="m-0 text-xs">
            Local OCR and deterministic rules are processing this document
            {detail.job_state ? ` (${detail.job_state}` : ''}
            {detail.job_attempts ? ` · attempt ${detail.job_attempts})` : detail.job_state ? ')' : ''}. Status
            updates automatically without sending bytes to any external provider.
          </p>
        </Note>
      )}

      {detail.state === 'failed' && (
        <Note tone="danger" label="OCR failed" role="alert" className="my-3!">
          <p className="m-0 text-xs">
            {errorMessageForCode(
              detail.last_error_code,
              'Local OCR could not extract text from this document. The encrypted original is preserved.',
            )}
          </p>
          {detail.last_error_code && (
            <p className="mt-1 mb-0 font-mono text-2xs text-muted">code: {detail.last_error_code}</p>
          )}
        </Note>
      )}

      {!trashed && detail.metadata.reasons.length > 0 && (detail.state === 'needs_review' || detail.metadata.needs_review) && (
        <Note tone="warn" label="review reasons" className="my-3!">
          <ul className="m-0 list-disc pl-4 text-xs">
            {detail.metadata.reasons.map((code) => (
              <li key={code}>{reasonLabel(code)}</li>
            ))}
          </ul>
          {detail.metadata.candidates.length > 0 && (
            <div className="mt-2 flex flex-wrap items-center gap-1.5">
              <span className="font-mono text-2xs text-muted">Top candidates:</span>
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
                  {categoryLabel(candidate.category)} ({candidate.score})
                </Button>
              ))}
            </div>
          )}
        </Note>
      )}

      {!trashed && pendingConfirmations.length > 0 && (
        <section
          className="my-3 border border-line-strong bg-stripe px-3 py-2.5"
          aria-label="Unconfirmed extracted fields"
        >
          <p className="m-0 mb-2 font-mono text-xs text-fg">
            Confirm extracted fields so future reprocessing preserves them:
          </p>
          <div className="flex flex-wrap gap-1.5">
            {pendingConfirmations.map((field) => (
              <Button
                key={field}
                busy={actionBusy === 'confirm'}
                disabled={saving || (actionBusy !== null && actionBusy !== 'confirm')}
                onClick={() => void controller.quickConfirm([field])}
              >
                Confirm {CONFIRM_FIELD_LABELS[field]}
              </Button>
            ))}
            {pendingConfirmations.length > 1 && (
              <Button
                className="primary"
                busy={actionBusy === 'confirm'}
                disabled={saving || (actionBusy !== null && actionBusy !== 'confirm')}
                onClick={() => void controller.quickConfirm(pendingConfirmations)}
              >
                Confirm all
              </Button>
            )}
          </div>
        </section>
      )}

      {conflict && (
        <div ref={conflictRef} tabIndex={-1} className="focus-visible:focus-indicator">
          <Note tone="warn" role="alert" label="version conflict" className="my-3!">
            <p className="m-0 text-xs">
              This document was updated to <strong>v{conflict.latest.version}</strong> while you were editing
              {conflict.changedFields.length > 0 ? ` (${conflict.changedFields.join(', ')} changed)` : ''}. Your
              unsaved draft is preserved below.
            </p>
            <div className="mt-2.5 flex flex-wrap gap-2">
              <Button
                className="primary"
                busy={saving}
                disabled={conflict.latest.deleted_at !== null}
                onClick={() =>
                  void controller.saveDraft({ targetOverride: conflict.latest, formElement: formRef.current })
                }
              >
                {saving ? 'Saving…' : `Save my draft to v${conflict.latest.version}`}
              </Button>
              <Button
                className="ghost"
                disabled={saving}
                onClick={() => controller.resetDraftTo(conflict.latest)}
              >
                Load latest v{conflict.latest.version}
              </Button>
            </div>
          </Note>
        </div>
      )}

      {/* 2. Correction & confirmation controls */}
      <section className="mt-4 border-t border-line-soft pt-4" aria-labelledby={`edit-heading-${docId}`}>
        <div className="mb-3 flex flex-wrap items-baseline justify-between gap-2">
          <h3 id={`edit-heading-${docId}`} className="m-0 font-mono text-sm font-medium text-fg">
            Metadata &amp; review
          </h3>
          {dirty && !trashed && <span className="font-mono text-2xs text-orange">unsaved changes</span>}
        </div>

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
                  {detail.metadata.category && (
                    <span className={detail.metadata.confirmations.category ? 'text-positive' : 'text-orange'}>
                      {detail.metadata.confirmations.category ? 'confirmed' : 'unconfirmed'}
                    </span>
                  )}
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
                  {detail.metadata.issue_date && (
                    <span className={detail.metadata.confirmations.issue_date ? 'text-positive' : 'text-orange'}>
                      {detail.metadata.confirmations.issue_date ? 'confirmed' : 'unconfirmed'}
                    </span>
                  )}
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
                  {detail.metadata.expiry_date && (
                    <span className={detail.metadata.confirmations.expiry_date ? 'text-positive' : 'text-orange'}>
                      {detail.metadata.confirmations.expiry_date ? 'confirmed' : 'unconfirmed'}
                    </span>
                  )}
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
                  {detail.metadata.tax_year !== null && (
                    <span className={detail.metadata.confirmations.tax_year ? 'text-positive' : 'text-orange'}>
                      {detail.metadata.confirmations.tax_year ? 'confirmed' : 'unconfirmed'}
                    </span>
                  )}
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
                Tags (comma-separated, up to 20)
              </label>
              <Input
                id={`${formId}-tags`}
                name="tags"
                autoComplete="off"
                placeholder="e.g. renewal, travel, 2025…"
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
              label="Enable expiry reminders for confirmed expiry dates"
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

          {!trashed && (
            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="submit"
                className="primary"
                busy={saving}
                disabled={(!dirty && !conflict) || actionBusy !== null}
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
      </section>

      {/* 3. Original preview & extracted text */}
      <DocumentPreview
        docId={detail.id}
        mime={detail.mime}
        title={title}
        onVaultNotReady={onVaultNotReady}
      />

      <DocumentTextViewer
        docId={detail.id}
        version={detail.version}
        docState={detail.state}
        hasText={detail.has_text}
        pageCountHint={detail.metadata.ocr?.page_count ?? listItem?.page_count ?? null}
      />

      {/* 4. Source facts & lifecycle actions */}
      <section className="mt-6 border-t border-line-soft pt-4" aria-labelledby={`facts-heading-${docId}`}>
        <h3 id={`facts-heading-${docId}`} className="m-0 mb-2 font-mono text-sm font-medium text-fg">
          Document facts &amp; actions
        </h3>
        <Facts
          rows={[
            ['id', <code>{detail.id}</code>],
            ['version', `v${detail.version}`],
            ['source', detail.source_kind],
            ['media type', detail.mime],
            ['encrypted size', size(detail.ciphertext_size)],
            ['created', <Time iso={detail.created_at} />],
            ['updated', <Time iso={detail.updated_at} />],
            detail.deleted_at ? ['trashed', <Time iso={detail.deleted_at} />] : ['trashed', null],
            ['confidence', formatConfidence(detail.metadata.confidence)],
            ['OCR confidence', formatConfidence(detail.metadata.ocr_confidence)],
            ['OCR pages', detail.metadata.ocr ? String(detail.metadata.ocr.page_count) : null],
            ['OCR backend', detail.metadata.ocr ? detail.metadata.ocr.backend : null],
          ]}
        />

        {controller.actionError && (
          <p className="mb-3 font-mono text-xs text-danger" role="alert">
            {controller.actionError}
          </p>
        )}

        <div className="flex flex-wrap items-center gap-2">
          {!trashed ? (
            <>
              <Button
                busy={actionBusy === 'reprocess'}
                disabled={detail.state === 'processing' || saving || (actionBusy !== null && actionBusy !== 'reprocess')}
                onClick={() => void controller.reprocess()}
              >
                {actionBusy === 'reprocess' ? 'Queuing…' : 'Reprocess locally'}
              </Button>
              <Button
                className="danger"
                busy={actionBusy === 'trash'}
                disabled={saving || (actionBusy !== null && actionBusy !== 'trash')}
                onClick={() => void controller.trash()}
              >
                {actionBusy === 'trash' ? 'Moving to trash…' : 'Move to trash'}
              </Button>
            </>
          ) : (
            <>
              <Button
                className="primary"
                busy={actionBusy === 'restore'}
                disabled={actionBusy !== null && actionBusy !== 'restore'}
                onClick={() => void controller.restore()}
              >
                {actionBusy === 'restore' ? 'Restoring…' : 'Restore from trash'}
              </Button>
              <Button
                className="danger"
                disabled={actionBusy !== null}
                onClick={(event) => {
                  setPurgeInput('')
                  controller.setPurgeError(null)
                  openDialog(event, () => setPurgeOpen(true))
                }}
              >
                Delete permanently…
              </Button>
            </>
          )}
        </div>
      </section>

      <Dialog
        open={purgeOpen}
        onOpenChange={(open) => {
          setPurgeOpen(open)
          if (!open) {
            setPurgeInput('')
            controller.setPurgeError(null)
          }
        }}
        title="Delete document permanently?"
        intent="danger"
        busy={purgeBusy}
        description={
          <>
            <p>
              This permanently deletes the encrypted original, extracted text, metadata, search terms, and wrapped key
              for <strong>{title}</strong> from the live vault. This action cannot be undone.
            </p>
            <p className="text-muted">
              Backup snapshot limitation: prior encrypted SQLite backups on the external drive age out under the
              platform’s 30-set backup retention policy and are not erased immediately.
            </p>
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
                  controller.setPurgeError(null)
                }}
              />
            </div>
            {controller.purgeError && (
              <p className="form-error font-mono text-xs text-danger" role="alert">
                {controller.purgeError}
              </p>
            )}
            <div className="actions flex flex-wrap justify-end gap-2">
              {cancel}
              <Button type="submit" className="danger" busy={purgeBusy} disabled={!purgeMatches}>
                {purgeBusy ? 'Deleting…' : 'Delete permanently'}
              </Button>
            </div>
          </form>
        )}
      </Dialog>
    </article>
  )
}
