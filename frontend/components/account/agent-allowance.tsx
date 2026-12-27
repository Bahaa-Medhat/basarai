'use client'

import { useEffect, useState } from 'react'
import { apiRequest } from '@/lib/api'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'

type Allowance = {
  daily_limit: number | null
  remaining: number
  reset_at: string
}

const endpoint = '/me/agent-allowance'

export function AgentAllowance() {
  const [current, setCurrent] = useState<Allowance | null>(null)
  const [draft, setDraft] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  const [saveError, setSaveError] = useState('')

  useEffect(() => {
    if (saving) return
    let active = true
    async function refresh() {
      try {
        const data = await apiRequest<Allowance>(endpoint)
        if (active) {
          setCurrent(data)
          setError('')
        }
      } catch {
        if (active) setError('Could not refresh the agent allowance.')
      }
    }
    void refresh()
    window.addEventListener('focus', refresh)
    const timer = window.setInterval(refresh, 60000)
    return () => {
      active = false
      window.removeEventListener('focus', refresh)
      window.clearInterval(timer)
    }
  }, [saving])

  async function save(event: React.FormEvent) {
    event.preventDefault()
    setSaveError('')
    setSaving(true)
    try {
      setCurrent(await apiRequest<Allowance>(endpoint, {
        method: 'PUT',
        body: JSON.stringify({ daily_limit: Number(draft) }),
      }))
      setDraft(null)
      setError('')
    } catch {
      setSaveError('Could not save your daily limit. Please try again.')
    } finally {
      setSaving(false)
    }
  }

  return (
    <Card className="mt-6">
      <CardHeader><CardTitle>Daily agent allowance</CardTitle></CardHeader>
      <CardContent>
        <form onSubmit={save} className="space-y-3">
          <p className="text-sm text-muted-foreground">
            All Agent Connections share this limit on provider submissions. It is not a
            spending cap. Web submissions do not count. Set zero to pause.
          </p>
          {current && (
            <p aria-live="polite" className="text-sm">
              {current.daily_limit === null ? 'Not configured. Paid agent use is unavailable. '
                : current.daily_limit === 0 ? 'Paused. ' : ''}
              {current.remaining} remaining. Resets {new Date(current.reset_at).toUTCString().replace('GMT', 'UTC')}.
            </p>
          )}
          <Label htmlFor="agent-limit">Provider submissions per UTC day</Label>
          <Input id="agent-limit" type="number" min={0} max={2147483647} step={1}
            required disabled={!current || saving} value={draft ?? current?.daily_limit ?? ''}
            onChange={event => setDraft(event.target.value)} />
          {(saveError || error) && <p role="alert" className="text-sm text-destructive">{saveError || error}</p>}
          <Button disabled={saving || !draft || Number(draft) === current?.daily_limit}>
            {saving ? 'Saving...' : 'Save daily limit'}
          </Button>
        </form>
      </CardContent>
    </Card>
  )
}
