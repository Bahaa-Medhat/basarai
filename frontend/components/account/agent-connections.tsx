'use client'

import { useEffect, useState } from 'react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { apiRequest } from '@/lib/api'

const endpoint = '/me/agent-connections'
const permissions = {
  read: 'Read Brands and Generations',
  modify: 'Edit Brands and Brand Kits',
  generate: 'Generate images (paid)',
}

interface Connection {
  id: string
  client_name: string
  created_at: string
  scopes: (keyof typeof permissions)[]
}

export function AgentConnections() {
  const [connections, setConnections] = useState<Connection[] | null>(null)
  const [pending, setPending] = useState<string | null>(null)
  const [error, setError] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    apiRequest<Connection[]>(endpoint, { signal: controller.signal })
      .then(data => {
        if (!controller.signal.aborted) setConnections(data)
      })
      .catch(() => {
        if (!controller.signal.aborted) setError('Could not load Agent Connections. Refresh to retry.')
      })
    return () => controller.abort()
  }, [])

  async function disconnect(connection: Connection) {
    if (!window.confirm(`Disconnect ${connection.client_name} from Basar? This agent will need your consent to reconnect.`)) return
    setPending(connection.id)
    setError('')
    try {
      await apiRequest(`${endpoint}/${connection.id}`, { method: 'DELETE' })
      setConnections(current => current?.filter(item => item.id !== connection.id) ?? null)
    } catch {
      setError('Could not disconnect this agent. Please try again.')
    } finally {
      setPending(null)
    }
  }

  return (
    <Card className="mt-6">
      <CardHeader><CardTitle>Agent Connections</CardTitle></CardHeader>
      <CardContent className="space-y-3 text-sm">
        {error && <p role="alert" className="text-destructive">{error}</p>}
        {!connections && !error && <p role="status">Loading connections...</p>}
        {connections?.length === 0 && <p>No agents connected.</p>}
        <ul className="divide-y">
          {connections?.map(connection => (
            <li key={connection.id} className="flex flex-wrap items-center justify-between gap-3 py-3">
              <div className="min-w-0 space-y-1">
                <p className="break-all font-medium"><bdi>{connection.client_name}</bdi></p>
                <p className="text-muted-foreground">
                  Connected {new Date(connection.created_at).toLocaleString()} · {connection.id.slice(0, 8)}
                </p>
                <p>{connection.scopes.map(scope => permissions[scope]).join(' · ')}</p>
              </div>
              <Button variant="outline" size="sm" disabled={pending !== null}
                aria-label={`Disconnect ${connection.client_name} ${connection.id.slice(0, 8)}`}
                onClick={() => disconnect(connection)}>
                {pending === connection.id ? 'Disconnecting...' : 'Disconnect'}
              </Button>
            </li>
          ))}
        </ul>
      </CardContent>
    </Card>
  )
}
