import { useEffect, useId, useState, type FormEvent } from 'react'
import { AlertTriangle, CheckCircle2, ExternalLink, Loader2, ShieldAlert } from 'lucide-react'
import {
  api,
  extractApiDetail,
  type CustomAction,
  type CustomActionExecuteResponse,
  type CustomActionInputField,
  type CustomActionTokenType,
} from '@/lib/api'
import { isSafeHref } from '@/lib/autoLink'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'

const TOKEN_LABELS: Record<CustomActionTokenType, string> = {
  jira: 'Jira',
  github: 'GitHub',
  gitlab: 'GitLab',
}

/** Sentinel value for clearing an optional Radix Select back to empty. */
const EMPTY_SELECT_VALUE = '__rootcoz_empty_select__'

function buildInitialValues(action: CustomAction | null): Record<string, string | boolean> {
  const initial: Record<string, string | boolean> = {}
  for (const inp of action?.inputs ?? []) {
    if (inp.type === 'checkbox') {
      initial[inp.name] = typeof inp.default === 'boolean' ? inp.default : false
    } else if (inp.type === 'password') {
      // Passwords never carry defaults and must always start empty.
      initial[inp.name] = ''
    } else if (inp.type === 'select') {
      initial[inp.name] =
        typeof inp.default === 'string' && inp.options.includes(inp.default) ? inp.default : ''
    } else {
      initial[inp.name] = typeof inp.default === 'string' ? inp.default : ''
    }
  }
  return initial
}

function wipePasswordValues(
  prev: Record<string, string | boolean>,
  inputs: CustomActionInputField[],
): Record<string, string | boolean> {
  if (!inputs.some((inp) => inp.type === 'password')) return prev
  const next = { ...prev }
  for (const inp of inputs) {
    if (inp.type === 'password') next[inp.name] = ''
  }
  return next
}

export interface CustomActionDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  jobId: string
  action: CustomAction | null
  /** Failure-scope targeting (omitted for job-scoped actions). */
  testName?: string
  childJobName?: string
  childBuildNumber?: number
  /** Invoked immediately when execution returns `{ ok: true }`. */
  onExecuted?: (result: CustomActionExecuteResponse) => void
}

export function CustomActionDialog({
  open,
  onOpenChange,
  jobId,
  action,
  testName,
  childJobName,
  childBuildNumber,
  onExecuted,
}: CustomActionDialogProps) {
  const idPrefix = useId()
  const [values, setValues] = useState<Record<string, string | boolean>>(() =>
    buildInitialValues(action),
  )
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({})
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [result, setResult] = useState<CustomActionExecuteResponse | null>(null)

  // Reset form state (including wiping any password values) whenever the dialog
  // opens for an action or closes, and wipe state on unmount.
  useEffect(() => {
    if (open && action) {
      setValues(buildInitialValues(action))
      setFieldErrors({})
      setError(null)
      setResult(null)
    } else if (!open) {
      setValues({})
      setFieldErrors({})
      setError(null)
      setResult(null)
    }
  }, [open, action])

  useEffect(() => {
    return () => {
      setValues({})
    }
  }, [])

  if (!action) return null

  const forwardedNames = action.forward_caller_tokens.map((t) => TOKEN_LABELS[t] ?? t)

  function updateField(name: string, val: string | boolean) {
    setValues((prev) => ({ ...prev, [name]: val }))
    setFieldErrors((prev) => {
      if (!(name in prev)) return prev
      const next = { ...prev }
      delete next[name]
      return next
    })
  }

  function validate(): Record<string, string> {
    const errors: Record<string, string> = {}
    for (const inp of action!.inputs) {
      if (!inp.required) continue
      const val = values[inp.name]
      if (inp.type === 'password') {
        if (typeof val !== 'string' || val.length === 0) {
          errors[inp.name] = `${inp.label} is required`
        }
      } else if (inp.type === 'text' || inp.type === 'select') {
        if (typeof val !== 'string' || !val.trim()) {
          errors[inp.name] = `${inp.label} is required`
        }
      }
    }
    return errors
  }

  async function handleSubmit(e: FormEvent) {
    e.preventDefault()
    if (!action || submitting) return

    const validationErrors = validate()
    if (Object.keys(validationErrors).length > 0) {
      setFieldErrors(validationErrors)
      return
    }

    // Snapshot payload before wiping password fields from component state.
    const payloadInputs: Record<string, string | boolean> = {}
    for (const inp of action.inputs) {
      const val = values[inp.name]
      if (inp.type === 'checkbox') {
        payloadInputs[inp.name] = Boolean(val)
      } else if (inp.type === 'password') {
        payloadInputs[inp.name] = typeof val === 'string' ? val : ''
      } else {
        payloadInputs[inp.name] = typeof val === 'string' ? val.trim() : ''
      }
    }
    setValues((prev) => wipePasswordValues(prev, action.inputs))

    setSubmitting(true)
    setError(null)
    try {
      const body =
        action.scope === 'failure'
          ? {
              inputs: payloadInputs,
              test_name: testName ?? '',
              child_job_name: childJobName ?? '',
              child_build_number: childJobName ? (childBuildNumber ?? 0) : 0,
            }
          : { inputs: payloadInputs }

      const res = await api.executeJobCustomAction(jobId, action.id, body)
      if (!res.ok) {
        setError(res.message || 'Action reported failure.')
        return
      }
      setResult(res)
      onExecuted?.(res)
    } catch (err) {
      setError(extractApiDetail(err) ?? (err instanceof Error ? err.message : 'Action execution failed.'))
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(nextOpen) => {
        if (!submitting) onOpenChange(nextOpen)
      }}
    >
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>{action.label}</DialogTitle>
          {action.description && <DialogDescription>{action.description}</DialogDescription>}
        </DialogHeader>

        {result ? (
          <div className="space-y-4">
            <div
              role="status"
              className="flex items-start gap-2.5 rounded-md border border-signal-green/30 bg-signal-green/10 p-3 text-sm text-text-primary"
            >
              <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-signal-green" />
              <p className="whitespace-pre-wrap break-words">
                {result.message || 'Action completed successfully.'}
              </p>
            </div>

            {result.links.length > 0 && (
              <div className="space-y-1.5">
                <p className="text-xs font-display uppercase tracking-widest text-text-tertiary">
                  Attached Links
                </p>
                <ul className="space-y-1">
                  {result.links.map((link, idx) => {
                    const safe = isSafeHref(link.url)
                    const text = link.label || link.url
                    return (
                      <li key={link.id ?? `${link.url}-${idx}`} className="text-xs">
                        {safe ? (
                          <a
                            href={link.url}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="inline-flex items-center gap-1.5 text-text-link hover:underline break-all"
                          >
                            <ExternalLink className="h-3 w-3 shrink-0" />
                            <span>{text}</span>
                          </a>
                        ) : (
                          <span className="text-text-tertiary break-all">{text}</span>
                        )}
                      </li>
                    )
                  })}
                </ul>
              </div>
            )}

            <DialogFooter>
              <Button type="button" onClick={() => onOpenChange(false)}>
                Done
              </Button>
            </DialogFooter>
          </div>
        ) : (
          <form onSubmit={handleSubmit} className="space-y-4" noValidate>
            {action.confirm && (
              <p className="rounded-md border border-border-muted bg-surface-elevated p-3 text-sm text-text-secondary whitespace-pre-wrap">
                {action.confirm}
              </p>
            )}

            {forwardedNames.length > 0 && (
              <div
                role="note"
                data-testid="credential-forwarding-disclosure"
                className="flex items-start gap-2.5 rounded-md border border-signal-amber/40 bg-signal-amber/10 p-3 text-xs text-text-primary"
              >
                <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-signal-amber" />
                <div className="space-y-1 min-w-0">
                  <p className="font-medium text-signal-amber">Credential forwarding</p>
                  <p className="text-text-primary">
                    Confirming will forward your saved{' '}
                    <span className="font-semibold">{forwardedNames.join(', ')}</span>{' '}
                    {forwardedNames.length === 1 ? 'credential' : 'credentials'} under your
                    identity to{' '}
                    <code className="font-mono break-all text-text-primary">{action.url}</code>.
                  </p>
                </div>
              </div>
            )}

            {action.inputs.length > 0 && (
              <div className="space-y-3">
                {action.inputs.map((inp) => {
                  const fieldId = `${idPrefix}-${inp.name}`
                  const fieldError = fieldErrors[inp.name]

                  if (inp.type === 'checkbox') {
                    return (
                      <div key={inp.name} className="space-y-1">
                        <label
                          htmlFor={fieldId}
                          className="flex items-center gap-2 text-sm text-text-primary cursor-pointer"
                        >
                          <input
                            id={fieldId}
                            type="checkbox"
                            checked={Boolean(values[inp.name])}
                            onChange={(e) => updateField(inp.name, e.target.checked)}
                            disabled={submitting}
                            className="rounded border-border-default"
                          />
                          <span>
                            {inp.label}
                            {inp.required && (
                              <span className="ml-0.5 text-signal-red" aria-hidden="true">*</span>
                            )}
                          </span>
                        </label>
                        {inp.description && (
                          <p className="text-xs text-text-tertiary">{inp.description}</p>
                        )}
                        {fieldError && (
                          <p role="alert" className="text-xs text-signal-red">{fieldError}</p>
                        )}
                      </div>
                    )
                  }

                  return (
                    <div key={inp.name} className="space-y-1.5">
                      <label
                        htmlFor={fieldId}
                        className="block font-display text-xs font-medium uppercase tracking-widest text-text-secondary"
                      >
                        {inp.label}
                        {inp.required && (
                          <span className="ml-0.5 text-signal-red" aria-hidden="true">*</span>
                        )}
                      </label>

                      {inp.type === 'select' ? (
                        <Select
                          value={
                            typeof values[inp.name] === 'string' && values[inp.name] !== ''
                              ? String(values[inp.name])
                              : undefined
                          }
                          onValueChange={(val) =>
                            updateField(inp.name, val === EMPTY_SELECT_VALUE ? '' : val)
                          }
                          disabled={submitting}
                        >
                          <SelectTrigger
                            id={fieldId}
                            aria-required={inp.required}
                            aria-invalid={Boolean(fieldError) || undefined}
                          >
                            <SelectValue placeholder={inp.placeholder || 'Select an option'} />
                          </SelectTrigger>
                          <SelectContent>
                            {!inp.required && (
                              <SelectItem value={EMPTY_SELECT_VALUE}>
                                {inp.placeholder || 'None'}
                              </SelectItem>
                            )}
                            {inp.options.map((opt) => (
                              <SelectItem key={opt} value={opt}>
                                {opt}
                              </SelectItem>
                            ))}
                          </SelectContent>
                        </Select>
                      ) : (
                        <Input
                          id={fieldId}
                          type={inp.type === 'password' ? 'password' : 'text'}
                          value={typeof values[inp.name] === 'string' ? String(values[inp.name]) : ''}
                          onChange={(e) => updateField(inp.name, e.target.value)}
                          placeholder={inp.placeholder}
                          required={inp.required}
                          aria-invalid={Boolean(fieldError) || undefined}
                          autoComplete={inp.type === 'password' ? 'off' : undefined}
                          disabled={submitting}
                          className={inp.type === 'password' ? 'font-mono' : undefined}
                        />
                      )}

                      {inp.description && (
                        <p className="text-xs text-text-tertiary">{inp.description}</p>
                      )}
                      {fieldError && (
                        <p role="alert" className="text-xs text-signal-red">{fieldError}</p>
                      )}
                    </div>
                  )
                })}
              </div>
            )}

            {error && (
              <div
                role="alert"
                className="flex items-start gap-2 rounded-md border border-signal-red/30 bg-signal-red/10 p-3 text-xs text-signal-red"
              >
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                <p className="whitespace-pre-wrap break-words">{error}</p>
              </div>
            )}

            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                onClick={() => onOpenChange(false)}
                disabled={submitting}
              >
                Cancel
              </Button>
              <Button type="submit" disabled={submitting}>
                {submitting ? (
                  <>
                    <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                    Running…
                  </>
                ) : (
                  action.label
                )}
              </Button>
            </DialogFooter>
          </form>
        )}
      </DialogContent>
    </Dialog>
  )
}
