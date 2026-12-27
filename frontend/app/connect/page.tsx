'use client'

import { useEffect, useState } from 'react'
import { apiRequest } from '@/lib/api'

const permissions = {
  read: 'Read Brands, Brand Kits and Generation history.',
  modify: 'Create and edit Brands, Brand Kits and logos.',
  generate: 'Generate images using your Provider Keys. Charges may apply.',
}

type Scope = keyof typeof permissions
type RequestInfo = { client_name: string; redirect_uri: string; scopes: Scope[] }

export default function Connect() {
  const [info, setInfo] = useState<RequestInfo>()
  const [selected, setSelected] = useState<Scope[]>([])
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [ticket, setTicket] = useState('')

  useEffect(() => {
    const value = new URLSearchParams(location.search).get('ticket') ?? ''
    setTicket(value)
    apiRequest<RequestInfo>('/oauth/consent?ticket=' + encodeURIComponent(value), { cache: 'no-store' })
      .then(setInfo)
      .catch(() => setError('Could not verify this request. Start again from your agent.'))
  }, [])

  async function decide(scopes: Scope[]) {
    setBusy(true)
    try {
      const result = await apiRequest<{ redirect: string }>('/oauth/consent', {
        method: 'POST', body: JSON.stringify({ ticket, scopes }),
      })
      location.replace(result.redirect)
    } catch {
      setError('Could not save your choice. Start again from your agent.')
    }
  }

  return (
    <main className="mx-auto max-w-lg space-y-6 px-6 py-16">
      <h1 className="text-3xl font-semibold">Connect to Basar</h1>
      {error ? <p role="alert">{error}</p> : !info ? <p>Checking request…</p> : <>
        <p className="break-words"><strong>{info.client_name}</strong> is requesting access. Only continue if you trust this client and its return address:</p>
        <code className="block break-all text-sm">{info.redirect_uri}</code>
        <fieldset disabled={busy} className="space-y-4">
          <legend className="font-medium">Choose permissions</legend>
          {info.scopes.map(scope => (
            <label key={scope} className="flex items-start gap-3">
              <input className="mt-1" type="checkbox" checked={selected.includes(scope)}
                onChange={event => setSelected(event.target.checked ? [...selected, scope] : selected.filter(s => s !== scope))} />
              {permissions[scope]}
            </label>
          ))}
        </fieldset>
        <div className="flex justify-end gap-4">
          <button disabled={busy} onClick={() => decide([])}>Deny</button>
          <button disabled={busy || !selected.length} onClick={() => decide(selected)}
            className="rounded-lg bg-foreground px-5 py-2 text-background disabled:opacity-40">Allow selected</button>
        </div>
      </>}
    </main>
  )
}
